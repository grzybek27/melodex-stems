"""Podgląd samej usługi dla panelu: dziennik i użycie procesora przez kontener."""
from __future__ import annotations

import logging
import threading
import time
from collections import deque
from pathlib import Path

LINES = 500
CPU_STAT = Path("/sys/fs/cgroup/cpu.stat")
WINDOW = 2.0        # s; krótszy pomiar zbyt mocno skacze


class LogBuffer(logging.Handler):
    """Ostatnie wpisy od startu usługi; całość: journalctl -u melodex-stems."""

    def __init__(self):
        super().__init__(logging.INFO)
        self.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s", "%Y-%m-%d %H:%M:%S"))
        self._lines: deque[str] = deque(maxlen=LINES)

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self._lines.append(self.format(record))
        except Exception:
            self.handleError(record)

    def text(self) -> str:
        return "\n".join(self._lines.copy())


class CpuMeter:
    """Jaka część rdzeni kontenera pracowała od poprzedniego odczytu; None, gdy system tego nie podaje."""

    def __init__(self, cpus: int):
        self._cpus, self._lock, self._value = cpus, threading.Lock(), None
        self._last = (time.monotonic(), self._used())

    @staticmethod
    def _used() -> float | None:
        try:
            return int(dict(x.split() for x in CPU_STAT.read_text().splitlines())["usage_usec"]) / 1e6
        except (OSError, ValueError, KeyError):
            return None

    def read(self) -> float | None:
        with self._lock:
            (then, before), now = self._last, time.monotonic()
            if now - then >= WINDOW:
                used = self._used()
                self._last = (now, used)
                self._value = None if used is None or before is None else round(min(1.0, max(0.0, (used - before) / (now - then) / self._cpus)), 3)
            return self._value
