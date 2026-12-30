"""Bez perkusji i bez basu: osobne zadanie, które nie rusza rozdzielonego wokalu, oraz składanie kawałków."""
from __future__ import annotations

import numpy as np
import pytest
import soundfile as sf

from melodex_stems import instruments
from test_queue import P, queue, until
from test_worker import wait


def ready(c, key="1_1"):
    until(lambda: c.get(f"/instruments/{key}").json().get("status") == "ready")
    return c.get(f"/instruments/{key}").json()


def test_separate_job_leaves_vocals_alone(client, audio):
    assert client.get("/status").json()["instruments"] is True and client.get("/instruments/1_1").status_code == 404
    client.post("/jobs/1_1", params=P, content=audio)
    before = wait(client, "1_1")
    r = client.post("/instruments/1_1", params={**P, "title": "Życie", "artist": "Peja"}, content=audio)
    assert r.status_code == 202 and r.json()["files"] is None
    d = ready(client)
    assert set(d["files"]) == {"no_drums", "no_bass"} and d["model_id"] == "scformer"
    f = client.get("/instruments/1_1/no_bass")
    assert f.status_code == 200 and "Życie (bez basu)".encode() in f.content and len(f.content) == d["files"]["no_bass"]["size"]
    assert client.get("/instruments/1_1/no_bass", headers={"Range": "bytes=0-3"}).content == b"fLaC"
    assert client.get("/instruments/1_1/vocals").status_code == client.get("/jobs/1_1/no_bass").status_code == 404
    assert client.get("/jobs/1_1").json() == before
    assert client.post("/instruments/1_1", params=P, content=audio).status_code == 200     # gotowe, bez liczenia od nowa

    items = client.get("/results").json()["items"]
    assert len(items) == 1 and items[0]["instruments"] is True and items[0]["model_id"] == "kim"
    assert client.delete("/instruments/1_1").status_code == 204
    assert client.get("/jobs/1_1").json() == before and client.get("/results").json()["items"][0]["instruments"] is False
    client.post("/instruments/1_1", params=P, content=audio)
    ready(client)
    assert client.delete("/jobs/1_1").status_code == 204        # usunięcie utworu z listy gotowych zabiera wszystko
    assert client.get("/instruments/1_1").status_code == 404 and client.get("/results").json()["items"] == []


def test_queue_error_and_missing_model(client, audio, app):
    client.post("/instruments/1_1", params=P, content=b"BAD")
    until(lambda: client.get("/instruments/1_1").json()["status"] == "error")
    assert "instrument" in client.get("/instruments/1_1").json()["error"] and client.get("/jobs/1_1").status_code == 404
    app.state.delay["s"] = 30
    client.post("/jobs/2_2", params=P, content=audio)
    until(lambda: ("stems", "2_2", "processing") in queue(client))
    client.post("/instruments/2_2", params=P, content=audio)
    assert ("instruments", "2_2", "queued") in queue(client)
    assert "kolejce" in client.delete("/models/scformer").json()["detail"]
    assert client.post("/queue/instruments/2_2/first").status_code == client.delete("/queue/instruments/2_2").status_code == 204
    assert ("stems", "2_2", "processing") in queue(client)
    assert client.delete("/models/scformer").status_code == 200
    assert client.get("/status").json()["instruments"] is False
    assert client.post("/instruments/3_3", params=P, content=audio).status_code == 503


@pytest.mark.parametrize("length", [1, 999, 1000, 1001, 7345])
def test_chunks_add_up(tmp_path, length):
    """Sieć zastępuje połowa sygnału: po złożeniu kawałków z oryginału ma zostać dokładnie druga połowa."""
    x = np.random.default_rng(1).uniform(-0.9, 0.9, (length, 2)).astype(np.float32)
    sf.write(tmp_path / "x.wav", x, 44100, subtype="FLOAT")
    done = []
    instruments.remove(tmp_path / "x.wav", tmp_path, lambda w: np.stack([w * 0.5, w * 0.25]), 2000, done.append)
    for name, left in (("no_drums", 0.5), ("no_bass", 0.75)):
        y, _ = sf.read(tmp_path / f"{name}.wav", dtype="float32", always_2d=True)
        assert y.shape == x.shape and np.abs(y - left * x).max() < 1e-5
    assert done[-1] == 1


def test_too_loud_result_is_quieter_not_clipped(tmp_path):
    x = np.full((5000, 2), 0.8, np.float32)
    sf.write(tmp_path / "x.wav", x, 44100, subtype="FLOAT")
    instruments.remove(tmp_path / "x.wav", tmp_path, lambda w: np.stack([-w, w]), 2000)
    loud, quiet = (sf.read(tmp_path / f"{n}.wav")[0] for n in instruments.NAMES)
    assert np.allclose(loud, 1, atol=1e-4) and np.abs(quiet).max() < 1e-4 and not list(tmp_path.glob("*.part.wav"))
