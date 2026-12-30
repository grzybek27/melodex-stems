"""Wewnętrzne API separacji. Słucha WYŁĄCZNIE na gnieździe Unix (bez portu TCP); rozmawia z nim tylko Melodex."""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import threading
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

from fastapi import Body, FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from pydantic import ValidationError
from starlette.concurrency import run_in_threadpool

from . import downloads, instruments, lyrics_model, mix, model, service
from .config import VERSION, Store, cpu_count
from .jobs import PARTS, STEMS, JobManager, NoSpace, TooBusy

log = logging.getLogger(__name__)
MAX_UPLOAD = 2 * 1024 ** 3
_KEY = re.compile(r"^\d{1,18}_\d{1,18}$")
APP = Path(__file__).resolve().parents[2]
UPDATE_HOURS = 8  # po tym czasie „trwa” znaczy, że aktualizację coś przerwało (samo czekanie na zadania: do 6 godzin)
LOG_BYTES = 64 * 1024
COLORS = re.compile(r"\x1b\[[0-9;]*[A-Za-z]|[^\S\n]*\r(?=\n)|[\x00-\x08\x0b-\x1f\x7f]")
_MIME = {"mp3": "audio/mpeg", "flac": "audio/flac"}


def _memory() -> dict:
    info = {}
    for line in Path("/proc/meminfo").read_text().splitlines():
        name, _, rest = line.partition(":")
        info[name] = int(rest.split()[0]) * 1024
    return {"total": info["MemTotal"], "available": info.get("MemAvailable", info["MemFree"])}


def _last_update() -> dict | None:
    """Wynik ostatniej aktualizacji zapisany przez `update --auto`."""
    try:
        data = json.loads((APP / "update-status.json").read_text("utf-8"))
        age = datetime.now(timezone.utc) - datetime.fromisoformat(data["at"].replace("Z", "+00:00"))
        if data["state"] in ("running", "waiting") and age.total_seconds() > UPDATE_HOURS * 3600:
            return {**data, "state": "error", "message": "Aktualizacja została przerwana"}
        return {k: data[k] for k in ("state", "at", "message")}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


def _commit() -> str | None:
    try:
        return (APP / "backend" / "COMMIT").read_text("ascii").strip()[:7] or None
    except (OSError, ValueError):
        return None


def _log_tail() -> str:
    """Koniec dziennika z `update`, od pełnej linii i bez kolorów konsoli."""
    try:
        with open(APP / "update.log", "rb") as f:
            size = f.seek(0, 2)
            f.seek(max(0, size - LOG_BYTES))
            raw = f.read()
    except OSError:
        return ""
    if size > LOG_BYTES:
        raw = raw.partition(b"\n")[2]
    return COLORS.sub("", raw.decode("utf-8", "replace"))


