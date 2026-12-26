"""Przebieg aktualizacji: zapis w skrypcie `update` i odczyt przez usługę."""
from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest

from melodex_stems import main

SCRIPT = Path(__file__).resolve().parents[2] / "install" / "update.sh"


def test_log(client, tmp_path, monkeypatch):
    monkeypatch.setattr(main, "APP", tmp_path)
    get = lambda: client.get("/update/log").json()["text"]  # noqa: E731
    assert get() == ""
    log = tmp_path / "update.log"
    log.write_bytes("=== 2026-12-27 04:03:00 ===\n \x1b[33m⏳\x1b[m Pobieranie\r\n\x00\tŻółw\n".encode() + b"\xff\n")
    assert get() == "=== 2026-12-27 04:03:00 ===\n ⏳ Pobieranie\n\tŻółw\n\ufffd\n"
    log.write_text("".join(f"ż linia {i}\n" for i in range(9000)), "utf-8")
    text = get()
    assert text.endswith("ż linia 8999\n") and text.startswith("ż linia ") and len(text.encode()) <= main.LOG_BYTES


@pytest.mark.parametrize("rc", [0, 3])
def test_script_log(tmp_path, rc):
    """Ekran i plik dostają to samo, a kod wyjścia zostaje. Poprzednie przebiegi też."""
    code = f"""
. {SCRIPT}
APP={tmp_path}
job() {{ printf 'jeden\\n'; printf 'błąd\\n' >&2; return {rc}; }}
logged job
"""
    for n in (1, 2):
        r = subprocess.run(["bash", "-c", code], capture_output=True, text=True, env={"PATH": "/usr/bin:/bin"})
        assert r.returncode == rc and r.stdout == "jeden\nbłąd\n" and r.stderr == ""
        text = (tmp_path / "update.log").read_text("utf-8")
        assert len(re.findall(r"^=== \d{4}-\d\d-\d\d \d\d:\d\d:\d\d ===\njeden\nbłąd$", text, re.M)) == n
    assert (tmp_path / "update.log").stat().st_mode & 0o777 == 0o640
    (tmp_path / "update.log").unlink()
    (tmp_path / "update.log").mkdir()  # zapis niemożliwy: aktualizacja i tak działa
    r = subprocess.run(["bash", "-c", code], capture_output=True, text=True, env={"PATH": "/usr/bin:/bin"})
    assert r.returncode == rc and r.stdout == "jeden\nbłąd\n"


def test_script_log_survives_interrupt(tmp_path):
    code = f"""
. {SCRIPT}
APP={tmp_path}
job() {{ trap '' INT; sleep 0.3; kill -INT 0; sleep 0.3; echo cofanie; }}  # najpierw chwila na start zapisu
logged job
"""
    subprocess.run(["bash", "-c", code], capture_output=True, text=True, start_new_session=True, env={"PATH": "/usr/bin:/bin"})
    assert (tmp_path / "update.log").read_text("utf-8").endswith("cofanie\n")
