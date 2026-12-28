"""Podgląd i obsługa kolejki z panelu: kolejność, pierwszeństwo, usuwanie, wstrzymanie."""
from __future__ import annotations

import json
import time

import pytest

from melodex_stems import history, jobs
from melodex_stems.config import Store

P = {"duration": 2}
B = {**P, "background": True}


def until(check, timeout=20):
    end = time.time() + timeout
    while not check():
        assert time.time() < end, "przekroczony czas"
        time.sleep(0.03)


def queue(c):
    return [(j["kind"], j["key"], j["status"]) for j in c.get("/queue").json()["jobs"]]


def test_order_first_and_remove(client, audio, app):
    assert client.get("/queue").json() == {"paused": False, "history": [], "jobs": []}
    app.state.delay["s"] = 30
    client.post("/jobs/1_1", params={**P, "title": "Pierwszy", "artist": "Ktoś"}, content=audio)
    until(lambda: queue(client) == [("stems", "1_1", "processing")])
    client.post("/lyrics/5_5", params=B, content=audio)
    client.post("/jobs/2_2", params=P, content=audio)
    client.post("/lyrics/2_2", params=P, content=audio)
    # Ręczne przed tłem, mimo że tło przyszło wcześniej.
    assert queue(client)[1:] == [("stems", "2_2", "queued"), ("lyrics", "2_2", "queued"), ("lyrics", "5_5", "queued")]
    job = client.get("/queue").json()["jobs"][0]
    assert (job["title"], job["artist"], job["model"], job["background"]) == ("Pierwszy", "Ktoś", "kim", False)

    assert client.post("/queue/lyrics/5_5/first").status_code == 204
    assert queue(client) == [("stems", "1_1", "processing"), ("lyrics", "5_5", "queued"), ("stems", "2_2", "queued"), ("lyrics", "2_2", "queued")]
    assert client.get("/lyrics/5_5").json()["queue_position"] == 1
    assert client.post("/queue/stems/1_1/first").status_code == 404      # już trwa
    assert client.post("/queue/inne/1_1/first").status_code == 422
    assert client.delete("/queue/stems/2_2").status_code == 204          # tekst tego samego utworu zostaje
    assert queue(client)[1:] == [("lyrics", "5_5", "queued"), ("lyrics", "2_2", "queued")]
    app.state.delay["s"] = 0
    assert client.delete("/queue/stems/1_1").status_code == 204          # przerwanie trwającego
    until(lambda: queue(client) == [])
    assert client.get("/jobs/1_1").status_code == 404
    assert client.get("/lyrics/5_5").json()["status"] == "ready"
    assert client.delete("/queue/lyrics/5_5").status_code == 404         # gotowego wyniku kolejka nie usuwa
    assert client.get("/lyrics/5_5").json()["status"] == "ready"
    assert list(app.state.store.tmp.iterdir()) == []


def test_failed_job_is_listed_and_can_be_dismissed(client, audio):
    client.post("/jobs/3_3", params=P, content=b"BAD")
    until(lambda: queue(client) == [("stems", "3_3", "error")])
    assert client.get("/queue").json()["jobs"][0]["error"]
    assert client.delete("/queue/stems/3_3").status_code == 204
    assert queue(client) == []


def test_pause_finishes_current_and_holds_the_rest(client, audio, app):
    app.state.delay["s"] = 1.0
    client.post("/lyrics/1_1", params=B, content=audio)
    until(lambda: queue(client) == [("lyrics", "1_1", "processing")])
    assert client.put("/config", json={"paused": True}).json()["paused"] is True
    client.post("/jobs/2_2", params=P, content=audio)                    # wstrzymana kolejka nie przerywa trwającego
    until(lambda: queue(client) == [("stems", "2_2", "queued")])
    assert client.get("/lyrics/1_1").json()["status"] == "ready"
    time.sleep(0.3)
    assert client.get("/queue").json()["paused"] and queue(client) == [("stems", "2_2", "queued")]
    app.state.delay["s"] = 0
    client.put("/config", json={"paused": False})
    until(lambda: queue(client) == [])
    assert client.get("/jobs/2_2").json()["status"] == "ready"


