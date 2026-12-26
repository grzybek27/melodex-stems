"""Jedyny model rozpoznawania tekstu. NIE jest częścią paczki: pobiera go instalator (`python -m melodex_stems.lyrics_model <katalog>`).

Wersja modelu jest przypięta do konkretnej rewizji i sprawdzana sumą SHA-256: ten sam plik i ta sama wersja usługi
mają dawać identyczny tekst.
"""
from __future__ import annotations

import hashlib
import sys
import urllib.request
from pathlib import Path

FILENAME = "cohere-transcribe-2.0-Q8_0.gguf"
REVISION = "c5ee570b152bafdede71a08da15a10526d889209"
SHA256 = "5541edf296d1c2eac72aa299d653ad750dc1161c8986e1a3df560c3f1507d9ca"
SIZE = 2352361856
URL = f"https://huggingface.co/handy-computer/cohere-transcribe-2.0-gguf/resolve/{REVISION}/{FILENAME}"
LANGUAGES = ("ar", "de", "el", "en", "es", "fr", "it", "ja", "ko", "nl", "pl", "pt", "vi", "zh")
INFO = {"name": "Cohere Transcribe 2.0", "author": "Cohere", "license": "Apache-2.0", "revision": REVISION[:8],
        "source_url": "https://huggingface.co/CohereLabs/cohere-transcribe-2.0", "languages": list(LANGUAGES)}


# Rdzeniosekundy na sekundę nagrania (pomiar na Xeon E5-2697 v3), do limitu czasu zadania.
CORE_SECONDS = 4


def is_ready(folder: Path) -> bool:
    path = folder / FILENAME  # nazwa docelowa pojawia się dopiero po sprawdzeniu sumy
    return path.is_file() and path.stat().st_size == SIZE


def fetch(folder: Path) -> None:
    if is_ready(folder):
        return
    part = folder / f"{FILENAME}.partial"
    digest = hashlib.sha256()
    with urllib.request.urlopen(URL, timeout=60) as src, part.open("wb") as dst:
        while chunk := src.read(1024 * 1024):
            digest.update(chunk)
            dst.write(chunk)
    if digest.hexdigest() != SHA256:
        part.unlink()
        raise SystemExit("Suma kontrolna modelu się nie zgadza")
    part.replace(folder / FILENAME)


if __name__ == "__main__":
    fetch(Path(sys.argv[1]))
