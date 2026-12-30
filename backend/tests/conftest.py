"""Wspólne atrapy modeli (ffmpeg i gotowy JSON): testy trwają sekundy."""
from __future__ import annotations

import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from melodex_stems import jobs as jobs_mod
from melodex_stems import downloads, instruments, lyrics_model, model
from melodex_stems.main import create_app

FAKE = """
import sys, time, subprocess, pathlib
src, out, delay = sys.argv[1], pathlib.Path(sys.argv[2]), float(sys.argv[3])
sys.stderr.write(" 40%|####      | 2/5\\r"); sys.stderr.flush()
time.sleep(delay)
if delay < 0.01 and pathlib.Path(src).read_bytes()[:3] == b"BAD": raise SystemExit("zepsuty plik")
for s in (("no_drums", "no_bass") if "instruments" in sys.argv else ("vocals", "instrumental", *(["instrumental_level"] if "level" in sys.argv else []))):
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", src, "-c:a", "pcm_s32le", str(out / f"{s}.wav")], check=True)
"""


FAKE_LYRICS = """
import json, sys, time, pathlib
if pathlib.Path(sys.argv[1]).read_bytes()[:3] == b"BAD": raise SystemExit("zepsuty plik")
sys.stderr.write(" 50%| 1/2\\n"); sys.stderr.flush()
time.sleep(float(sys.argv[3]))
json.dump({"text": "la la", "lines": [{"start": 0.5, "end": 1.0, "text": "la la"}], "language": sys.argv[4] or None,
           "model": "atrapa", "model_id": sys.argv[5]}, open(sys.argv[2], "w"))
"""


@pytest.fixture(scope="session")
def audio(tmp_path_factory) -> bytes:
    p = tmp_path_factory.mktemp("a") / "x.mp3"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=duration=2", "-b:a", "128k", str(p)], check=True)
    return p.read_bytes()


@pytest.fixture()
def app(tmp_path, monkeypatch):
    fake = tmp_path / "fake.py"
    fake.write_text(FAKE)
    fake_lyrics = tmp_path / "fake_lyrics.py"
    fake_lyrics.write_text(FAKE_LYRICS)
    delay = {"s": 0.0}
    real_run = jobs_mod.JobManager._run

    def run(self, job, cmd, track_progress=False):
        if "melodex_stems.separate" in cmd:
            cmd = [sys.executable, str(fake), cmd[3], cmd[4], str(delay["s"]), *cmd[6:]]
        elif "melodex_stems.instruments" in cmd:
            cmd = [sys.executable, str(fake), cmd[3], cmd[4], str(delay["s"]), "instruments"]
        elif "melodex_stems.recognize" in cmd:
            cmd = [sys.executable, str(fake_lyrics), cmd[3], cmd[4], str(delay["s"]), cmd[7], cmd[6]]
        return real_run(self, job, cmd, track_progress)

    monkeypatch.setattr(jobs_mod.JobManager, "_run", run)
    monkeypatch.setattr(jobs_mod, "MIN_FREE", 0)
    a = create_app(tmp_path / "data")
    (a.state.store.model_dir / model.FILENAME).touch()
    (a.state.store.model_dir / f"{model.FILENAME}.ok").touch()
    monkeypatch.setattr(lyrics_model, "MODELS", {k: replace(m, files=((f"{k}.bin", 0, ""),)) for k, m in lyrics_model.MODELS.items()})
    for k in lyrics_model.MODELS:
        (a.state.store.model_dir / f"{k}.bin").touch()
    monkeypatch.setattr(instruments, "MODELS", {k: replace(m, files=(downloads.File(f"{k}.bin", 0, "", ""),)) for k, m in instruments.MODELS.items()})
    (a.state.store.model_dir / "scformer.bin").touch()
    a.state.delay = delay
    return a


@pytest.fixture()
def client(app):
    with TestClient(app) as c:
        yield c

