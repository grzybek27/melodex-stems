"""Testy usługi: kolejka, anulowanie, cache, konfiguracja. Model zastępuje atrapa (ffmpeg), więc trwają sekundy.
Rozpoznawanie tekstu ma testy w test_lyrics.py."""
from __future__ import annotations

import os
import subprocess
import time

from melodex_stems import jobs as jobs_mod
from melodex_stems import model

P = {"duration": 2}


def wait(c, key, status="ready", timeout=20):
    end = time.time() + timeout
    while time.time() < end:
        r = c.get(f"/jobs/{key}")
        if r.status_code == 200 and r.json()["status"] == status:
            return r.json()
        time.sleep(0.05)
    raise AssertionError(f"{key}: {r.status_code} {r.text}")


def test_full_cycle_and_range(client, audio):
    assert client.get("/jobs/1_100").status_code == 404
    r = client.post("/jobs/1_100", params={"title": "Życie", "artist": "Peja", "duration": 2}, content=audio)
    assert r.status_code == 202
    d = wait(client, "1_100")
    assert set(d["files"]) == {"vocals", "instrumental", "instrumental_level"}
    assert "podkład wyrównany".encode() in client.get("/jobs/1_100/instrumental_level").content
    full = client.get("/jobs/1_100/vocals")
    assert full.status_code == 200 and full.headers["content-type"] == "audio/flac"
    assert len(full.content) == d["files"]["vocals"]["size"]
    part = client.get("/jobs/1_100/vocals", headers={"Range": "bytes=10-19"})
    assert part.status_code == 206 and part.content == full.content[10:20]
    assert full.content[:4] == b"fLaC" and "Życie (wokal)".encode() in full.content
    assert client.post("/jobs/1_100", content=audio, params=P).status_code == 200  # z cache
    assert list(client.app.state.store.tmp.iterdir()) == []


def test_without_levelling_there_is_one_backing(client, audio):
    client.put("/config", json={"level": False})
    client.post("/jobs/1_5", params=P, content=audio)
    assert set(wait(client, "1_5")["files"]) == {"vocals", "instrumental"}
    assert client.get("/jobs/1_5/instrumental_level").status_code == 404


def test_validation(client, audio):
    assert client.post("/jobs/..%2Fx", content=audio, params=P).status_code in (404, 405, 422)
    assert client.post("/jobs/abc", content=audio, params=P).status_code == 422
    assert client.post("/jobs/1_1", content=b"", params=P).status_code == 422
    assert client.get("/jobs/1_1/drums").status_code == 404
    assert list(client.app.state.store.tmp.iterdir()) == []


def test_bad_file_reports_error_and_can_retry(client, audio):
    client.post("/jobs/2_1", content=b"BAD", params=P)
    assert wait(client, "2_1", "error")["error"]
    assert client.post("/jobs/2_1", content=audio, params=P).status_code == 202
    wait(client, "2_1")


def test_queue_limit_and_cancel(client, audio):
    client.app.state.delay["s"] = 30
    client.put("/config", json={"max_queue": 2})
    assert client.post("/jobs/1_1", content=audio, params=P).status_code == 202
    wait(client, "1_1", "processing")
    d = client.post("/jobs/2_2", content=audio, params=P).json()
    assert d["status"] == "queued" and d["queue_position"] == 1
    assert client.post("/jobs/3_3", content=audio, params=P).status_code == 429
    assert client.post("/jobs/1_1", content=audio, params=P).status_code == 202  # to samo zadanie nie zajmuje miejsca
    client.app.state.delay["s"] = 0
    assert client.delete("/jobs/1_1").status_code == 204               # przerwanie w trakcie
    wait(client, "2_2")
    assert client.get("/jobs/1_1").status_code == 404
    assert client.delete("/jobs/1_1").status_code == 404


def test_progress_is_parsed(client, audio):
    client.app.state.delay["s"] = 1.5
    client.post("/jobs/5_5", content=audio, params=P)
    seen = set()
    while (d := client.get("/jobs/5_5").json())["status"] != "ready":
        seen.add(d["progress"])
        time.sleep(0.05)
    assert 0.388 in seen


