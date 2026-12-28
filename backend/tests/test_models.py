"""Wybór modelu separacji, pobieranie i usuwanie modeli, gotowe ścieżki, dziennik i restart usługi."""
from __future__ import annotations

import hashlib
import json
import time
from dataclasses import replace
from pathlib import Path

import pytest

from melodex_stems import downloads, jobs as jobs_mod, lyrics_model, model, service
from test_queue import P, queue, until
from test_worker import wait

DATA = b"model" * 1000


@pytest.fixture()
def extra(tmp_path, monkeypatch):
    """Drugi model do pobrania z pliku zamiast z sieci."""
    src = tmp_path / "zdalny.ckpt"
    src.write_bytes(DATA)
    f = downloads.File("drugi.ckpt", len(DATA), hashlib.sha256(DATA).hexdigest(), src.as_uri())
    monkeypatch.setitem(model.MODELS, "duality", replace(model.MODELS["duality"], files=(f,)))
    monkeypatch.setattr(downloads, "SPARE", 0)
    return src


def info(c, model_id="duality"):
    return next(m for m in c.get("/status").json()["models"] if m["id"] == model_id)


def test_download_choose_and_remove(client, audio, extra):
    assert info(client) | {"size": 0} == {**model.MODELS["duality"].info(), "size": 0, "kind": "stems", "ready": False, "required": False, "download": None}
    assert client.put("/config", json={"separation_model": "duality"}).status_code == 409          # jeszcze niepobrany
    assert client.post("/jobs/1_1", params={**P, "model": "duality"}, content=audio).status_code == 503
    assert client.post("/models/duality").status_code == 202
    until(lambda: info(client)["ready"])
    assert info(client)["download"] is None and client.post("/models/duality").status_code == 202    # już jest: nic do roboty

    assert client.put("/config", json={"separation_model": "duality"}).json()["separation_model"] == "duality"
    r = client.delete("/models/duality")
    assert r.status_code == 409 and "wybrany" in r.json()["detail"]
    client.post("/jobs/1_1", params=P, content=audio)
    d = wait(client, "1_1")
    assert (d["model_id"], d["model"]) == ("duality", "Mel-Band RoFormer Duality")
    client.put("/config", json={"separation_model": "kim"})
    assert not client.delete("/models/duality").is_error and not info(client)["ready"]
    assert client.delete("/models/kim").status_code == client.post("/models/cohere").status_code == 409
    assert client.post("/models/inny").status_code == 404
    assert client.put("/config", json={"separation_model": "inny"}).status_code == 422


def test_model_in_use_stays(client, audio, extra, app):
    client.post("/models/duality")
    until(lambda: info(client)["ready"])
    app.state.delay["s"] = 30
    client.post("/jobs/1_1", params={**P, "model": "duality"}, content=audio)
    assert "kolejce" in client.delete("/models/duality").json()["detail"]
    app.state.delay["s"] = 0
    client.delete("/jobs/1_1")
    assert client.delete("/models/duality").status_code == 200


def test_damaged_missing_and_cancelled_downloads(client, extra, app, monkeypatch):
    extra.write_bytes(DATA[::-1])
    client.post("/models/duality")
    until(lambda: (info(client)["download"] or {}).get("error"))
    assert "uszkodzony" in info(client)["download"]["error"] and not info(client)["ready"]
    extra.unlink()
    client.post("/models/duality")
    until(lambda: "połączenie" in ((info(client)["download"] or {}).get("error") or ""))
    extra.write_bytes(DATA)
    monkeypatch.setattr(downloads, "CHUNK", 50)
    real = downloads.hashlib.sha256

    class Slow:
        def __init__(self): self.h = real()
        def update(self, x): time.sleep(0.02); self.h.update(x)
        def hexdigest(self): return self.h.hexdigest()
    monkeypatch.setattr(downloads.hashlib, "sha256", Slow)
    client.post("/models/duality")
    until(lambda: 0 < info(client)["download"]["progress"] < 1)
    assert client.delete("/models/duality").status_code == 200
    time.sleep(0.3)
    assert info(client)["download"] is None and not info(client)["ready"]
    assert not list(app.state.store.model_dir.glob("*.partial"))
    monkeypatch.setattr(downloads, "SPARE", 2 ** 60)
    assert client.post("/models/duality").status_code == 507


def test_removed_lyrics_model_is_not_fetched_by_update(client, app, tmp_path, monkeypatch):
    src = tmp_path / "w"
    src.write_bytes(DATA)
    asked = []
    monkeypatch.setattr(lyrics_model, "fetch_files", lambda folder, files: asked.append(files[0].name))
    assert client.delete("/models/whisper").status_code == 200
    folder = app.state.store.model_dir
    assert not (folder / "whisper.bin").exists()
    lyrics_model.fetch(folder)
    assert asked == ["cohere.bin"]
    client.post("/models/whisper")      # chce go z powrotem
    lyrics_model.fetch(folder)
    assert asked[1:] == ["cohere.bin", "whisper.bin"]


