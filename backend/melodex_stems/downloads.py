"""Pobieranie i usuwanie modeli. Każdy plik ma przypiętą wersję i sumę SHA-256: ten sam model daje zawsze ten sam wynik."""
from __future__ import annotations

import errno
import hashlib
import logging
import shutil
import threading
import urllib.request
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

log = logging.getLogger(__name__)
SPARE = 2 * 1024 ** 3       # tyle miejsca na dysku musi zostać po pobraniu
CHUNK = 1024 * 1024


@dataclass(frozen=True)
class File:
    name: str       # ścieżka w katalogu modeli
    size: int
    sha256: str
    url: str


class Cancelled(Exception):
    pass


class BadChecksum(Exception):
    pass


def present(folder: Path, files: tuple[File, ...]) -> bool:
    # Nazwa docelowa pojawia się dopiero po sprawdzeniu sumy.
    return all((folder / f.name).is_file() and (folder / f.name).stat().st_size == f.size for f in files)


def fetch_files(folder: Path, files: tuple[File, ...], step: Callable[[int], None] = lambda _bytes: None) -> None:
    """Brakujące pliki. `step` dostaje liczbę kolejnych bajtów i może przerwać pracę wyjątkiem."""
    for f in files:
        dst = folder / f.name
        if present(folder, (f,)):
            step(f.size)
            continue
        dst.parent.mkdir(exist_ok=True)
        part = dst.with_name(f"{dst.name}.partial")
        digest = hashlib.sha256()
        try:
            with urllib.request.urlopen(f.url, timeout=60) as src, part.open("wb") as out:
                while chunk := src.read(CHUNK):
                    digest.update(chunk)
                    out.write(chunk)
                    step(len(chunk))
            if digest.hexdigest() != f.sha256:
                raise BadChecksum(f"Suma kontrolna modelu się nie zgadza: {f.name}")
            part.replace(dst)
        finally:
            part.unlink(missing_ok=True)


@dataclass
class Download:
    files: tuple[File, ...]
    total: int
    done: int = 0
    error: str | None = None
    cancelled: bool = False
    active: bool = True


@dataclass
class Downloads:
    """Pobieranie na prośbę z panelu: po jednym modelu, w tle, z postępem i możliwością przerwania."""
    folder: Path
    _items: dict[str, Download] = field(default_factory=dict)
    _queue: deque = field(default_factory=deque)
    _lock: threading.Lock = field(default_factory=threading.Lock)
    _thread: threading.Thread | None = None

    def state(self, model_id: str) -> dict | None:
        """None = nic się nie dzieje; `error` zostaje do następnej próby."""
        with self._lock:
            d = self._items.get(model_id)
            return None if d is None else {"active": d.active, "progress": round(min(1.0, d.done / max(1, d.total)), 3), "error": d.error}

    def has_room(self, size: int) -> bool:
        with self._lock:
            waiting = sum(d.total - d.done for d in self._items.values() if d.active)
        return shutil.disk_usage(self.folder).free - waiting - size >= SPARE

    def start(self, model_id: str, files: tuple[File, ...]) -> None:
        with self._lock:
            d = self._items.get(model_id)
            if d and d.active:
                return
            self._items[model_id] = Download(files, sum(f.size for f in files))
            self._queue.append(model_id)
            if self._thread is None:
                self._thread = threading.Thread(target=self._work, name="model-download", daemon=True)
                self._thread.start()

    def cancel(self, model_id: str) -> bool:
        with self._lock:
            d = self._items.pop(model_id, None)
            if d is None:
                return False
            d.cancelled = True
            return d.active

    def stop(self) -> None:
        with self._lock:
            for d in self._items.values():
                d.cancelled = True

    def _work(self) -> None:
        while True:
            with self._lock:
                d = None
                while self._queue and d is None:
                    d = self._items.get(self._queue.popleft())
                    if d is not None and not d.active:      # ten sam model stał w kolejce dwa razy
                        d = None
                if d is None:
                    self._thread = None
                    return

            def step(count: int, d: Download = d) -> None:
                d.done += count
                if d.cancelled:
                    raise Cancelled()

            try:
                fetch_files(self.folder, d.files, step)
                with self._lock:
                    for key in [k for k, x in self._items.items() if x is d]:
                        del self._items[key]
            except Cancelled:
                pass
            except Exception as exc:
                log.warning("Pobieranie modelu nieudane: %s", exc)
                d.error = ("Zabrakło miejsca na dysku kontenera separacji." if isinstance(exc, OSError) and exc.errno == errno.ENOSPC
                           else "Pobrany plik jest uszkodzony. Spróbuj ponownie." if isinstance(exc, BadChecksum)
                           else "Nie udało się pobrać modelu. Sprawdź połączenie kontenera z internetem.")
            finally:
                d.active = False
