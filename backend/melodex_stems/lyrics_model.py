"""Modele rozpoznawania tekstu. NIE są częścią paczki: pobiera je instalator (`python -m melodex_stems.lyrics_model <katalog>`).

Wersje modeli są przypięte do konkretnych rewizji i sprawdzane sumą SHA-256: ten sam plik i ta sama wersja usługi
mają dawać identyczny tekst.
"""
from __future__ import annotations

import hashlib
import sys
import urllib.request
from dataclasses import dataclass
from pathlib import Path

DEFAULT = "cohere"      # średnio najdokładniejszy w pomiarach na piosenkach; pracuje też w tle


@dataclass(frozen=True)
class LyricsModel:
    id: str
    name: str
    author: str
    license: str
    source_url: str
    repo: str                                  # skąd pobieramy pliki
    revision: str
    files: tuple[tuple[str, int, str], ...]    # ścieżka w katalogu modeli, rozmiar, SHA-256
    languages: tuple[str, ...]                 # pusta = model sam rozpoznaje ok. 100 języków
    core_seconds: float                        # rdzeniosekundy na sekundę nagrania (Xeon E5-2697 v3), do limitu czasu zadania

    def is_ready(self, folder: Path) -> bool:
        # Nazwa docelowa pojawia się dopiero po sprawdzeniu sumy.
        return all((folder / name).is_file() and (folder / name).stat().st_size == size for name, size, _ in self.files)

    def info(self) -> dict:
        return {"id": self.id, "name": self.name, "author": self.author, "license": self.license, "revision": self.revision[:8],
                "source_url": self.source_url, "languages": list(self.languages)}


_COHERE = LyricsModel(
    "cohere", "Cohere Transcribe 2.0", "Cohere", "Apache-2.0", "https://huggingface.co/CohereLabs/cohere-transcribe-2.0",
    "handy-computer/cohere-transcribe-2.0-gguf", "c5ee570b152bafdede71a08da15a10526d889209",
    (("cohere-transcribe-2.0-Q8_0.gguf", 2352361856, "5541edf296d1c2eac72aa299d653ad750dc1161c8986e1a3df560c3f1507d9ca"),),
    ("ar", "de", "el", "en", "es", "fr", "it", "ja", "ko", "nl", "pl", "pt", "vi", "zh"), 4)
_WHISPER = LyricsModel(
    "whisper", "Whisper large-v3", "OpenAI", "MIT", "https://huggingface.co/openai/whisper-large-v3",
    "Systran/faster-whisper-large-v3", "edaa852ec7e145841d8ffdb056a99866b5f0a478",
    (("whisper-large-v3/config.json", 2394, "a9306624f5ec14270a014b647e5c316b6e03a662c369758d1b90697a7b0655b9"),
     ("whisper-large-v3/preprocessor_config.json", 340, "7ccc62c6f2765af1f3b46c00c9b5894426835a05021c8b9c01eecb6dfb542711"),
     ("whisper-large-v3/tokenizer.json", 2480617, "6d8cbd7cd0d8d5815e478dac67b85a26bbe77c1f5e0c6d76d1ce2abc0e5f21ca"),
     ("whisper-large-v3/vocabulary.json", 1068114, "c69260f2ab26d659b7c398f9a2b2b48ed0df16c3b47d7326782fd9cba71690c1"),
     ("whisper-large-v3/model.bin", 3087284237, "69f74147e3334731bc3a76048724833325d2ec74642fb52620eda87352e3d4f1")),
    (), 4)
MODELS = {m.id: m for m in (_COHERE, _WHISPER)}


def fetch(folder: Path) -> None:
    for model in MODELS.values():
        for name, size, sha256 in model.files:
            dst = folder / name
            if dst.is_file() and dst.stat().st_size == size:
                continue
            dst.parent.mkdir(exist_ok=True)
            part = dst.with_name(f"{dst.name}.partial")
            digest = hashlib.sha256()
            url = f"https://huggingface.co/{model.repo}/resolve/{model.revision}/{dst.name}"
            with urllib.request.urlopen(url, timeout=60) as src, part.open("wb") as out:
                while chunk := src.read(1024 * 1024):
                    digest.update(chunk)
                    out.write(chunk)
            if digest.hexdigest() != sha256:
                part.unlink()
                raise SystemExit(f"Suma kontrolna modelu się nie zgadza: {name}")
            part.replace(dst)


if __name__ == "__main__":
    fetch(Path(sys.argv[1]))
