"""Wspólna kolejka separacji i rozpoznawania tekstu: jedno zadanie naraz, osobny proces na utwór.

Zadania w tle (cała biblioteka) czekają na ręczne, a trwające zadanie w tle ustępuje ręcznemu i wraca na początek.

Osobny proces: pamięć modelu wraca do systemu po każdym utworze, zadanie da się przerwać,
a brak RAM zabija tylko jedno zadanie, nie całą usługę.
"""
from __future__ import annotations

import errno
import json
import logging
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path

from . import history, instruments, lyrics_model, model
from .config import Store, WorkerConfig

log = logging.getLogger(__name__)

PARTS = ("vocals", "instrumental")              # razem dają oryginał
STEMS = (*PARTS, "instrumental_level")          # ostatnia tylko z ustawieniem `level`
STEM_TITLES = {"vocals": "wokal", "instrumental": "podkład", "instrumental_level": "podkład wyrównany"}
INSTRUMENTS = "-instruments"    # końcówka katalogu z wersjami bez perkusji i bez basu
FAILED = {"stems": "Nie udało się rozdzielić utworu", "lyrics": "Nie udało się rozpoznać tekstu", "instruments": "Nie udało się usunąć instrumentów"}
MIN_FREE = 2 * 1024 ** 3        # tyle miejsca musi zostać na dysku przed startem
MAX_LYRICS = 20_000             # wyniki tekstów to małe pliki JSON; najstarsze usuwamy powyżej tej liczby
MAX_BACKGROUND = 2              # tyle zadań w tle przyjmujemy naraz; resztę listy trzyma Melodex
_PERCENT = re.compile(rb"(\d{1,3})%\|")


class TooBusy(Exception):
    pass


class NoSpace(Exception):
    pass


@dataclass
class Job:
    key: str
    config: WorkerConfig
    source: Path
    title: str = ""
    artist: str = ""
    duration: float = 0.0
    status: str = "queued"      # queued | processing | ready | error
    progress: float = 0.0
    error: str | None = None
    created: float = field(default_factory=time.time)
    cancelled: bool = False
    kind: str = "stems"         # stems | lyrics | instruments
    background: bool = False
    language: str = ""
    model: str = lyrics_model.DEFAULT   # teksty: model, separacja: jeden z model.MODELS
    preempted: bool = False     # ustąpiło zadaniu ręcznemu, wróci do kolejki
    proc: subprocess.Popen | None = None
    started: float | None = None        # początek obecnej próby (time.time)
    begun: float = 0.0                  # to samo na zegarze monotonicznym, do mierzenia
    reason: str | None = None           # powód błędu: file | memory | space | timeout; None = nieznany
    timed_out: bool = False
    failed_at: float = 0.0