def test_jobs_may_use_every_cpu(client, audio, monkeypatch):
    seen, real = [], subprocess.Popen
    monkeypatch.setattr(jobs_mod.subprocess, "Popen", lambda cmd, **kw: seen.append((cmd, kw.get("env"))) or real(cmd, **kw))
    client.post("/jobs/6_6", content=audio, params=P)
    wait(client, "6_6")
    cmd, env = seen[0]
    cpus = sorted(os.sched_getaffinity(0))
    assert cmd[4:6] == ["-c", ",".join(map(str, cpus))] and env["OMP_NUM_THREADS"] == str(len(cpus))
    assert env["MKL_DYNAMIC"] == "FALSE"    # inaczej torch bierze tylko rdzenie fizyczne, czyli połowę procesora z HT


def test_config(client, app, tmp_path):
    ok = client.put("/config", json={"output": "mp3_320", "cache_mb": 1024})
    assert ok.status_code == 200 and ok.json()["output"] == "mp3_320"
    for bad in ({"output": "mp3_192"}, {"threads": -1}, {"threads": 9999}, {"cache_mb": 1}, {"nieznane": 1}, {"model": "x"},
                {"max_queue": 0}, {"threads": "abc"}):
        assert client.put("/config", json=bad).status_code == 422, bad
    from melodex_stems.config import Store
    assert Store(app.state.store.data_dir).config.output == "mp3_320"          # trwałe po restarcie


def test_mp3_output(client, audio):
    client.put("/config", json={"output": "mp3_320"})
    client.post("/jobs/7_7", content=audio, params=P)
    assert wait(client, "7_7")["files"]["vocals"]["ext"] == "mp3"
    assert client.get("/jobs/7_7/vocals").headers["content-type"] == "audio/mpeg"


def test_cache_trim_keeps_recent_and_clear(client, audio, app, monkeypatch):
    for k in ("1_1", "2_2", "3_3"):
        client.post(f"/jobs/{k}", content=audio, params=P)
        wait(client, k)
        time.sleep(0.05)
    client.get("/jobs/1_1/vocals")  # 1_1 najświeższy
    monkeypatch.setattr(app.state.jobs, "_size", lambda d: 300 * 1024 * 1024)
    client.put("/config", json={"cache_mb": 700})
    assert client.get("/jobs/2_2").status_code == 404
    assert client.get("/jobs/1_1").status_code == client.get("/jobs/3_3").status_code == 200
    assert client.delete("/cache").json() == {"removed": 2}


def test_status_shape(client):
    s = client.get("/status").json()
    assert set(s) == {"version", "config", "model", "models", "lyrics_model", "lyrics_models", "lyrics_words", "system", "jobs", "mix", "mix_level", "instruments", "update"}
    assert s["system"]["cpus"] >= 1 and s["system"]["disk"]["total"] > 0
    assert s["model"]["ready"] is True and s["model"]["license"] == "MIT"


def test_update_request(client, audio):
    flag = client.app.state.store.data_dir / "update-now"
    assert client.get("/status").json()["update"] | {"commit": None} == {"commit": None, "busy": False, "pending": False, "last": None}
    assert client.post("/update").status_code == 202 and flag.read_text() == "auto\n"
    client.post("/update?manual=true")
    assert flag.read_text() == "manual\n"
    client.post("/update")
    assert flag.read_text() == "manual\n"  # nocna prośba nie osłabia ręcznej
    client.app.state.delay["s"] = 30
    client.post("/jobs/1_1", content=audio, params=P)
    wait(client, "1_1", "processing")
    assert client.get("/status").json()["update"]["busy"] is True and '"busy":true' in client.get("/status").text  # tak szuka update.sh
    client.delete("/jobs/1_1")


def test_reorder_right_after_cancel(client, audio):
    client.app.state.delay["s"] = 30
    client.post("/jobs/1_1", content=audio, params=P)
    wait(client, "1_1", "processing")
    client.app.state.delay["s"] = 0
    assert client.delete("/jobs/1_1").status_code == 204
    assert client.post("/jobs/1_1", content=audio, params=P).status_code == 202
    wait(client, "1_1")


