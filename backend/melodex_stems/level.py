"""Wyrównanie podkładu: tam, gdzie wokal zagłuszał instrumenty, separacja zostawia krótkie ściszenia.

Muzyka „wraca” wtedy w przerwach między frazami i to falowanie słychać. W każdym paśmie poziom pod wokalem jest więc
porównywany z poziomem w najbliższych miejscach bez wokalu i podbijany do niego, najwyżej o MAX_GAIN. Miejsca bez wokalu
zostają nietknięte, a tam, gdzie instrumenty naprawdę milkną (dużo głębszy spadek), nie ma czego podbijać.
"""
from __future__ import annotations

import numpy as np
from scipy.fft import irfft, rfft
from scipy.ndimage import uniform_filter1d

SIZE, HOP = 4096, 1024
EDGES = (120, 250, 500, 1000, 2000, 4000, 8000)     # granice pasm w Hz
LOCAL, PHRASE, AROUND = 0.3, 1.5, 10.0       # s: chwilowy poziom (dłużej niż przerwa między uderzeniami perkusji), fraza, otoczenie
# W głośnych nagraniach kompresor ścisza muzykę pod wokalem nawet o 10 dB; 6 dB podbicia zostawiało wtedy połowę spadku.
SPARE, MAX_GAIN, BREAK = 0.5, 12.0, 21.0    # dB: zwykłe wahania, największe podbicie, prawdziwa przerwa instrumentów
EDGE = 3.0                                  # dB: tyle chwilowy poziom może po podbiciu przekroczyć odniesienie
ENOUGH = 0.1                                # tyle otoczenia musi być bez wokalu, żeby było z czym porównać
BLOCK = 512                         # ramek naraz: pamięć nie zależy od długości utworu


def _frames(x: np.ndarray, count: int):
    """Kolejne bloki widma; x ma już dopełnione brzegi."""
    window = np.sqrt(np.hanning(SIZE + 1)[:-1]).astype(np.float32)
    for a in range(0, count, BLOCK):
        idx = np.arange(a, min(a + BLOCK, count))
        yield idx, rfft(np.stack([x[:, i * HOP:i * HOP + SIZE] for i in idx], 1) * window, axis=2)


def _levels(x: np.ndarray, count: int, bounds: np.ndarray) -> np.ndarray:
    out = np.empty((count, len(bounds)), np.float32)
    for idx, spec in _frames(x, count):
        out[idx] = np.add.reduceat((spec.real ** 2 + spec.imag ** 2).mean(0), bounds, axis=1)
    return out


def gains(instrumental: np.ndarray, vocals: np.ndarray, rate: float) -> np.ndarray:
    """Podbicie w dB dla każdej ramki i pasma. Wejście: moc w pasmach, `rate`: ramek na sekundę."""
    size = lambda seconds: max(1, round(seconds * rate)) | 1    # noqa: E731
    smooth = lambda x, seconds: uniform_filter1d(x, size(seconds), axis=0, mode="nearest")      # noqa: E731
    level, voice = (10 * np.log10(smooth(p, LOCAL) + 1e-9) for p in (instrumental, vocals))
    covered = 1 / (1 + np.exp(np.clip((level - voice) / 1.5, -60, 60)))        # 0–1: na ile wokal zagłusza to pasmo
    sounding = np.clip((level - level.max(0) + 45) / 10, 0, 1)   # cisza (wstęp, pauza) nie jest odniesieniem
    free = (1 - covered) * sounding + 1e-6
    share = smooth(free, AROUND)
    reference = smooth(level * free, AROUND) / share
    under = covered * sounding + 1e-6
    missing = reference - smooth(level * under, PHRASE) / smooth(under, PHRASE)
    known = np.clip(share / ENOUGH - 0.5, 0, 1)
    real_break = np.clip((BREAK - (reference - level)) / 5, 0, 1)
    gain = np.clip(missing - SPARE, 0, MAX_GAIN) * covered * known * real_break
    gain = np.minimum(gain, np.maximum(reference - level + EDGE, 0))    # koniec frazy: muzyka już wróciła, nie podbijaj dalej
    return smooth(gain, 0.15)


def fill(instrumental: np.ndarray, vocals: np.ndarray, rate: int) -> np.ndarray:
    """Wyrównany podkład; tablice (kanały, próbki)."""
    length = instrumental.shape[1]
    count = (length + SIZE) // HOP + 1
    pad = ((0, 0), (SIZE, count * HOP + SIZE - length))
    inst, voc = (np.pad(x[:, :length], pad) for x in (instrumental, vocals))
    freqs = np.fft.rfftfreq(SIZE, 1 / rate)
    bounds = np.concatenate([[0], np.searchsorted(freqs, EDGES)])
    gain = gains(_levels(inst, count, bounds), _levels(voc, count, bounds), rate / HOP)
    # Między środkami pasm wzmocnienie przechodzi płynnie.
    centers = np.log2(np.sqrt(np.array((60, *EDGES)) * np.array((*EDGES, 16000))))
    at = np.clip(np.interp(np.log2(np.maximum(freqs, 20)), centers, np.arange(len(centers))), 0, len(centers) - 1)
    low = np.minimum(at.astype(int), len(centers) - 2)
    part = (at - low).astype(np.float32)
    window = np.sqrt(np.hanning(SIZE + 1)[:-1]).astype(np.float32) * (2 * HOP / SIZE)
    out = np.zeros_like(inst)
    for idx, spec in _frames(inst, count):
        g = gain[idx][:, low] * (1 - part) + gain[idx][:, low + 1] * part
        wave = irfft(spec * np.power(10, g / 20, dtype=np.float32), SIZE, axis=2) * window
        for k, i in enumerate(idx):
            out[:, i * HOP:i * HOP + SIZE] += wave[:, k]
    return out[:, SIZE:SIZE + length]