class JobManager:
    def __init__(self, store: Store):
        self.store = store
        self._jobs: dict[str, Job] = {}
        self._queue: deque[str] = deque()
        self._cv = threading.Condition()
        self._stop = False
        # Po restarcie usługi niedokończone zadania przepadają — sprzątamy ich pliki.
        for p in store.tmp.iterdir():
            shutil.rmtree(p, ignore_errors=True) if p.is_dir() else p.unlink(missing_ok=True)
        for p in store.model_dir.glob("*.partial"):  # przerwane pobieranie modelu
            p.unlink(missing_ok=True)
        self._history = history.History(store.data_dir / "history.json")
        for e in self._history.failed:      # nocna aktualizacja nie ukrywa tego, co się nie udało
            self._jobs[job_name(e["kind"], e["key"])] = Job(
                e["key"], store.config, store.tmp / "brak", e["title"], e["artist"], e["duration"], status="error",
                error=e["error"], kind=e["kind"], model=e["model"] or _models(e["kind"]).DEFAULT, reason=e["reason"], failed_at=e["finished"])
        self._thread = threading.Thread(target=self._loop, name="stems-worker", daemon=True)
        self._thread.start()

    # --- odczyt --------------------------------------------------------------------

    def result_dir(self, key: str, kind: str = "stems") -> Path:
        """Wersje bez perkusji i bez basu leżą osobno: ponowne rozdzielanie wokalu ich nie rusza i odwrotnie."""
        return self.store.results / (f"{key}{INSTRUMENTS}" if kind == "instruments" else key)

    def _state(self, name: str) -> dict | None:
        with self._cv:
            job = self._jobs.get(name)
            if job is None:
                return None
            order = self._order()
            return {"status": job.status, "progress": round(job.progress, 3), "error": job.error, "reason": job.reason,
                    "queue_position": order.index(name) + 1 if name in order else 0}

    def _order(self) -> list[str]:
        """Czekające w kolejności wykonania: najpierw ręczne, potem w tle."""
        return sorted(self._queue, key=lambda n: self._jobs[n].background)

    def queue(self) -> dict:
        """Cała kolejka do podglądu: trwające, czekające w kolejności wykonania, na końcu nieudane."""
        with self._cv:
            order = self._order()
            running = [n for n, j in self._jobs.items() if j.status == "processing"]
            failed = [n for n, j in self._jobs.items() if j.status == "error"]
            jobs = [self._jobs[n] for n in running + order + failed]
            return {"paused": self.store.config.paused, "history": list(reversed(self._history.done)), "jobs": [
                {"key": j.key, "kind": j.kind, "status": j.status, "progress": round(j.progress, 3), "error": j.error,
                 "title": j.title, "artist": j.artist, "duration": j.duration, "background": j.background,
                 "model": j.model, "created": j.created, "reason": j.reason, "started": j.started,
                 "elapsed": round(time.monotonic() - j.begun, 1) if j.status == "processing" else None} for j in jobs]}

    def describe(self, key: str, kind: str = "stems") -> dict | None:
        state = self._state(job_name(kind, key))
        meta = self._meta(self.result_dir(key, kind))
        # Nieudane ponowne rozdzielanie nie zabiera poprzedniego wyniku; błąd widać w kolejce.
        if meta is None:
            return {**state, "files": None} if state else None
        ready = {"files": meta["files"], "model": meta.get("model"), "model_id": meta.get("model_id") or model.DEFAULT,
                 "created": self._made(self.result_dir(key, kind), meta)}
        if state and state["status"] != "error":
            return {**state, **ready}       # ponowne rozdzielanie w toku: do jego końca działają dotychczasowe ścieżki
        return {"status": "ready", "progress": 1.0, "error": None, "queue_position": 0, **ready}

    @staticmethod
    def _made(folder: Path, meta: dict) -> float:
        """Kiedy powstał wynik; zmienia się przy każdym rozdzieleniu od nowa."""
        try:
            return round(meta.get("finished") or (folder / "meta.json").stat().st_mtime, 1)
        except OSError:
            return 0.0

    def results(self) -> list[dict]:
        """Gotowe ścieżki wszystkich utworów, od ostatnio używanych. Jeden utwór to jedna pozycja, także gdy ma i wokal, i wersje bez instrumentu."""
        out = {}
        for d in sorted(self._dirs(), key=lambda d: d.name.endswith(INSTRUMENTS)):
            meta = self._meta(d)
            if not meta:
                continue
            try:
                used = d.stat().st_mtime
            except OSError:     # właśnie usunięty z cache
                continue
            key, extra = d.name.removesuffix(INSTRUMENTS), d.name.endswith(INSTRUMENTS)
            if extra and key in out:
                out[key].update(size=out[key]["size"] + self._size(d), used=max(out[key]["used"], round(used, 1)), instruments=True)
                continue
            out[key] = {"key": key, "title": meta.get("title", ""), "artist": meta.get("artist", ""), "duration": meta.get("duration", 0), "size": self._size(d),
                        "model": meta.get("model"), "model_id": meta.get("model_id") or model.DEFAULT, "level": "instrumental_level" in meta["files"],
                        "created": self._made(d, meta), "used": round(used, 1), "instruments": extra}
        return sorted(out.values(), key=lambda x: x["used"], reverse=True)

    def uses(self, kind: str, model_id: str) -> bool:
        """Czy któreś trwające lub czekające zadanie potrzebuje tego modelu."""
        with self._cv:
            return any(j.kind == kind and j.model == model_id and j.status in ("queued", "processing") for j in self._jobs.values())

    @staticmethod
    def _meta(folder: Path) -> dict | None:
        try:
            return json.loads((folder / "meta.json").read_text("utf-8"))
        except (OSError, ValueError):
            return None

    def lyrics_path(self, key: str) -> Path:
        return self.store.lyrics / f"{key}.json"

    def describe_lyrics(self, key: str) -> dict | None:
        state = self._state(lyrics_name(key))
        if state:
            return {**state, "result": None}
        try:
            result = json.loads(self.lyrics_path(key).read_text("utf-8"))
        except (OSError, ValueError):
            return None
        return {"status": "ready", "progress": 1.0, "error": None, "queue_position": 0, "result": result}

    def file(self, key: str, stem: str, kind: str = "stems") -> Path | None:
        folder = self.result_dir(key, kind)
        meta = self._meta(folder)
        if not meta or stem not in meta["files"]:
            return None
        try:
            os.utime(folder)  # „ostatnio używany” dla sprzątania cache
        except OSError:       # właśnie usunięty z cache
            return None
        path = folder / meta["files"][stem]["name"]
        return path if path.is_file() else None

    def busy(self) -> bool:
        """Czy trwają zadania zlecone ręcznie. Zadania w tle Melodex zleci po aktualizacji ponownie."""
        with self._cv:
            return any(j.status in ("queued", "processing") and not j.background for j in self._jobs.values())

    def stats(self) -> dict:
        with self._cv:
            active = next((j for j in self._jobs.values() if j.status == "processing"), None)
            queued = len(self._queue)
        return {"active": active.key if active else None, "active_kind": active.kind if active else None,
                "queued": queued, "cache_bytes": sum(self._size(d) for d in self._dirs()),
                "cache_items": len(self._dirs())}

    # --- zlecanie --------------------------------------------------------------------

    def check_capacity(self, background: bool = False) -> None:
        with self._cv:
            # Zadania w tle mają własny limit: nie mogą zablokować ręcznych zleceń.
            limit = MAX_BACKGROUND if background else self.store.config.max_queue
            if sum(j.status in ("queued", "processing") and j.background == background for j in self._jobs.values()) >= limit:
                raise TooBusy()
        self.trim_cache()
        if self._low_space():
            raise NoSpace()

    def submit(self, key: str, source: Path, title: str, artist: str, duration: float, model_id: str = model.DEFAULT) -> bool:
        """True, gdy przyjęto; False, gdy takie zadanie już trwa (równoległe żądanie)."""
        return self._enqueue(key, Job(key, self.store.config, source, title, artist, duration, model=model_id))

    def submit_instruments(self, key: str, source: Path, title: str, artist: str, duration: float) -> bool:
        return self._enqueue(job_name("instruments", key), Job(key, self.store.config, source, title, artist, duration, kind="instruments", model=instruments.DEFAULT))

    def submit_lyrics(self, key: str, source: Path, duration: float, language: str, background: bool,
                      chosen: str = lyrics_model.DEFAULT) -> bool:
        return self._enqueue(lyrics_name(key), Job(key, self.store.config, source, duration=duration, kind="lyrics",
                                                   language=language, background=background, model=chosen))

    def promote(self, key: str) -> None:
        """Ręczne zlecenie utworu, który czeka w tle: od teraz jest zadaniem ręcznym."""
        with self._cv:
            job = self._jobs.get(lyrics_name(key))
            if job and job.background and job.status in ("queued", "processing"):
                job.background = False
                if job.status == "queued" and not self.store.config.paused:
                    self._preempt()

    def move_first(self, kind: str, key: str) -> bool:
        """Czekające zadanie staje się następne w kolejce (zadanie w tle zostaje przy tym ręcznym)."""
        name = job_name(kind, key)
        with self._cv:
            if name not in self._queue:
                return False
            self._jobs[name].background = False
            self._queue.remove(name)
            self._queue.appendleft(name)
            if not self.store.config.paused:
                self._preempt()
            return True

    def remove(self, kind: str, key: str) -> bool:
        """Zdejmuje zadanie z kolejki albo przerywa trwające. Gotowych wyników nie rusza."""
        return self._abort(job_name(kind, key))

    def wake(self) -> None:
        """Po zmianie ustawień: kolejka mogła zostać wznowiona."""
        with self._cv:
            if not self.store.config.paused and any(not self._jobs[n].background for n in self._queue):
                self._preempt()
            self._cv.notify_all()

    def _enqueue(self, name: str, job: Job) -> bool:
        self.check_capacity(job.background)
        with self._cv:
            old = self._jobs.get(name)
            if old and old.status in ("queued", "processing"):
                return False
            self._jobs[name] = job
            self._queue.append(name)
            if old:                         # ponowienie: dawny błąd nie może wrócić po restarcie
                self._save_failed()
            if not job.background and not self.store.config.paused:
                self._preempt()
            self._cv.notify()
            return True

    def _preempt(self) -> None:
        for j in self._jobs.values():
            if j.background and j.status == "processing" and not j.preempted:
                j.preempted = True
                if j.proc:
                    self._kill(j.proc)

    def _abort(self, name: str) -> bool:
        with self._cv:
            job = self._jobs.pop(name, None)   # od razu: ponowne zlecenie nie może trafić na umierające zadanie
            if job is None:
                return False
            job.cancelled = True
            if job.status == "error":
                self._save_failed()
            if name in self._queue:
                self._queue.remove(name)
                job.source.unlink(missing_ok=True)
            if job.proc:
                self._kill(job.proc)
            return True

    def cancel_lyrics(self, key: str) -> bool:
        found = self._abort(lyrics_name(key))
        path = self.lyrics_path(key)
        if path.is_file():
            found = True
            path.unlink(missing_ok=True)
        return found

    def cancel(self, key: str) -> bool:
        """Przerywa zadania i usuwa gotowe wyniki, także wersje bez perkusji i bez basu."""
        return any([self.cancel_only(key, kind) for kind in ("stems", "instruments")])

    def cancel_only(self, key: str, kind: str) -> bool:
        found = self._abort(job_name(kind, key))
        folder = self.result_dir(key, kind)
        if folder.is_dir():
            found = True
            shutil.rmtree(folder, ignore_errors=True)
        return found

    def clear_cache(self) -> int:
        dirs = self._dirs()
        for d in dirs:
            shutil.rmtree(d, ignore_errors=True)
        return len(dirs)

    def stop(self) -> None:
        with self._cv:
            self._stop = True
            for j in self._jobs.values():
                if j.proc:
                    j.cancelled = True
                    self._kill(j.proc)
            self._cv.notify_all()

    # --- wykonanie ---------------------------------------------------------------------

    def _loop(self) -> None:
        while True:
            with self._cv:
                while (not self._queue or self.store.config.paused) and not self._stop:
                    self._cv.wait()
                if self._stop:
                    return
                name = self._order()[0]
                self._queue.remove(name)
                job = self._jobs[name]
                job.status, job.progress, job.preempted = "processing", 0.0, False
                job.started, job.begun = time.time(), time.monotonic()
            again = False
            work = self.store.tmp / f"work-{job.source.name}"
            try:
                (self._process_lyrics if job.kind == "lyrics" else self._process)(job, work)
                self._remember(job)
                self._forget(name, job)
                self.trim_cache()
            except Exception as exc:
                with self._cv:
                    again = job.preempted and not job.cancelled and not self._stop
                    if again:
                        job.status = "queued"
                        job.started = None
                        self._queue.appendleft(name)
                if not again and not job.cancelled:
                    log.warning("Zadanie %s nieudane: %s", name, exc)
                    with self._cv:
                        job.reason, job.failed_at = _why(job, exc), time.time()
                        job.status, job.error = "error", FAILED[job.kind]
                        self._save_failed()
            finally:
                if not again:
                    job.source.unlink(missing_ok=True)
                shutil.rmtree(work, ignore_errors=True)

    def _forget(self, name: str, job: Job) -> None:
        with self._cv:
            if self._jobs.get(name) is job:  # klucz mógł już dostać nowe zadanie
                del self._jobs[name]

    def _remember(self, job: Job) -> None:
        """Czas ukończonego zadania: do listy ostatnich i do szacowania następnych."""
        with self._cv:
            if not job.cancelled:
                self._history.add(_entry(job, time.time(), round(time.monotonic() - job.begun, 1)))

    def _save_failed(self) -> None:
        """Zostają najnowsze błędy, żeby lista i plik nie rosły bez końca. Wołać pod blokadą."""
        failed = sorted(((n, j) for n, j in self._jobs.items() if j.status == "error"), key=lambda x: x[1].failed_at)
        for name, _ in failed[:-history.FAILED]:
            del self._jobs[name]
        self._history.set_failed([{**_entry(j, j.failed_at, None), "error": j.error, "reason": j.reason} for _, j in failed[-history.FAILED:]])

    def _process_lyrics(self, job: Job, work: Path) -> None:
        started = time.monotonic()
        shutil.rmtree(work, ignore_errors=True)
        work.mkdir()
        out = work / "lyrics.json"
        self._run(job, [sys.executable, "-m", "melodex_stems.recognize", str(job.source), str(out),
                        str(self.store.model_dir), job.model, job.language], track_progress=True)
        with self._cv:
            if job.cancelled:
                raise RuntimeError("anulowano")
            os.replace(out, self.lyrics_path(job.key))
        old = sorted(self.store.lyrics.glob("*.json"), key=lambda p: p.stat().st_mtime)[:-MAX_LYRICS]
        for p in old:
            p.unlink(missing_ok=True)
        log.info("Tekst %s: %.0f s", job.key, time.monotonic() - started)

    def _process(self, job: Job, work: Path) -> None:
        started = time.monotonic()
        shutil.rmtree(work, ignore_errors=True)
        work.mkdir()
        if job.kind == "instruments":
            titles = instruments.TITLES
            self._run(job, [sys.executable, "-m", "melodex_stems.instruments", str(job.source), str(work), str(self.store.model_dir)], track_progress=True)
        else:
            titles = {s: STEM_TITLES[s] for s in (STEMS if job.config.level else PARTS)}
            self._run(job, [sys.executable, "-m", "melodex_stems.separate", str(job.source), str(work),
                            str(self.store.model_dir), job.model, *(["level"] if job.config.level else [])], track_progress=True)
        out = work / "out"
        out.mkdir()
        codec, ext = _codec(job.config.output)
        files = {}
        for stem in titles:
            name = f"{stem}.{ext}"
            title = f"{job.title} ({titles[stem]})"
            self._run(job, ["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", str(work / f"{stem}.wav"), *codec,
                            "-metadata", f"title={title}", "-metadata", f"artist={job.artist}", str(out / name)])
            files[stem] = {"name": name, "ext": ext, "size": (out / name).stat().st_size}
        (out / "meta.json").write_text(json.dumps(
            {"model": _models(job.kind).MODELS[job.model].name, "model_id": job.model, "title": job.title, "artist": job.artist, "duration": job.duration,
             "files": files, "seconds": round(time.monotonic() - started, 1), "finished": round(time.time(), 1)}), "utf-8")
        with self._cv:
            if job.cancelled:
                raise RuntimeError("anulowano")
            final = self.result_dir(job.key, job.kind)
            shutil.rmtree(final, ignore_errors=True)
            os.replace(out, final)
        log.info("%s %s: %.0f s", "Separacja" if job.kind == "stems" else "Bez perkusji i basu", job.key, time.monotonic() - started)

    def _run(self, job: Job, cmd: list[str], track_progress: bool = False) -> None:
        cpus = sorted(os.sched_getaffinity(0))
        n = min(job.config.threads or len(cpus), len(cpus))
        # MKL_DYNAMIC: domyślnie MKL (a za nim torch) pomija wątki HT, więc separacja zajmowałaby połowę procesora.
        env = {**os.environ, "OMP_NUM_THREADS": str(n), "MKL_NUM_THREADS": str(n), "MKL_DYNAMIC": "FALSE"}
        with self._cv:
            if job.cancelled or job.preempted:
                raise RuntimeError("przerwano")
            # taskset ogranicza każdą bibliotekę (torch, onnxruntime, ffmpeg) tak samo; nice — panel ma pierwszeństwo.
            job.proc = proc = subprocess.Popen(
                ["nice", "-n", "10", "taskset", "-c", ",".join(map(str, cpus[:n])), *cmd],
                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, env=env, start_new_session=True)
        # Trzykrotny zapas względem pomiaru: limit ma przerwać zawieszenie, nie wolny procesor.
        cost = _models(job.kind).MODELS[job.model].core_seconds
        timer = threading.Timer(1800 + 3 * cost * job.duration / n, self._expire, (job, proc))
        timer.start()
        tail = b""
        try:
            assert proc.stderr is not None
            while chunk := proc.stderr.read1(4096):
                tail = (tail + chunk)[-4000:]
                if track_progress:
                    for m in _PERCENT.finditer(chunk):
                        job.progress = max(job.progress, min(0.97, int(m[1]) / 100 * 0.97))
            code = proc.wait()
        finally:
            timer.cancel()
            job.proc = None
        if code != 0:
            raise RuntimeError(f"kod {code}: {tail.decode('utf-8', 'replace').strip()[-600:]}")

    def _expire(self, job: Job, proc: subprocess.Popen) -> None:
        job.timed_out = True
        self._kill(proc)

    @staticmethod
    def _kill(proc: subprocess.Popen) -> None:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass

    # --- cache -------------------------------------------------------------------------

    def _dirs(self) -> list[Path]:
        return [d for d in self.store.results.iterdir() if d.is_dir()]

    @staticmethod
    def _size(folder: Path) -> int:
        try:
            return sum(f.stat().st_size for f in folder.iterdir())
        except OSError:
            return 0

    def _low_space(self) -> bool:
        return shutil.disk_usage(self.store.data_dir).free < MIN_FREE

    def trim_cache(self) -> None:
        """Usuwa najdawniej używane wyniki po przekroczeniu limitu albo gdy kończy się miejsce na dysku."""
        dirs = []
        for d in self._dirs():
            try:
                dirs.append((d.stat().st_mtime, self._size(d), d))
            except OSError:  # usunięty w międzyczasie
                pass
        dirs.sort(key=lambda x: x[0])
        total = sum(s for _, s, _ in dirs)
        for _, size, d in dirs[:-1]:  # najnowszy wynik zostaje zawsze
            if total <= self.store.config.cache_mb * 1024 * 1024 and not self._low_space():
                break
            shutil.rmtree(d, ignore_errors=True)
            total -= size


