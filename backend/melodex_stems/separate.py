"""Podproces rozdzielający jeden utwór: python -m melodex_stems.separate <plik> <katalog> <katalog modelu> [level].

Zapisuje <katalog>/vocals.wav i <katalog>/instrumental.wav, a z opcją level także <katalog>/instrumental_level.wav.
Postęp (tqdm) trafia na stderr i czyta go kolejka.
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from . import model


def even_out(out: Path) -> None:
    """Druga wersja podkładu, z podbitymi ściszeniami pod wokalem. Oryginalny podkład zostaje nietknięty."""
    import numpy as np
    import soundfile as sf

    from . import level

    (vocals, _), (instrumental, rate) = (sf.read(out / f"{s}.wav", dtype="float32", always_2d=True) for s in ("vocals", "instrumental"))
    done = level.fill(instrumental.T, vocals.T, rate)
    done /= max(1.0, float(np.abs(done).max()))     # ciszej tylko wtedy, gdy byłby przesterowany
    sf.write(out / "instrumental_level.wav", done.T, rate, subtype="FLOAT")


def main(source: Path, out: Path, model_dir: Path, *options: str) -> None:
    # Jednolite wejście (44,1 kHz stereo) niezależnie od formatu, próbkowania i okładki w pliku. Zmiennoprzecinkowe, bo głośne
    # MP3 po odkodowaniu przekraczają skalę nawet o 4 dB, a zapis 16-bitowy uciąłby te szczyty przed separacją.
    wav = out / "input.wav"
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", str(source), "-map", "0:a:0", "-vn",
                    "-ar", "44100", "-ac", "2", "-c:a", "pcm_f32le", str(wav)], check=True)
    sep = model.load(model_dir, out)
    sep.load_model(model.FILENAME)
    model.overlap_chunks(sep.model_instance)
    # Model nazywa podkład „other”.
    sep.separate(str(wav), custom_output_names={"Vocals": "vocals", "vocals": "vocals",
                                                "Other": "instrumental", "other": "instrumental"})
    missing = [s for s in ("vocals", "instrumental") if not (out / f"{s}.wav").is_file()]
    if missing:
        raise SystemExit(f"brak ścieżek: {missing}; są: {[p.name for p in out.iterdir()]}")
    del sep     # pamięć modelu nie jest już potrzebna
    if "level" in options:
        even_out(out)


if __name__ == "__main__":
    main(Path(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3]), *sys.argv[4:])