def create_app(data_dir: Path | None = None) -> FastAPI:
    logging.basicConfig(level=logging.INFO)
    journal = service.LogBuffer()
    logging.getLogger().addHandler(journal)
    logging.getLogger("melodex_stems").setLevel(logging.INFO)
    store = Store(data_dir or Path(os.environ.get("STEMS_DATA_DIR", "/opt/melodex-stems/data")))
    jobs = JobManager(store)
    fetching = downloads.Downloads(store.model_dir)
    meter = service.CpuMeter(cpu_count())
    update_now = store.data_dir / "update-now"

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        log.info("Start usługi %s", VERSION)
        yield
        fetching.stop()
        jobs.stop()
        logging.getLogger().removeHandler(journal)

    app = FastAPI(title="Melodex Stems", version=VERSION, lifespan=lifespan,
                  docs_url=None, redoc_url=None, openapi_url=None)
    app.state.jobs, app.state.store = jobs, store
    app.state.exit = os._exit       # testy podmieniają

    def check_key(key: str) -> str:
        if not _KEY.match(key):
            raise HTTPException(422, "Nieprawidłowy klucz")
        return key

    @app.get("/status")
    def status():
        disk = shutil.disk_usage(store.data_dir)
        ready_models = {m.id: {**m.info(), "ready": m.is_ready(store.model_dir)} for m in lyrics_model.MODELS.values()}
        return {
            "version": VERSION,
            "config": store.config.model_dump(),
            "model": {**model.MODELS[model.DEFAULT].info(), "ready": model.is_ready(store.model_dir)},
            "models": models_out(),
            "lyrics_model": ready_models[lyrics_model.DEFAULT],
            "lyrics_models": list(ready_models.values()),
            "lyrics_words": True,   # linijki tekstu mają czasy słów
            "system": {"cpus": cpu_count(), "cpu": meter.read(), "memory": _memory(), "disk": {"total": disk.total, "free": disk.free}},
            "jobs": jobs.stats(),
            "mix": True,
            "mix_level": True,
            "instruments": all(m.is_ready(store.model_dir) for m in instruments.MODELS.values()),   # wersje bez perkusji i bez basu
            "update": {"commit": _commit(), "busy": jobs.busy(), "pending": update_now.exists(), "last": _last_update()},
        }

    # --- modele -----------------------------------------------------------------------

    def models_out() -> list[dict]:
        """Wszystkie modele, które można mieć w kontenerze; `required`: podstawowe, zawsze na miejscu."""
        out = []
        for kind, known, default in (("stems", model.MODELS, model.DEFAULT), ("lyrics", lyrics_model.MODELS, lyrics_model.DEFAULT), ("instruments", instruments.MODELS, None)):
            out += [{**m.info(), "kind": kind, "ready": m.is_ready(store.model_dir), "required": m.id == default, "download": fetching.state(m.id)}
                    for m in known.values()]
        return out

    def optional_model(model_id: str):
        for known, default in ((model.MODELS, model.DEFAULT), (lyrics_model.MODELS, lyrics_model.DEFAULT), (instruments.MODELS, None)):
            if model_id in known:
                if model_id == default:
                    raise HTTPException(409, "To podstawowy model, zawsze jest w kontenerze")
                return known[model_id]
        raise HTTPException(404, "Nie ma takiego modelu")

    @app.post("/models/{model_id}", status_code=202)
    def download_model(model_id: str):
        m = optional_model(model_id)
        if not m.is_ready(store.model_dir):
            state = fetching.state(model_id)
            if not (state and state["active"]) and not fetching.has_room(sum(f.size for f in m.downloads)):
                raise HTTPException(507, "Za mało miejsca na dysku kontenera separacji")
            fetching.start(model_id, m.downloads)
            m.removed(store.model_dir).unlink(missing_ok=True)
        return {"models": models_out()}

    @app.delete("/models/{model_id}")
    def delete_model(model_id: str):
        """Przerywa pobieranie albo usuwa model. Modelu wybranego lub potrzebnego w kolejce nie usuwa."""
        m = optional_model(model_id)
        if not fetching.cancel(model_id):
            separation = model_id in model.MODELS
            if separation and store.config.separation_model == model_id:
                raise HTTPException(409, "Ten model jest wybrany do rozdzielania. Najpierw wybierz inny")
            busy = jobs.uses("stems" if separation else "instruments" if model_id in instruments.MODELS else "lyrics", model_id)
            if busy:
                raise HTTPException(409, "Zadania w kolejce korzystają z tego modelu. Poczekaj, aż się skończą")
            for f in m.downloads:
                (store.model_dir / f.name).unlink(missing_ok=True)
        m.removed(store.model_dir).touch()
        return {"models": models_out()}

    # --- usługa -----------------------------------------------------------------------

    @app.get("/service/log")
    def service_log():
        """Ostatnie wpisy dziennika od startu usługi."""
        return {"text": journal.text()}

    @app.post("/service/restart", status_code=202)
    def service_restart():
        """systemd uruchamia usługę ponownie po niezerowym kodzie wyjścia. Zadania w toku i w kolejce przepadają."""
        log.info("Restart na prośbę z panelu")

        def leave() -> None:
            fetching.stop()
            jobs.stop()         # zabija proces trwającego zadania
            app.state.exit(1)

        threading.Timer(0.5, leave).start()
        return {"restarting": True}

    @app.post("/update", status_code=202)
    def request_update(manual: bool = False):
        """Zostawia znacznik dla systemd, które jako root uruchamia `update --auto` (install/update.sh)."""
        if manual or not update_now.exists():
            part = update_now.with_suffix(".part")
            part.write_text("manual\n" if manual else "auto\n", "ascii")
            part.replace(update_now)
        return {"pending": True}

    @app.get("/update/log")
    def update_log():
        """Przebieg ostatnich aktualizacji, także tych z konsoli."""
        return {"text": _log_tail()}

    @app.put("/config")
    def put_config(changes: dict = Body(...)):
        if isinstance(changes.get("threads"), int) and changes["threads"] > cpu_count():
            raise HTTPException(422, f"Kontener separacji ma {cpu_count()} rdzeni")
        wanted = changes.get("separation_model")
        if isinstance(wanted, str) and wanted in model.MODELS and not model.is_ready(store.model_dir, wanted):
            raise HTTPException(409, "Najpierw pobierz ten model")
        try:
            store.update(changes)
        except ValidationError as exc:
            fields = ", ".join(str(e["loc"][0]) if e["loc"] else "?" for e in exc.errors())
            raise HTTPException(422, f"Nieprawidłowa wartość: {fields}")
        jobs.trim_cache()
        jobs.wake()
        return store.config.model_dump()

    @app.get("/jobs/{key}")
    def get_job(key: str):
        d = jobs.describe(check_key(key))
        if d is None:
            raise HTTPException(404, "Brak zadania")
        return d

    @app.post("/jobs/{key}")
    async def create_job(key: str, request: Request, title: str = Query("", max_length=1000),
                         artist: str = Query("", max_length=1000), duration: float = Query(..., gt=0, le=86400),
                         model_id: str = Query("", alias="model"), again: bool = False):
        """Ciało żądania = plik audio. Kontener separacji nie ma dostępu do biblioteki.
        `again`: rozdziela od nowa także gotowy utwór, a dotychczasowy wynik zostaje do końca pracy."""
        check_key(key)
        model_id = model_id or store.config.separation_model
        if model_id not in model.MODELS:
            raise HTTPException(422, "Nieznany model")
        d = await run_in_threadpool(jobs.describe, key)
        if d and d["status"] != "error" and not (again and d["status"] == "ready"):
            return JSONResponse(d, 200 if d["status"] == "ready" else 202)
        if not model.is_ready(store.model_dir, model_id):
            raise HTTPException(503, "Model separacji nie jest pobrany")
        await accept(key, request, lambda src: jobs.submit(key, src, title, artist, duration, model_id))
        return JSONResponse(jobs.describe(key), 202)

    # --- bez perkusji, bez basu ------------------------------------------------------

    @app.get("/instruments/{key}")
    def get_instruments(key: str):
        d = jobs.describe(check_key(key), "instruments")
        if d is None:
            raise HTTPException(404, "Brak zadania")
        return d

    @app.post("/instruments/{key}")
    async def create_instruments(key: str, request: Request, title: str = Query("", max_length=1000),
                                 artist: str = Query("", max_length=1000), duration: float = Query(..., gt=0, le=86400)):
        """Ciało żądania = plik audio. Wynik: files.no_drums i files.no_bass."""
        d = await run_in_threadpool(jobs.describe, check_key(key), "instruments")
        if d and d["status"] != "error":
            return JSONResponse(d, 200 if d["status"] == "ready" else 202)
        if not instruments.MODELS[instruments.DEFAULT].is_ready(store.model_dir):
            raise HTTPException(503, "Model do usuwania perkusji i basu nie jest pobrany")
        await accept(key, request, lambda src: jobs.submit_instruments(key, src, title, artist, duration))
        return JSONResponse(jobs.describe(key, "instruments"), 202)

    @app.delete("/instruments/{key}", status_code=204)
    def delete_instruments(key: str):
        if not jobs.cancel_only(check_key(key), "instruments"):
            raise HTTPException(404, "Brak zadania")
        return Response(status_code=204)

    @app.api_route("/instruments/{key}/{name}", methods=["GET", "HEAD"])
    def get_instruments_file(key: str, name: str):
        path = jobs.file(check_key(key), name, "instruments") if name in instruments.NAMES else None
        if path is None:
            raise HTTPException(404, "Brak pliku")
        return FileResponse(path, media_type=_MIME[path.suffix[1:]])

    async def accept(key: str, request: Request, submit, background: bool = False) -> None:
        """Zapisuje przesłany plik i dodaje zadanie; przy odmowie nic nie zostaje na dysku."""
        src = store.tmp / f"in-{key}-{uuid.uuid4().hex}"
        try:
            jobs.check_capacity(background)
            size = 0
            with src.open("wb") as f:
                async for chunk in request.stream():
                    size += len(chunk)
                    if size > MAX_UPLOAD:
                        raise HTTPException(413, "Plik jest za duży")
                    await run_in_threadpool(f.write, chunk)
            if not size:
                raise HTTPException(422, "Pusty plik")
            if not submit(src):
                src.unlink(missing_ok=True)
        except TooBusy:
            src.unlink(missing_ok=True)
            raise HTTPException(429, "Kolejka jest pełna. Spróbuj za chwilę.")
        except NoSpace:
            src.unlink(missing_ok=True)
            raise HTTPException(507, "Za mało miejsca na dysku kontenera separacji")
        except BaseException:
            src.unlink(missing_ok=True)
            raise

    # --- tekst piosenki --------------------------------------------------------------

    @app.get("/lyrics/{key}")
    def get_lyrics(key: str):
        d = jobs.describe_lyrics(check_key(key))
        if d is None:
            raise HTTPException(404, "Brak zadania")
        return d

    @app.post("/lyrics/{key}")
    async def create_lyrics(key: str, request: Request, duration: float = Query(..., gt=0, le=86400),
                            language: str = Query("", pattern=r"^([a-z]{2,3})?$"), background: bool = False,
                            model: str = lyrics_model.DEFAULT):
        """Ciało żądania = plik audio. `background`: ustępuje zadaniom ręcznym."""
        check_key(key)
        chosen = lyrics_model.MODELS.get(model)
        if chosen is None:
            raise HTTPException(422, "Nieznany model")
        if language and chosen.languages and language not in chosen.languages:
            raise HTTPException(422, "Nieobsługiwany język")
        d = await run_in_threadpool(jobs.describe_lyrics, key)
        if d and d["status"] != "error":
            if not background:
                jobs.promote(key)
            return JSONResponse(d, 200 if d["status"] == "ready" else 202)
        if not chosen.is_ready(store.model_dir):
            raise HTTPException(503, "Model rozpoznawania tekstu nie jest pobrany")
        await accept(key, request, lambda src: jobs.submit_lyrics(key, src, duration, language, background, model), background)
        return JSONResponse(jobs.describe_lyrics(key), 202)

    @app.get("/results")
    def get_results():
        """Gotowe ścieżki do przeglądania w panelu; usuwa je DELETE /jobs/{key}."""
        return {"items": jobs.results()}

    @app.delete("/lyrics/{key}", status_code=204)
    def delete_lyrics(key: str):
        if not jobs.cancel_lyrics(check_key(key)):
            raise HTTPException(404, "Brak zadania")
        return Response(status_code=204)

    @app.delete("/jobs/{key}", status_code=204)
    def delete_job(key: str):
        if not jobs.cancel(check_key(key)):
            raise HTTPException(404, "Brak zadania")
        return Response(status_code=204)

    @app.api_route("/jobs/{key}/mix", methods=["GET", "HEAD"])
    def get_mix(key: str):
        """Wokal i podkład w jednym pliku z 4 kanałami, dla miksera (mix.py). Przed trasą ogólną {stem}."""
        return mixed(key, "mix", *PARTS)

    @app.api_route("/jobs/{key}/mix_level", methods=["GET", "HEAD"])
    def get_mix_level(key: str):
        """To samo z wyrównanym podkładem."""
        return mixed(key, "mix_level", "vocals", "instrumental_level")

    def mixed(key: str, name: str, *parts: str):
        vocals, instrumental = (jobs.file(check_key(key), s) for s in parts)
        if vocals is None or instrumental is None:
            raise HTTPException(404, "Brak pliku")
        made = (jobs.result_dir(key) / f"{name}.flac").is_file()     # gotowy plik nie potrzebuje miejsca
        if not made and shutil.disk_usage(store.data_dir).free < mix.MIN_FREE:
            raise HTTPException(507, "Za mało miejsca na dysku kontenera separacji")
        try:
            path = mix.ensure(jobs.result_dir(key), vocals, instrumental, store.tmp, name)
            jobs.trim_cache()
        except (RuntimeError, OSError, subprocess.TimeoutExpired) as exc:
            log.warning("Plik miksera %s: %s", key, exc)
            raise HTTPException(500, "Nie udało się przygotować dźwięku") from exc
        return FileResponse(path, media_type="audio/flac")

    @app.api_route("/jobs/{key}/{stem}", methods=["GET", "HEAD"])
    def get_file(key: str, stem: str):
        path = jobs.file(check_key(key), stem) if stem in STEMS else None
        if path is None:
            raise HTTPException(404, "Brak pliku")
        return FileResponse(path, media_type=_MIME[path.suffix[1:]])  # obsługuje Range

    # --- kolejka (podgląd i obsługa z panelu) ----------------------------------------

    @app.get("/queue")
    def get_queue():
        return jobs.queue()

    @app.post("/queue/{kind}/{key}/first", status_code=204)
    def queue_first(kind: Literal["stems", "lyrics", "instruments"], key: str):
        if not jobs.move_first(kind, check_key(key)):
            raise HTTPException(404, "To zadanie już nie czeka")
        return Response(status_code=204)

    @app.delete("/queue/{kind}/{key}", status_code=204)
    def queue_remove(kind: Literal["stems", "lyrics", "instruments"], key: str):
        if not jobs.remove(kind, check_key(key)):
            raise HTTPException(404, "Brak zadania")
        return Response(status_code=204)

    @app.delete("/cache")
    def clear_cache():
        return {"removed": jobs.clear_cache()}

    return app