def _entry(job: Job, finished: float, seconds: float | None) -> dict:
    return {"key": job.key, "kind": job.kind, "model": job.model, "title": job.title, "artist": job.artist,
            "duration": job.duration, "seconds": seconds, "finished": round(finished, 1)}


def _why(job: Job, exc: Exception) -> str | None:
    """Rozpoznaje powody, na które administrator może coś poradzić."""
    text = str(exc)
    if job.timed_out:
        return "timeout"
    if (isinstance(exc, OSError) and exc.errno == errno.ENOSPC) or "No space left on device" in text:
        return "space"
    if text.startswith(("kod -9:", "kod 137:")) or any(x in text for x in ("SIGKILL", "MemoryError", "bad_alloc", "Cannot allocate memory", "not enough memory")):
        return "memory"
    if "Invalid data found" in text or ("CalledProcessError" in text and "ffmpeg" in text):
        return "file"
    return None


def job_name(kind: str, key: str) -> str:
    """Ten sam utwór może mieć naraz zadanie każdego rodzaju."""
    return key if kind == "stems" else f"{kind}-{key}"


def lyrics_name(key: str) -> str:
    return job_name("lyrics", key)


def _models(kind: str):
    return {"stems": model, "lyrics": lyrics_model, "instruments": instruments}[kind]


def _codec(output: str) -> tuple[list[str], str]:
    if output == "flac":
        return ["-c:a", "flac", "-sample_fmt", "s16"], "flac"
    return ["-c:a", "libmp3lame", "-b:a", output.removeprefix("mp3_") + "k"], "mp3"

