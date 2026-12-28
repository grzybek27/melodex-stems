"""Plik miksera: kanały w ustalonej kolejności, zgodne co do próbki ze ścieżkami."""
from __future__ import annotations

import os
import shutil
import subprocess
from array import array

import pytest

from melodex_stems import mix


def pcm(path) -> array:
    return array("h", subprocess.run(["ffmpeg", "-v", "error", "-i", str(path), "-f", "s16le", "-"], capture_output=True, check=True).stdout)


@pytest.mark.parametrize("ext,codec", [("flac", ["-c:a", "flac"]), ("mp3", ["-c:a", "libmp3lame", "-b:a", "320k"])])
def test_channels_match_stems(tmp_path, ext, codec):
    files = []
    for name, f in (("vocals", 300), ("instrumental", 90)):
        files.append(tmp_path / f"{name}.{ext}")
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"aevalsrc=0.4*sin(2*PI*({f}+7*t)*t)|0.3*sin(2*PI*({f}+11*t)*t):s=44100:d=12",
                        *codec, str(files[-1])], check=True)
    x = pcm(mix.ensure(tmp_path, *files, tmp_path))
    for n, f in enumerate(files):
        want = pcm(f)
        assert len(x) == len(want) * 2
        for side in (0, 1):
            assert max(abs(a - b) for a, b in zip(x[n * 2 + side::4], want[side::2])) <= 1, (n, side)


@pytest.mark.parametrize("times", [1, 2])
def test_stems_replaced_meanwhile(tmp_path, monkeypatch, times):
    """Utwór rozdzielił się od nowa, gdy powstawał plik miksera. W nowym folderze nie może zostać plik z poprzednich ścieżek."""
    folder, tmp, names, real, runs = tmp_path / "1_1", tmp_path / "tmp", ("vocals.flac", "instrumental.flac"), mix._join, []

    def separate(hz):
        """Jak w jobs.py: nowy wynik powstaje obok, a potem zajmuje miejsce poprzedniego."""
        out = tmp_path / "work"
        out.mkdir()
        for name in names:
            subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"sine={hz}:d=1:r=44100", "-ac", "2", str(out / name)], check=True)
        shutil.rmtree(folder, ignore_errors=True)
        os.replace(out, folder)

    def join(*args):
        real(*args)
        runs.append(args)
        if len(runs) <= times:
            separate(300 + 300 * len(runs))

    tmp.mkdir()
    separate(300)
    monkeypatch.setattr(mix, "_join", join)
    files = [folder / name for name in names]
    if times == 1:
        assert pcm(mix.ensure(folder, *files, tmp))[::4] == pcm(files[0])[::2]
    else:
        with pytest.raises(RuntimeError):
            mix.ensure(folder, *files, tmp)
        assert not (folder / "mix.flac").exists()
    assert len(runs) == 2 and not list(tmp.iterdir())


def test_ready_mix_plays_without_free_space(client, audio, monkeypatch):
    from test_worker import P, wait
    client.post("/jobs/1_9", content=audio, params=P)
    wait(client, "1_9")
    assert client.get("/jobs/1_9/mix").status_code == 200
    monkeypatch.setattr(mix, "MIN_FREE", 1 << 62)
    assert client.get("/jobs/1_9/mix").status_code == 200 and client.get("/jobs/1_9/mix_level").status_code == 507


def test_endpoint(client, audio):
    from test_worker import P, wait
    assert client.get("/status").json()["mix"] is True
    assert client.get("/jobs/1_7/mix").status_code == 404
    client.post("/jobs/1_7", content=audio, params=P)
    wait(client, "1_7")
    full = client.get("/jobs/1_7/mix")
    assert full.status_code == 200 and full.headers["content-type"] == "audio/flac" and full.content[:4] == b"fLaC"
    part = client.get("/jobs/1_7/mix", headers={"Range": "bytes=10-19"})
    assert part.status_code == 206 and part.content == full.content[10:20]
    assert client.get("/jobs/abc/mix").status_code == 422
    folder = client.app.state.store.results / "1_7"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(folder / "vocals.flac"), "-af", "volume=0.5", "-ac", "2", str(folder / "instrumental_level.flac")], check=True)
    levelled = client.get("/jobs/1_7/mix_level")
    assert levelled.status_code == 200 and levelled.content != full.content and client.get("/jobs/1_7/mix").content == full.content
    (folder / "x.flac").write_bytes(levelled.content)
    x, half = pcm(folder / "x.flac"), pcm(folder / "instrumental_level.flac")
    assert max(abs(a - b) for a, b in zip(x[2::4], half[::2])) <= 1       # w torze podkładu jest wyrównany
    assert client.get("/jobs/1_7/vocals").status_code == 200           # dotychczasowa trasa bez zmian
    store = client.app.state.store
    assert list(store.tmp.iterdir()) == [] and set(client.get("/jobs/1_7").json()["files"]) == {"vocals", "instrumental", "instrumental_level"}
    client.put("/config", json={"level": False})
    client.post("/jobs/1_8", content=audio, params=P)
    wait(client, "1_8")
    assert client.get("/jobs/1_8/mix").status_code == 200 and client.get("/jobs/1_8/mix_level").status_code == 404
    client.delete("/cache")
    assert not list(store.results.iterdir()) and client.get("/jobs/1_7/mix").status_code == 404
