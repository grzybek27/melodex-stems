"""Jedyny model separacji. NIE jest częścią paczki: pobiera go instalator (`python -m melodex_stems.model <katalog>`)."""
from __future__ import annotations

import logging
import sys
from pathlib import Path

FILENAME = "vocals_mel_band_roformer.ckpt"
INFO = {"name": "Mel-Band RoFormer", "author": "Kimberley Jensen", "license": "MIT",
        "source_url": "https://huggingface.co/KimberleyJSN/melbandroformer"}
# Zmierzone: 30 s nagrania = 104 s na 4 rdzeniach Xeon E5-2697 v3, czyli ok. 14 s pracy rdzenia na sekundę dźwięku.
CORE_SECONDS = 14


def _marker(folder: Path) -> Path:
    return folder / f"{FILENAME}.ok"


def is_ready(folder: Path) -> bool:
    return _marker(folder).is_file() and (folder / FILENAME).is_file()


def load(folder: Path, out: Path | None = None):
    from audio_separator.separator import Separator
    # Próg 1.0: wynik jest ściszany tylko wtedy, gdy byłby przesterowany.
    return Separator(log_level=logging.WARNING, model_file_dir=str(folder), output_dir=str(out) if out else None,
                     output_format="WAV", normalization_threshold=1.0)


def fetch(folder: Path) -> None:
    if is_ready(folder):
        return
    load(folder).download_model_and_data(FILENAME)
    _marker(folder).touch()  # dopiero po komplecie plików (przerwane pobieranie = „brak”)


if __name__ == "__main__":
    fetch(Path(sys.argv[1]))