def test_installer_fetches_what_settings_need(app, extra):
    folder = app.state.store.model_dir
    model.fetch(folder)
    assert not (folder / "drugi.ckpt").exists()
    app.state.store.update({"separation_model": "duality"})
    model.fetch(folder)
    assert (folder / "drugi.ckpt").read_bytes() == DATA


def test_again_keeps_old_result_until_the_new_one_is_ready(client, audio, extra, app):
    client.post("/jobs/1_1", params={**P, "title": "Życie", "artist": "Peja"}, content=audio)
    wait(client, "1_1")
    made = client.get("/jobs/1_1").json()["created"]
    assert made == client.get("/results").json()["items"][0]["created"]
    assert client.post("/jobs/1_1", params=P, content=audio).status_code == 200
    app.state.delay["s"] = 1.0
    assert client.post("/jobs/1_1", params={**P, "again": True}, content=audio).status_code == 202
    busy = client.get("/jobs/1_1").json()
    assert busy["status"] in ("queued", "processing") and set(busy["files"]) >= {"vocals", "instrumental"} and busy["model_id"] == "kim" and busy["created"] == made
    assert client.get("/jobs/1_1/vocals").status_code == 200            # dotychczasowy wynik dalej gra
    assert client.delete("/queue/stems/1_1").status_code == 204         # rezygnacja: wraca poprzedni
    assert client.get("/jobs/1_1").json()["status"] == "ready"
    app.state.delay["s"] = 0
    client.post("/jobs/1_1", params={**P, "again": True}, content=b"BAD")
    until(lambda: queue(client) == [("stems", "1_1", "error")])
    assert client.get("/jobs/1_1").json()["status"] == "ready"          # nieudana próba nie zabiera ścieżek
    client.post("/jobs/1_1", params={**P, "again": True, "title": "Nowy"}, content=audio)
    until(lambda: queue(client) == [])
    assert client.get("/results").json()["items"][0]["title"] == "Nowy"
    assert client.get("/jobs/1_1").json()["created"] > made


def test_results_list(client, audio, app):
    for key, level in (("1_1", True), ("2_2", False)):
        client.put("/config", json={"level": level})
        client.post(f"/jobs/{key}", params={**P, "title": f"T{key}", "artist": "A"}, content=audio)
        wait(client, key)
    old = app.state.jobs.result_dir("2_2") / "meta.json"                # wynik sprzed tej wersji
    old.write_text(json.dumps({"model": "Mel-Band RoFormer", "files": json.loads(old.read_text())["files"], "seconds": 1}))
    items = {x["key"]: x for x in client.get("/results").json()["items"]}
    assert (items["1_1"]["title"], items["1_1"]["level"], items["1_1"]["model_id"], items["1_1"]["duration"]) == ("T1_1", True, "kim", 2)
    assert (items["2_2"]["title"], items["2_2"]["level"], items["2_2"]["model_id"]) == ("", False, "kim")
    assert items["1_1"]["size"] > 0 and abs(items["2_2"]["created"] - time.time()) < 60


def test_configs_are_shipped():
    for m in model.MODELS.values():
        assert not m.config or (Path(model.__file__).parent / "configs" / m.config).is_file()
        assert m.license in ("MIT", "Apache-2.0")
    assert set(model.MODELS) == set(jobs_mod.WorkerConfig.model_fields["separation_model"].annotation.__args__)


def test_log_and_restart(client, audio, app):
    client.post("/jobs/1_1", params=P, content=audio)
    wait(client, "1_1")
    until(lambda: "Separacja 1_1" in client.get("/service/log").json()["text"])
    codes = []
    app.state.exit = codes.append
    assert client.post("/service/restart").status_code == 202
    until(lambda: codes == [1])         # niezerowy kod: systemd uruchamia usługę ponownie


def test_cpu_meter(tmp_path, monkeypatch):
    stat = tmp_path / "cpu.stat"
    monkeypatch.setattr(service, "CPU_STAT", stat)
    assert service.CpuMeter(4).read() is None
    stat.write_text("usage_usec 1000000\nuser_usec 1\n")
    m = service.CpuMeter(4)
    m._last = (time.monotonic() - 10, 1.0)
    stat.write_text("usage_usec 21000000\nuser_usec 1\n")
    assert m.read() == pytest.approx(0.5, abs=0.02) and m.read() == pytest.approx(0.5, abs=0.02)   # drugi odczyt: ta sama wartość
