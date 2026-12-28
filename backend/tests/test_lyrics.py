"""Rozpoznawanie tekstu: podział na fragmenty i linijki, kolejka, pierwszeństwo zadań ręcznych. Bez prawdziwego modelu."""
from __future__ import annotations

import time

import numpy as np
import pytest

from melodex_stems import downloads, lyrics_model
from melodex_stems.recognize import PIECE, RATE, SECOND_PIECE, guess_language, merge, pieces, reliable, to_lines, without_credits

P = {"duration": 2}


def wait(c, key, status="ready", timeout=20):
    end = time.time() + timeout
    while time.time() < end:
        r = c.get(f"/lyrics/{key}")
        if r.status_code == 200 and r.json()["status"] == status:
            return r.json()
        time.sleep(0.03)
    raise AssertionError(f"{key}: {r.status_code} {r.text}")


def test_pieces_cover_audio_and_cut_in_silence():
    pcm = np.ones(80 * RATE, np.float32)
    pcm[32 * RATE:32 * RATE + RATE // 5] = 0
    got = pieces(pcm)
    assert got[0][0] == 0 and got[-1][1] == len(pcm)
    assert all(a[1] == b[0] for a, b in zip(got, got[1:])) and all(b - a <= PIECE for a, b in got)
    assert 32 * RATE <= got[0][1] <= 32 * RATE + RATE // 5
    assert all(b - a <= SECOND_PIECE for a, b in pieces(pcm, SECOND_PIECE))
    assert pieces(np.zeros(0, np.float32)) == []


def test_lines_split_on_pauses_and_keep_repeats():
    chorus = [(0.0, 0.4, "Hej", False), (0.5, 0.9, "sokoły", True)]
    words = [(a + t, b + t, w, p) for t in (0, 2, 4) for a, b, w, p in chorus]
    lines = to_lines(words)
    assert [x["text"] for x in lines] == ["Hej sokoły"] * 3          # powtórzenia zostają
    assert lines[1] == {"start": 2.0, "end": 2.9, "text": "Hej sokoły", "unsure": [1], "words": [[2.0, 2.4, "Hej"], [2.5, 2.9, "sokoły"]]}
    sentence = to_lines([(0, 0.4, "Tak.", False), (0.45, 0.8, "Nie", False), (0.85, 1.1, "wiem", False)])
    assert [x["text"] for x in sentence] == ["Tak.", "Nie wiem"]


def test_long_line_is_split_at_biggest_gap_without_losing_words():
    words = [(i * 0.5 + (0.3 if i >= 9 else 0), i * 0.5 + 0.35 + (0.3 if i >= 9 else 0), f"s{i}", False) for i in range(18)]
    lines = to_lines(words)
    assert " ".join(x["text"] for x in lines) == " ".join(w[2] for w in words)
    assert len(lines) == 2 and lines[1]["text"].startswith("s9 ")
    assert all(" ".join(w[2] for w in x["words"]) == x["text"] and (x["words"][0][0], x["words"][-1][1]) == (x["start"], x["end"]) for x in lines)


def test_result_saved_before_word_times_still_works(client, app):
    assert client.get("/status").json()["lyrics_words"] is True
    old = '{"text": "la la", "lines": [{"start": 0.5, "end": 1.0, "text": "la la"}], "language": null, "model": "dawny"}'
    (app.state.store.lyrics / "1_1.json").write_text(old, "utf-8")
    assert "words" not in client.get("/lyrics/1_1").json()["result"]["lines"][0]


def test_cycle_cache_and_delete(client, audio, app):
    assert client.get("/lyrics/1_1").status_code == 404
    assert client.post("/lyrics/1_1", params={**P, "language": "pl"}, content=audio).status_code == 202
    d = wait(client, "1_1")
    assert d["result"]["lines"][0]["start"] == 0.5 and d["result"]["language"] == "pl"
    assert client.post("/lyrics/1_1", params=P, content=audio).status_code == 200
    assert client.get("/jobs/1_1").status_code == 404                 # nie miesza się z separacją
    assert client.delete("/cache").json() == {"removed": 0}           # czyszczenie ścieżek nie usuwa tekstów
    assert client.delete("/lyrics/1_1").status_code == 204
    assert client.delete("/lyrics/1_1").status_code == 404
    assert list(app.state.store.tmp.iterdir()) == []


def test_validation_and_missing_model(client, audio, app):
    assert client.post("/lyrics/1_1", params={**P, "language": "xx"}, content=audio).status_code == 422
    assert client.post("/lyrics/abc", params=P, content=audio).status_code == 422
    assert client.post("/lyrics/1_1", params=P, content=b"BAD").status_code == 202
    assert wait(client, "1_1", "error")["error"] == "Nie udało się rozpoznać tekstu"
    (app.state.store.model_dir / "cohere.bin").unlink()
    assert client.post("/lyrics/1_1", params=P, content=audio).status_code == 503
    assert client.post("/lyrics/1_1", params={**P, "model": "whisper"}, content=audio).status_code == 202   # drugi model działa dalej


def test_manual_job_preempts_background_which_then_finishes(client, audio, app):
    app.state.delay["s"] = 1.5
    B = {**P, "background": True}
    assert client.post("/lyrics/1_1", params=B, content=audio).status_code == 202
    wait(client, "1_1", "processing")
    assert client.post("/lyrics/2_2", params=B, content=audio).status_code == 202
    assert client.post("/lyrics/3_3", params=B, content=audio).status_code == 429   # limit zadań w tle
    client.app.state.delay["s"] = 0.3
    assert client.post("/jobs/9_9", params=P, content=audio).status_code == 202     # separacja ręczna
    end = time.time() + 20
    while client.get("/jobs/9_9").json()["status"] != "ready":
        assert client.get("/lyrics/1_1").json()["status"] != "ready", "tło skończyło przed zadaniem ręcznym"
        assert time.time() < end
        time.sleep(0.03)
    wait(client, "1_1")
    wait(client, "2_2")


def test_manual_order_promotes_background_job(client, audio, app):
    app.state.delay["s"] = 1.0
    B = {**P, "background": True}
    client.post("/lyrics/1_1", params=B, content=audio)
    wait(client, "1_1", "processing")
    client.post("/lyrics/2_2", params=B, content=audio)
    assert client.post("/lyrics/2_2", params=P, content=audio).status_code == 202
    wait(client, "2_2")
    assert client.get("/lyrics/1_1").json()["status"] != "ready"
    wait(client, "1_1")


def test_cancel_running_background(client, audio, app):
    app.state.delay["s"] = 30
    client.post("/lyrics/1_1", params={**P, "background": True}, content=audio)
    wait(client, "1_1", "processing")
    assert client.delete("/lyrics/1_1").status_code == 204
    app.state.delay["s"] = 0
    client.post("/lyrics/1_1", params=P, content=audio)
    wait(client, "1_1")


def test_model_checksum_is_enforced(tmp_path, monkeypatch):
    src = tmp_path / "zdalny"
    src.write_bytes(b"podmieniony plik")
    monkeypatch.setattr(downloads.urllib.request, "urlopen", lambda url, timeout: src.open("rb"))
    with pytest.raises(downloads.BadChecksum):
        lyrics_model.fetch(tmp_path)
    assert not lyrics_model.MODELS["cohere"].is_ready(tmp_path) and not list(tmp_path.glob("*.partial"))


def test_second_pass_marks_differences_and_fills_gaps():
    same = [(20.0 + i, 20.4 + i, f"s{i}", False) for i in range(6)]
    first = [(1.0, 1.4, "Hej,", False), (1.5, 1.9, "sokoły", False), (10.0, 10.4, "tam", False), *same]
    second = [(1.2, 1.5, "hej", False), (1.5, 1.9, "sokole", False), (5.0, 5.4, "omijajcie", False),
              (10.1, 10.5, "Tam.", False), (10.5, 10.9, "góry", False), (14.0, 14.5, "lasy", False), *same]
    got = merge(first, second)
    assert [(w[2], w[3]) for w in got[:6]] == [("Hej,", False), ("sokoły", True), ("omijajcie", True), ("tam", False),
                                               ("góry", True), ("lasy", True)]
    assert got[6:] == same and merge([], []) == []


def test_text_is_dropped_when_most_words_are_unsure():
    first = [(float(i), i + 0.4, w, False) for i, w in enumerate("raz dwa trzy cztery".split())]
    half = merge(first, [*first[:2], (2.0, 2.4, "inne", False), (3.0, 3.4, "słowo", False)])
    assert [w[3] for w in half] == [False, False, True, True] and reliable(half) == half
    assert reliable(merge(first, first[:1])) == [] and reliable([]) == []
    assert all(w[3] for w in merge(first, [(a + 1.5, b + 1.5, w, False) for a, b, w, _ in first]))   # to samo słowo dalej to inne miejsce


def test_whisper_phrases_and_credits():
    words = [(0.0, 0.4, "Znajdę", False), (0.4, 0.8, "dom", False), (0.8, 1.2, "Zaczniesz", False), (1.2, 1.5, "ufać", False)]
    assert [x["text"] for x in to_lines(words)] == ["Znajdę dom Zaczniesz ufać"]
    assert [x["text"] for x in to_lines(words, frozenset([0.0, 0.8]))] == ["Znajdę dom", "Zaczniesz ufać"]
    def phrases(*texts):
        return [[(0.0, 0.1, w, 1.0) for w in t.split()] for t in texts]
    song = phrases("Thank you.", "teraz śpij")
    assert without_credits(song + phrases("Dziękuje za uwagę.", "KONIEC")) == song      # w środku piosenki zostaje
    assert without_credits(phrases("Napisy stworzone przez społeczność Amara.org")) == []


def test_model_can_be_chosen_per_song(client, audio):
    models = client.get("/status").json()["lyrics_models"]
    assert [(m["id"], m["ready"]) for m in models] == [("cohere", True), ("whisper", True)]
    client.post("/lyrics/1_1", params=P, content=audio)
    client.post("/lyrics/2_2", params={**P, "model": "whisper", "language": "sv"}, content=audio)
    assert wait(client, "1_1")["result"]["model_id"] == "cohere"
    assert wait(client, "2_2")["result"]["model_id"] == "whisper"
    assert client.post("/lyrics/3_3", params={**P, "model": "inny"}, content=audio).status_code == 422
    assert client.post("/lyrics/3_3", params={**P, "language": "sv"}, content=audio).status_code == 422   # tego języka Cohere nie zna


def test_language_guess():
    def words(text):
        return [(0.0, 0.1, w, False) for w in text.split()]
    assert guess_language(words("Nie mów mi, że już nie ma nas, bo ja się nie boję i tylko ty")) == "pl"
    assert guess_language(words("You and me, that is all I know, don't you leave the light on for me")) == "en"
    assert guess_language(words("la la la")) is None
