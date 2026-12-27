"""Podproces rozdzielający jeden utwór: python -m melodex_stems.separate <plik> <katalog> <katalog modelu>.

Zapisuje <katalog>/vocals.wav i <katalog>/instrumental.wav. Postęp (tqdm) trafia na stderr i czyta go kolejka.
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from . import model


def main(source: Path, out: Path, model_dir: Path) -> None:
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


if __name__ == "__main__":
    main(Path(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3]))
