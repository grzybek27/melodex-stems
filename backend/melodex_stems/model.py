"""Modele separacji. NIE są częścią paczki: podstawowy pobiera instalator (`python -m melodex_stems.model <katalog>`),
a dodatkowe administrator z panelu (downloads.py). Każdy ma licencję, która pozwala używać go w sklepie."""
from __future__ import annotations

import json
import logging
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path

from .downloads import File, fetch_files, present

DEFAULT = "kim"
FILENAME = "vocals_mel_band_roformer.ckpt"


@dataclass(frozen=True)
class SeparationModel:
    id: str
    name: str
    author: str
    license: str
    source_url: str
    size: int
    # Rdzeniosekundy na sekundę nagrania (Xeon E5-2697 v3), do limitu czasu zadania.
    core_seconds: float
    files: tuple[File, ...] = ()        # puste = model z listy silnika, pobiera go sam silnik
    config: str = ""                    # plik z configs/, gdy silnik nie zna modelu

    @property
    def filename(self) -> str:
        return self.files[0].name if self.files else FILENAME

    def is_ready(self, folder: Path) -> bool:
        if self.files:
            return present(folder, self.files)
        return (folder / f"{FILENAME}.ok").is_file() and (folder / FILENAME).is_file()

    @property
    def downloads(self) -> tuple[File, ...]:
        return self.files

    def removed(self, folder: Path) -> Path:
        return folder / f"{self.id}.removed"

    def info(self) -> dict:
        return {"id": self.id, "name": self.name, "author": self.author, "license": self.license, "source_url": self.source_url, "size": self.size}


# Zmierzone: 30 s nagrania = 104 s na 4 rdzeniach, czyli ok. 14 s pracy rdzenia na sekundę dźwięku; zakładka dokłada jedną trzecią.
_KIM = SeparationModel("kim", "Mel-Band RoFormer", "Kimberley Jensen", "MIT", "https://huggingface.co/KimberleyJSN/melbandroformer", 913106900, 19)
_DUALITY = SeparationModel(
    "duality", "Mel-Band RoFormer Duality", "Aname-Tommy", "Apache-2.0", "https://huggingface.co/Aname-Tommy/Mel-Band-Roformer_Duality", 913043907, 19,
    (File("duality_roformer.ckpt", 913043907, "69c244e76d7142a948f0d41c67e293112ba84f12a28c89d24b22a3fecd9ef79e",
          "https://huggingface.co/Aname-Tommy/Mel-Band-Roformer_Duality/resolve/07a189ffdceb69db0ddacc5175569bef59850016/duality_v1.ckpt"),),
    "duality_roformer.yaml")
# Zmierzone na czterech próbach po 15 s ze znanym podkładem, przy tym samym czasie pracy: Duality zostawia w podkładzie 13 dB mniej wokalu
# (-48 zamiast -35 dB), a podstawowy wierniej oddaje muzykę (16,7 zamiast 16,4 dB). Średnia obu nie była lepsza od podstawowego.
MODELS = {m.id: m for m in (_KIM, _DUALITY)}


def is_ready(folder: Path, model_id: str = DEFAULT) -> bool:
    return MODELS[model_id].is_ready(folder)


def load(folder: Path, out: Path | None = None):
    from audio_separator.separator import Separator
    # Próg 1.0: wynik jest ściszany tylko wtedy, gdy byłby przesterowany.
    return Separator(log_level=logging.WARNING, model_file_dir=str(folder), output_dir=str(out) if out else None,
                     output_format="WAV", normalization_threshold=1.0)


def prepare(folder: Path, model_id: str, out: Path):
    """Silnik z wczytanym modelem."""
    m, sep = MODELS[model_id], load(folder, out)
    if m.config:    # silnik ma własną listę modeli; ten podajemy mu wprost
        config = folder / m.config
        shutil.copyfile(Path(__file__).parent / "configs" / m.config, config)
        sep.download_model_files = lambda _name: (m.filename, "MDXC", m.name, str(folder / m.filename), m.config)
    sep.load_model(m.filename)
    overlap_chunks(sep.model_instance)
    return sep


def overlap_chunks(engine) -> None:
    """Kawałki (11 s) zachodzą na siebie w jednej czwartej, a silnik płynnie między nimi przechodzi.

    Ustawienie modelu to brak zakładki: na brzegu kawałka model zna tylko połowę otoczenia i co 11 s było słychać skok
    (zmierzone: w ostatnich 50 ms błąd większy średnio o 7 dB, w promieniu 0,1 s od łączenia o 1,7 dB). Zakładka 25% daje
    tyle co 50% i 75% (różnica 0,03 dB). Silnik sam umie tylko całkowite krotności, czyli od razu dwa razy dłuższą pracę.
    """
    plan = engine._roformer_chunk_starts
    engine._roformer_chunk_starts = lambda length, chunk, step: plan(length, chunk, chunk * 3 // 4)


def fetch(folder: Path) -> None:
    """Podstawowy model i te, których wymagają ustawienia (nowa wersja usługi mogła przypiąć inny plik)."""
    try:
        chosen = json.loads((folder.parent / "config.json").read_text("utf-8")).get("separation_model")
    except (OSError, ValueError, AttributeError):
        chosen = None
    for model_id in dict.fromkeys((DEFAULT, chosen if chosen in MODELS else DEFAULT)):
        m = MODELS[model_id]
        if m.is_ready(folder):
            continue
        if m.files:
            fetch_files(folder, m.files)
        else:
            load(folder).download_model_and_data(FILENAME)
            (folder / f"{FILENAME}.ok").touch()  # dopiero po komplecie plików (przerwane pobieranie = „brak”)


if __name__ == "__main__":
    fetch(Path(sys.argv[1]))