def test_running_job_has_start_and_finished_ones_are_measured(client, audio, app):
    app.state.delay["s"] = 1.0
    client.post("/jobs/1_1", params={**P, "title": "Życie", "artist": "Ktoś"}, content=audio)
    client.post("/lyrics/1_1", params=P, content=audio)
    until(lambda: queue(client)[:1] == [("stems", "1_1", "processing")])
    first, second = client.get("/queue").json()["jobs"]
    assert abs(first["started"] - time.time()) < 5 and 0 <= first["elapsed"] < 5
    assert second["started"] is None and second["elapsed"] is None
    until(lambda: queue(client) == [])
    h = client.get("/queue").json()["history"]
    assert [(e["kind"], e["model"]) for e in h] == [("lyrics", "cohere"), ("stems", "kim")]        # najnowsze pierwsze
    assert h[1]["title"] == "Życie" and h[1]["duration"] == 2 and 1.0 <= h[1]["seconds"] < 15
    assert set(h[1]) == {"key", "kind", "model", "title", "artist", "duration", "seconds", "finished"}


def test_history_and_failures_survive_restart(client, audio, app):
    client.post("/jobs/1_1", params=P, content=audio)
    client.post("/jobs/3_3", params={**P, "title": "Zepsuty"}, content=b"BAD")
    client.post("/jobs/4_4", params=P, content=b"BAD")
    until(lambda: [x[2] for x in queue(client)] == ["error", "error"])
    client.post("/jobs/4_4", params=P, content=audio)                    # ponowienie się udało: błąd nie wraca
    until(lambda: queue(client) == [("stems", "3_3", "error")])
    again = jobs.JobManager(Store(app.state.store.data_dir))
    try:
        q = again.queue()
        assert [(j["key"], j["title"], j["status"]) for j in q["jobs"]] == [("3_3", "Zepsuty", "error")] and q["jobs"][0]["error"]
        assert [e["key"] for e in q["history"]] == ["4_4", "1_1"]
        assert again.describe("4_4")["status"] == "ready"
        assert again.remove("stems", "3_3") and history.History(app.state.store.data_dir / "history.json").failed == []
    finally:
        again.stop()


def test_history_file_stays_small_and_damaged_one_is_ignored(tmp_path):
    path = tmp_path / "history.json"
    h = history.History(path)
    entry = {"key": "1_1", "kind": "stems", "model": None, "title": "t", "artist": "a", "seconds": 9.0}
    for i in range(30):
        h.add({**entry, "duration": 200, "finished": float(i)})
    for i in range(500):
        h.add({**entry, "duration": 30, "finished": 100.0 + i})
    again = history.History(path)
    assert sum(e["duration"] == 200 for e in again.done) == 20 and len(again.done) == 40      # krótkie nie wypierają całych utworów
    for bad in ("{", "[]", '{"done": 5, "failed": [1, {"key": 2}]}', json.dumps({"done": [{**entry, "seconds": "x"}]})):
        path.write_text(bad, "utf-8")
        assert history.History(path).done == [] and history.History(path).failed == []


@pytest.mark.parametrize("exc, timed_out, reason", [
    (RuntimeError("kod -9: "), False, "memory"), (RuntimeError("kod -9: "), True, "timeout"), (OSError(28, "No space left on device"), False, "space"),
    (RuntimeError("kod 1: subprocess.CalledProcessError: Command '['ffmpeg', '-i', 'x']' returned non-zero exit status 183."), False, "file"),
    (RuntimeError("kod 1: zepsuty plik"), False, None)])
def test_failure_reason(app, tmp_path, exc, timed_out, reason):
    job = jobs.Job("1_1", app.state.store.config, tmp_path / "x", timed_out=timed_out)
    assert jobs._why(job, exc) == reason
