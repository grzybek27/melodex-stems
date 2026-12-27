"""Podgląd i obsługa kolejki z panelu: kolejność, pierwszeństwo, usuwanie, wstrzymanie."""
from __future__ import annotations

import time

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
    assert client.get("/queue").json() == {"paused": False, "jobs": []}
    app.state.delay["s"] = 30
    client.post("/jobs/1_1", params={**P, "title": "Pierwszy", "artist": "Ktoś"}, content=audio)
    until(lambda: queue(client) == [("stems", "1_1", "processing")])
    client.post("/lyrics/5_5", params=B, content=audio)
    client.post("/jobs/2_2", params=P, content=audio)
    client.post("/lyrics/2_2", params=P, content=audio)
    # Ręczne przed tłem, mimo że tło przyszło wcześniej.
    assert queue(client)[1:] == [("stems", "2_2", "queued"), ("lyrics", "2_2", "queued"), ("lyrics", "5_5", "queued")]
    job = client.get("/queue").json()["jobs"][0]
    assert (job["title"], job["artist"], job["model"], job["background"]) == ("Pierwszy", "Ktoś", None, False)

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
