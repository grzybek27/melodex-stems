"""Kolejka separacji: jedno zadanie naraz, osobny proces na utwór, wyniki w cache (LRU).

Osobny proces: pamięć modelu wraca do systemu po każdym utworze, zadanie da się przerwać,
a brak RAM zabija tylko jedno zadanie, nie całą usługę.
"""
from __future__ import annotations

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

from . import model
from .config import Store, WorkerConfig

log = logging.getLogger(__name__)

STEMS = ("vocals", "instrumental")
STEM_TITLES = {"vocals": "wokal", "instrumental": "podkład"}
MIN_FREE = 2 * 1024 ** 3        # tyle miejsca musi zostać na dysku przed startem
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
    proc: subprocess.Popen | None = None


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
        self._thread = threading.Thread(target=self._loop, name="stems-worker", daemon=True)
        self._thread.start()

    # --- odczyt --------------------------------------------------------------------

    def result_dir(self, key: str) -> Path:
        return self.store.results / key

    def describe(self, key: str) -> dict | None:
        with self._cv:
            job = self._jobs.get(key)
            if job:
                pos = self._queue.index(key) + 1 if key in self._queue else 0
                return {"status": job.status, "progress": round(job.progress, 3), "error": job.error,
                        "queue_position": pos, "files": None}
        meta = self._meta(self.result_dir(key))
        if meta is None:
            return None
        return {"status": "ready", "progress": 1.0, "error": None,
                "queue_position": 0, "files": meta["files"]}

    @staticmethod
    def _meta(folder: Path) -> dict | None:
        try:
            return json.loads((folder / "meta.json").read_text("utf-8"))
        except (OSError, ValueError):
            return None

    def file(self, key: str, stem: str) -> Path | None:
        folder = self.result_dir(key)
        meta = self._meta(folder)
        if not meta or stem not in meta["files"]:
            return None
        try:
            os.utime(folder)  # „ostatnio używany” dla sprzątania cache
        except OSError:       # właśnie usunięty z cache
            return None
        path = folder / meta["files"][stem]["name"]
        return path if path.is_file() else None

    def stats(self) -> dict:
        with self._cv:
            active = next((j.key for j in self._jobs.values() if j.status == "processing"), None)
            queued = len(self._queue)
        return {"active": active, "queued": queued, "cache_bytes": sum(self._size(d) for d in self._dirs()),
                "cache_items": len(self._dirs())}

    # --- zlecanie --------------------------------------------------------------------

    def check_capacity(self) -> None:
        with self._cv:
            if sum(j.status in ("queued", "processing") for j in self._jobs.values()) >= self.store.config.max_queue:
                raise TooBusy()
        self.trim_cache()
        if self._low_space():
            raise NoSpace()

    def submit(self, key: str, source: Path, title: str, artist: str, duration: float) -> bool:
        """True, gdy przyjęto; False, gdy takie zadanie już trwa (równoległe żądanie)."""
        self.check_capacity()
        with self._cv:
            old = self._jobs.get(key)
            if old and old.status in ("queued", "processing"):
                return False
            self._jobs[key] = Job(key, self.store.config, source, title, artist, duration)
            self._queue.append(key)
            self._cv.notify()
            return True

    def cancel(self, key: str) -> bool:
        """Przerywa zadanie i usuwa gotowy wynik."""
        found = False
        with self._cv:
            job = self._jobs.get(key)
            if job:
                found = True
                job.cancelled = True
                if key in self._queue:
                    self._queue.remove(key)
                    job.source.unlink(missing_ok=True)
                self._jobs.pop(key, None)   # od razu: ponowne zlecenie nie może trafić na umierające zadanie
                if job.proc:
                    self._kill(job.proc)
        folder = self.result_dir(key)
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
                while not self._queue and not self._stop:
                    self._cv.wait()
                if self._stop:
                    return
                job = self._jobs[self._queue.popleft()]
                job.status = "processing"
            work = self.store.tmp / f"work-{job.source.name}"
            try:
                self._process(job, work)
                self._forget(job)
                self.trim_cache()
            except Exception as exc:
                if not job.cancelled:
                    log.warning("Separacja %s nieudana: %s", job.key, exc)
                    job.status, job.error = "error", "Nie udało się rozdzielić utworu"
            finally:
                job.source.unlink(missing_ok=True)
                shutil.rmtree(work, ignore_errors=True)

    def _forget(self, job: Job) -> None:
        with self._cv:
            if self._jobs.get(job.key) is job:  # klucz mógł już dostać nowe zadanie
                del self._jobs[job.key]

    def _process(self, job: Job, work: Path) -> None:
        started = time.monotonic()
        shutil.rmtree(work, ignore_errors=True)
        work.mkdir()
        self._run(job, [sys.executable, "-m", "melodex_stems.separate", str(job.source), str(work),
                        str(self.store.model_dir)], track_progress=True)
        out = work / "out"
        out.mkdir()
        codec, ext = _codec(job.config.output)
        files = {}
        for stem in STEMS:
            name = f"{stem}.{ext}"
            title = f"{job.title} ({STEM_TITLES[stem]})"
            self._run(job, ["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", str(work / f"{stem}.wav"), *codec,
                            "-metadata", f"title={title}", "-metadata", f"artist={job.artist}", str(out / name)])
            files[stem] = {"name": name, "ext": ext, "size": (out / name).stat().st_size}
        (out / "meta.json").write_text(json.dumps(
            {"model": model.INFO["name"], "files": files, "seconds": round(time.monotonic() - started, 1)}), "utf-8")
        with self._cv:
            if job.cancelled:
                raise RuntimeError("anulowano")
            final = self.result_dir(job.key)
            shutil.rmtree(final, ignore_errors=True)
            os.replace(out, final)
        log.info("Separacja %s: %.0f s", job.key, time.monotonic() - started)

    def _run(self, job: Job, cmd: list[str], track_progress: bool = False) -> None:
        cpus = sorted(os.sched_getaffinity(0))
        n = min(job.config.threads or len(cpus), len(cpus))
        env = {**os.environ, "OMP_NUM_THREADS": str(n), "MKL_NUM_THREADS": str(n)}
        with self._cv:
            if job.cancelled:
                raise RuntimeError("anulowano")
            # taskset ogranicza każdą bibliotekę (torch, onnxruntime, ffmpeg) tak samo; nice — panel ma pierwszeństwo.
            job.proc = proc = subprocess.Popen(
                ["nice", "-n", "10", "taskset", "-c", ",".join(map(str, cpus[:n])), *cmd],
                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, env=env, start_new_session=True)
        # Trzykrotny zapas względem pomiaru: limit ma przerwać zawieszenie, nie wolny procesor.
        timer = threading.Timer(1800 + 3 * model.CORE_SECONDS * job.duration / n, self._kill, (proc,))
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


def _codec(output: str) -> tuple[list[str], str]:
    if output == "flac":
        return ["-c:a", "flac"], "flac"
    return ["-c:a", "libmp3lame", "-b:a", output.removeprefix("mp3_") + "k"], "mp3"