def test_low_space_evicts_then_refuses_without_leak(client, audio, app, monkeypatch):
    for k in ("1_1", "2_2"):
        client.post(f"/jobs/{k}", content=audio, params=P)
        wait(client, k)
        time.sleep(0.05)
    monkeypatch.setattr(app.state.jobs, "_low_space", lambda: True)
    assert client.post("/jobs/3_3", content=audio, params=P).status_code == 507
    assert client.get("/jobs/1_1").status_code == 404 and client.get("/jobs/2_2").status_code == 200
    # Miejsce kończy się dopiero w trakcie wysyłania pliku: plik wejściowy nie może zostać na dysku.
    calls = iter([False] * 2 + [True] * 9)
    monkeypatch.setattr(app.state.jobs, "_low_space", lambda: next(calls))
    monkeypatch.setattr(app.state.jobs, "trim_cache", lambda: None)
    codes = [client.post(f"/jobs/{k}", content=audio, params=P).status_code for k in ("4_4", "5_5")]
    assert codes[-1] == 507
    wait(client, "4_4")
    assert not [p for p in app.state.store.tmp.iterdir() if p.name.startswith("in-5_5")]


def test_missing_model_and_old_config(app, client, audio, tmp_path):
    (app.state.store.model_dir / f"{model.FILENAME}.ok").unlink()
    assert client.post("/jobs/1_1", content=audio, params=P).status_code == 503
    from melodex_stems.config import Store
    d = tmp_path / "stare"
    d.mkdir()
    (d / "config.json").write_text('{"model": "fast", "threads": 1, "max_queue": 7}')
    assert Store(d).config.max_queue == 7  # pole usunięte w nowej wersji nie kasuje pozostałych ustawień


def test_chunks_overlap_and_cover_the_song():
    class Engine:
        """Plan kawałków jak w audio-separator 0.49.2."""
        @staticmethod
        def _roformer_chunk_starts(length, chunk, step):
            starts = []
            for offset in range(0, length, step):
                if offset + chunk >= length:
                    tail = max(length - chunk, 0)
                    if not starts or starts[-1] != tail:
                        starts.append(tail)
                    break
                starts.append(offset)
            return starts

    engine, chunk = Engine(), 485100
    model.overlap_chunks(engine)
    for length in (chunk // 2, chunk, chunk + 1, 44100 * 200):
        starts = engine._roformer_chunk_starts(length, chunk, chunk)    # silnik podaje krok bez zakładki
        assert starts[0] == 0 and starts[-1] + chunk >= length
        assert all(b - a <= chunk * 3 // 4 for a, b in zip(starts, starts[1:]))
    assert len(starts) <= 1.4 * length / chunk + 1


def test_flac_stays_16_bit(client, audio, tmp_path):
    """Model liczy na wejściu zmiennoprzecinkowym; gotowy plik nie może przez to urosnąć do 24 bitów."""
    client.post("/jobs/7_7", content=audio, params=P)
    wait(client, "7_7")
    f = tmp_path / "v.flac"
    f.write_bytes(client.get("/jobs/7_7/vocals").content)
    out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=sample_fmt", "-of", "csv=p=0", str(f)], capture_output=True, text=True, check=True)
    assert out.stdout.strip() == "s16"


def test_levelling_can_be_switched_off(client, audio, monkeypatch):
    seen, real = [], jobs_mod.JobManager._run
    monkeypatch.setattr(jobs_mod.JobManager, "_run", lambda self, job, cmd, track_progress=False: seen.append(cmd) or real(self, job, cmd, track_progress))
    for key, on in (("1_1", True), ("2_2", False)):
        assert client.put("/config", json={"level": on}).json()["level"] is on
        client.post(f"/jobs/{key}", content=audio, params=P)
        wait(client, key)
        assert ("level" in next(c for c in reversed(seen) if "melodex_stems.separate" in c)) is on
