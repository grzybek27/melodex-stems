"""Utwór bez perkusji i utwór bez basu: python -m melodex_stems.instruments <plik> <katalog> <katalog modeli>.

Sieć SC-Former (sc_former.py) rozpoznaje instrument, a wynik to oryginał minus ten instrument: wokal i reszta muzyki nie
przechodzą przez sieć. Utwór czytamy i zapisujemy kawałkami, więc pamięć nie zależy od jego długości.
To dodatek niezależny od rozdzielania na wokal i podkład. Modelu nie pobiera instalator, tylko Melodex po włączeniu funkcji.
"""
from __future__ import annotations

import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from .downloads import File, present

DEFAULT = "scformer"
NAMES = {"no_drums": "drums", "no_bass": "bass"}        # wynik -> czego w nim nie ma
TITLES = {"no_drums": "bez perkusji", "no_bass": "bez basu"}
RATE = 44100
CHUNK = 8 * RATE            # na takich kawałkach model był uczony
SOURCES = ("vocals", "bass", "drums", "other")
_NET = dict(sources=SOURCES, dims=(16, 32, 64, 128), nfft=4096, hop_size=1024, band_SR=(0.05, 0.2, 0.2, 0.2, 0.35), band_stride=(1, 2, 4, 6, 10),
            band_kernel=(3, 2, 4, 6, 10), conv_depths=(3, 3, 3, 3, 3), conv_expansion=4, conv_kernel=3, num_dplayer=6, heads=8, dim_head=64, ff_mult=4)


@dataclass(frozen=True)
class InstrumentsModel:
    id: str
    name: str
    author: str
    license: str
    source_url: str
    files: tuple[File, ...]
    core_seconds: float         # rdzeniosekundy na sekundę nagrania (Xeon E5-2697 v3), do limitu czasu zadania

    def is_ready(self, folder: Path) -> bool:
        return present(folder, self.files)

    @property
    def downloads(self) -> tuple[File, ...]:
        return self.files

    def removed(self, folder: Path) -> Path:
        return folder / f"{self.id}.removed"

    def info(self) -> dict:
        return {"id": self.id, "name": self.name, "author": self.author, "license": self.license, "source_url": self.source_url, "size": sum(f.size for f in self.files)}


# Próba na 8 utworach o znanych ścieżkach (zgodność z prawdziwym nagraniem bez instrumentu): perkusja 25,1 dB, bas 10,5 dB.
# Trzynaście razy większy BS-RoFormer: 25,2 i 8,4 dB, a liczy osiem razy dłużej.
_URL = "https://github.com/ZFTurbo/Music-Source-Separation-Training/releases"
MODELS = {DEFAULT: InstrumentsModel(
    DEFAULT, "SC-Former Small", "ZFTurbo", "MIT", f"{_URL}/tag/v1.0.24",
    (File("scformer_small_4stems.ckpt", 40268927, "34e1d65708d77491012aeeda3c0a84a6e8da67bc967c75bc2fabcb7ed541f3cb",
          f"{_URL}/download/v1.0.24/scformer_fp16_musdb_moises_sdr_9.3759.ckpt"),), 4)}


def load(folder: Path):
    """Funkcja: tablica (2, CHUNK) -> {perkusja, bas} jako tablica (2, 2, CHUNK) w kolejności NAMES."""
    import torch

    from .sc_former import SCFormer

    net = SCFormer(**_NET)
    state = torch.load(folder / MODELS[DEFAULT].files[0].name, map_location="cpu", weights_only=True)
    net.load_state_dict({k: v.float() for k, v in state.get("state_dict", state).items()})
    net.eval()
    wanted = [SOURCES.index(s) for s in NAMES.values()]

    def separate(x):
        with torch.inference_mode():
            return net(torch.from_numpy(x.copy())[None], active_stem_ids=wanted)[0].numpy()

    return separate


def remove(source: Path, out: Path, separate, chunk: int = CHUNK, step=lambda _done: None) -> None:
    """Zapisuje <out>/no_drums.wav i <out>/no_bass.wav. Kawałki zachodzą na siebie w połowie, a ich wagi rosną i maleją liniowo, więc suma jest stała."""
    import numpy as np
    import soundfile as sf

    half = chunk // 2
    rise = (np.arange(half, dtype=np.float32) + 0.5) / half
    peaks = dict.fromkeys(NAMES, 0.0)
    with sf.SoundFile(source) as src:
        length, rate = src.frames, src.samplerate
        files = {n: sf.SoundFile(out / f"{n}.wav", "w", rate, 2, "FLOAT") for n in NAMES}
        try:
            window = np.zeros((2, 2 * half), np.float32)
            tail = np.zeros((len(NAMES), 2, half), np.float32)
            count, left = -(-length // half) + 1, length
            for i in range(count):
                block = src.read(half, dtype="float32", always_2d=True).T
                window[:, :half] = window[:, half:]
                window[:, half:] = 0
                window[:, half:half + block.shape[1]] = block
                found = separate(window)
                if i:           # przed pierwszym kawałkiem jest tylko cisza dopełnienia
                    size = min(half, left)
                    left -= size
                    rest = window[None, :, :half] - (tail + found[..., :half] * rise)
                    for n, data in zip(NAMES, rest):
                        files[n].write(data[:, :size].T)
                        peaks[n] = max(peaks[n], float(np.abs(data[:, :size]).max()))
                tail = found[..., half:] * rise[::-1]
                step((i + 1) / count)
        finally:
            for f in files.values():
                f.close()
    for n, peak in peaks.items():
        if peak > 1:            # ciszej tylko wtedy, gdy byłby przesterowany
            loud = out / f"{n}.wav"
            quiet = out / f"{n}.part.wav"
            with sf.SoundFile(loud) as a, sf.SoundFile(quiet, "w", rate, 2, "FLOAT") as b:
                for data in a.blocks(1 << 18, dtype="float32", always_2d=True):
                    b.write(data / peak)
            quiet.replace(loud)


def main(source: Path, out: Path, model_dir: Path) -> None:
    wav = out / "input.wav"     # jak w separate.py: zmiennoprzecinkowe, bo głośne MP3 po odkodowaniu przekraczają skalę
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", str(source), "-map", "0:a:0", "-vn",
                    "-ar", str(RATE), "-ac", "2", "-c:a", "pcm_f32le", "-rf64", "auto", str(wav)], check=True)
    remove(wav, out, load(model_dir), step=lambda done: print(f"{round(done * 100)}%|", file=sys.stderr, flush=True))


if __name__ == "__main__":
    main(*map(Path, sys.argv[1:4]))
