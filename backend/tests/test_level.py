"""Wyrównanie podkładu: podbija ściszenia pod wokalem, nie rusza reszty."""
from __future__ import annotations

import numpy as np
import soundfile as sf

from melodex_stems import level, separate

RATE = 44100


def noise(seconds, seed):
    return np.random.default_rng(seed).normal(0, 0.1, (2, int(seconds * RATE))).astype(np.float32)


def phrases(seconds, period=4.0):
    """1 w czasie frazy, 0 w przerwie; łagodne brzegi."""
    t = np.arange(int(seconds * RATE)) / RATE
    return np.clip((np.sin(2 * np.pi * t / period) + 0.1) * 8, 0, 1).astype(np.float32)


def db(x, where):
    return 10 * np.log10((x[:, where] ** 2).mean())


def test_dips_under_vocals_are_filled_and_gaps_untouched():
    voice = phrases(24)
    music, vocals = noise(24, 1), noise(24, 2) * 3 * voice
    dipped = music * 10 ** (-4 / 20 * voice)
    out = level.fill(dipped, vocals, RATE)
    assert out.shape == dipped.shape and out.dtype == np.float32
    sung, gap = voice > 0.99, voice < 0.01
    assert db(dipped, sung) - db(music, sung) < -3.9
    assert abs(db(out, sung) - db(music, sung)) < 1.2
    assert abs(db(out, gap) - db(music, gap)) < 0.4


def test_deep_ducking_is_filled():
    voice = phrases(24)
    music = noise(24, 1)
    dipped = music * 10 ** (-10 / 20 * voice)               # kompresor nagrania ścisza muzykę pod wokalem
    out = level.fill(dipped, noise(24, 2) * 3 * voice, RATE)
    sung, gap = voice > 0.99, voice < 0.01
    assert abs(db(out, sung) - db(music, sung)) < 2
    assert abs(db(out, gap) - db(music, gap)) < 0.7


def test_nothing_to_fix_changes_nothing():
    music, silence = noise(12, 1), np.zeros((2, 12 * RATE), np.float32)
    assert np.abs(level.fill(music, silence, RATE) - music).max() < 1e-4           # bez wokalu: ten sam dźwięk
    voice = phrases(24)
    even = noise(24, 3)
    out = level.fill(even, noise(24, 4) * 3 * voice, RATE)
    assert abs(db(out, voice > 0.99) - db(even, voice > 0.99)) < 0.5


def test_real_break_and_long_solo_vocal_stay_quiet():
    voice = phrases(24)
    vocals = noise(24, 2) * 3 * voice
    broken = noise(24, 1) * 10 ** (-30 / 20 * voice)        # instrumenty naprawdę milkną, gdy ktoś śpiewa
    assert db(level.fill(broken, vocals, RATE), voice > 0.99) - db(broken, voice > 0.99) < 2.5      # tylko brzegi fraz
    alone = noise(24, 1) * 0.01                               # wokal przez cały czas: nie ma z czym porównać
    assert abs(db(level.fill(alone, noise(24, 2) * 3, RATE), slice(None)) - db(alone, slice(None))) < 0.5


def test_original_backing_stays_next_to_the_levelled_one(tmp_path):
    voice = phrases(12)
    sf.write(tmp_path / "vocals.wav", (noise(12, 2) * 3 * voice).T, RATE, subtype="FLOAT")
    sf.write(tmp_path / "instrumental.wav", (noise(12, 1) * 10 ** (-10 / 20 * voice)).T, RATE, subtype="FLOAT")
    before = (tmp_path / "instrumental.wav").read_bytes()
    separate.even_out(tmp_path)
    assert (tmp_path / "instrumental.wav").read_bytes() == before
    plain, levelled = (sf.read(tmp_path / f"{s}.wav")[0].T for s in ("instrumental", "instrumental_level"))
    assert plain.shape == levelled.shape and db(levelled, voice > 0.99) - db(plain, voice > 0.99) > 6


def test_short_and_empty_input():
    for n in (1, 100, level.SIZE + 1):
        x = np.full((2, n), 0.1, np.float32)
        assert level.fill(x, x, RATE).shape == (2, n)
