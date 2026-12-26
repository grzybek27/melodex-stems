"""Wewnętrzne API separacji. Słucha WYŁĄCZNIE na gnieździe Unix (bez portu TCP); rozmawia z nim tylko Melodex."""
from __future__ import annotations

import logging
import os
import re
import shutil
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Body, FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from pydantic import ValidationError
from starlette.concurrency import run_in_threadpool

from . import lyrics_model, model
from .config import VERSION, Store, cpu_count
from .jobs import STEMS, JobManager, NoSpace, TooBusy

MAX_UPLOAD = 2 * 1024 ** 3
_KEY = re.compile(r"^\d{1,18}_\d{1,18}$")
_MIME = {"mp3": "audio/mpeg", "flac": "audio/flac"}


def _memory() -> dict:
    info = {}
    for line in Path("/proc/meminfo").read_text().splitlines():
        name, _, rest = line.partition(":")
        info[name] = int(rest.split()[0]) * 1024
    return {"total": info["MemTotal"], "available": info.get("MemAvailable", info["MemFree"])}


def create_app(data_dir: Path | None = None) -> FastAPI:
    logging.basicConfig(level=logging.INFO)
    store = Store(data_dir or Path(os.environ.get("STEMS_DATA_DIR", "/opt/melodex-stems/data")))
    jobs = JobManager(store)

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        yield
        jobs.stop()

    app = FastAPI(title="Melodex Stems", version=VERSION, lifespan=lifespan,
                  docs_url=None, redoc_url=None, openapi_url=None)
    app.state.jobs, app.state.store = jobs, store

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
            "model": {**model.INFO, "ready": model.is_ready(store.model_dir)},
            "lyrics_model": ready_models[lyrics_model.DEFAULT],
            "lyrics_models": list(ready_models.values()),
            "system": {"cpus": cpu_count(), "memory": _memory(), "disk": {"total": disk.total, "free": disk.free}},
            "jobs": jobs.stats(),
        }

    @app.put("/config")
    def put_config(changes: dict = Body(...)):
        if isinstance(changes.get("threads"), int) and changes["threads"] > cpu_count():
            raise HTTPException(422, f"Kontener separacji ma {cpu_count()} rdzeni")
        try:
            store.update(changes)
        except ValidationError as exc:
            fields = ", ".join(str(e["loc"][0]) if e["loc"] else "?" for e in exc.errors())
            raise HTTPException(422, f"Nieprawidłowa wartość: {fields}")
        jobs.trim_cache()
        return store.config.model_dump()

    @app.get("/jobs/{key}")
    def get_job(key: str):
        d = jobs.describe(check_key(key))
        if d is None:
            raise HTTPException(404, "Brak zadania")
        return d

    @app.post("/jobs/{key}")
    async def create_job(key: str, request: Request, title: str = Query("", max_length=1000),
                         artist: str = Query("", max_length=1000), duration: float = Query(..., gt=0, le=86400)):
        """Ciało żądania = plik audio. Kontener separacji nie ma dostępu do biblioteki."""
        check_key(key)
        d = await run_in_threadpool(jobs.describe, key)
        if d and d["status"] != "error":
            return JSONResponse(d, 200 if d["status"] == "ready" else 202)
        if not model.is_ready(store.model_dir):
            raise HTTPException(503, "Model separacji nie jest pobrany")
        await accept(key, request, lambda src: jobs.submit(key, src, title, artist, duration))
        return JSONResponse(jobs.describe(key), 202)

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

    @app.api_route("/jobs/{key}/{stem}", methods=["GET", "HEAD"])
    def get_file(key: str, stem: str):
        path = jobs.file(check_key(key), stem) if stem in STEMS else None
        if path is None:
            raise HTTPException(404, "Brak pliku")
        return FileResponse(path, media_type=_MIME[path.suffix[1:]])  # obsługuje Range

    @app.delete("/cache")
    def clear_cache():
        return {"removed": jobs.clear_cache()}

    return app
