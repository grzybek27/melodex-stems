"""Konfiguracja usługi separacji: ścieżki ze środowiska, reszta w data/config.json (edytowana z panelu Melodex)."""
from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

VERSION = "1.2.2"


def cpu_count() -> int:
    return len(os.sched_getaffinity(0))


class WorkerConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    threads: int = Field(0, ge=0, le=256)                       # 0 = wszystkie rdzenie kontenera
    output: str = Field("flac", pattern="^(flac|mp3_320)$")
    cache_mb: int = Field(8192, ge=512, le=1024 * 1024)
    max_queue: int = Field(4, ge=1, le=50)
    level: bool = True                                          # druga wersja podkładu, z wyrównanymi ściszeniami pod wokalem
    separation_model: Literal["kim", "duality"] = "kim"   # nazwa inna niż w wersji 1.0, której wartości już nie znamy
    paused: bool = False                                        # wstrzymana kolejka nie zaczyna nowych zadań


class Store:
    def __init__(self, data_dir: Path):
        self.data_dir = data_dir
        self.results = data_dir / "results"
        self.tmp = data_dir / "tmp"
        self.model_dir = data_dir / "models"
        self.lyrics = data_dir / "lyrics"
        for d in (self.results, self.tmp, self.model_dir, self.lyrics):
            d.mkdir(parents=True, exist_ok=True)
        self._path = data_dir / "config.json"
        self._lock = threading.Lock()
        self._config = self._load()

    def _load(self) -> WorkerConfig:
        try:
            saved = json.loads(self._path.read_text("utf-8"))
            # Pola usunięte w nowszej wersji pomijamy, zamiast tracić pozostałe ustawienia.
            return WorkerConfig.model_validate({k: v for k, v in saved.items() if k in WorkerConfig.model_fields})
        except FileNotFoundError:
            return WorkerConfig()
        except (ValueError, AttributeError):  # uszkodzony plik nie może blokować startu usługi
            self._path.replace(self._path.with_suffix(".json.bad"))
            return WorkerConfig()

    @property
    def config(self) -> WorkerConfig:
        return self._config

    def update(self, changes: dict) -> WorkerConfig:
        with self._lock:
            new = WorkerConfig.model_validate({**self._config.model_dump(), **changes})
            part = self._path.with_suffix(".json.part")
            part.write_text(json.dumps(new.model_dump(), indent=2), "utf-8")
            os.replace(part, self._path)
            self._config = new
            return new
