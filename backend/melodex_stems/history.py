"""Ostatnio ukończone zadania z czasem pracy oraz nieudane. Mały plik JSON, który przetrwa restart usługi.

Melodex liczy z niego tempo i szacuje czas czekania, więc oprócz ostatnich zadań zostaje po kilkanaście z każdego rodzaju:
seria krótkich fragmentów nie może wyprzeć pomiarów całych utworów.
"""
from __future__ import annotations

import json
import logging
import os
from collections import Counter
from pathlib import Path

log = logging.getLogger(__name__)

RECENT = 20
SAMPLES = 20            # na rodzaj pracy
FAILED = 100
SHORT = 90              # sekundy; krótsze nagrania (fragmenty dem) liczą się osobno, bo przeważa w nich wczytywanie modelu
_FIELDS = {"key": str, "kind": str, "title": str, "artist": str, "duration": (int, float), "finished": (int, float)}


def _valid(items, **more) -> list[dict]:
    if not isinstance(items, list):
        return []
    fields = {**_FIELDS, **more}
    return [e for e in items if isinstance(e, dict) and "model" in e and all(isinstance(e.get(k), t) for k, t in fields.items())]


class History:
    """Nie ma własnej blokady: woła ją kolejka pod swoją."""

    def __init__(self, path: Path):
        self._path = path
        try:
            data = json.loads(path.read_text("utf-8"))
        except (OSError, ValueError):   # brak albo uszkodzony plik: zaczynamy od nowa
            data = {}
        data = data if isinstance(data, dict) else {}
        self.done = _valid(data.get("done"), seconds=(int, float))      # od najstarszego
        self.failed = [{"error": None, "reason": None, **e} for e in _valid(data.get("failed"))][-FAILED:]

    def add(self, entry: dict) -> None:
        self.done = _trim([*self.done, entry])
        self._save()

    def set_failed(self, entries: list[dict]) -> None:
        self.failed = entries
        self._save()

    def _save(self) -> None:
        part = self._path.with_suffix(".json.part")
        try:
            part.write_text(json.dumps({"done": self.done, "failed": self.failed}, ensure_ascii=False), "utf-8")
            os.replace(part, self._path)
        except OSError as exc:          # np. pełny dysk: historia nie może zatrzymać kolejki
            log.warning("Historia kolejki nie zapisała się: %s", exc)


def _trim(done: list[dict]) -> list[dict]:
    seen, kept = Counter(), []
    for i, e in enumerate(reversed(done)):
        group = (e["kind"], e["model"], e["duration"] < SHORT)
        seen[group] += 1
        if i < RECENT or seen[group] <= SAMPLES:
            kept.append(e)
    return kept[::-1]
