"""Plik miksera: wokal i podkład w jednym FLAC z 4 kanałami (0-1 wokal, 2-3 podkład).

Dwa osobne odtwarzacze w przeglądarce rozjeżdżałyby się o dziesiątki milisekund. Tutaj oba tory są w tych samych
ramkach, więc zostają zgrane co do próbki także po przewinięciu i zmianie tempa.
"""
from __future__ import annotations

import os
import subprocess
import threading
import uuid
from pathlib import Path

MIN_FREE = 1024 ** 3
_lock = threading.Lock()


def ensure(folder: Path, vocals: Path, instrumental: Path, tmp: Path, name: str = "mix") -> Path:
    """Gotowy plik obok ścieżek; powstaje przy pierwszym użyciu (kilka sekund) i znika razem z nimi."""
    final = folder / f"{name}.flac"
    with _lock:
        if final.is_file():
            return final
        part = tmp / f"mix-{uuid.uuid4().hex}.flac"
        try:
            # W trakcie pracy utwór mógł zostać rozdzielony od nowa. Plik z poprzednich ścieżek nie może trafić do nowych, więc powstaje jeszcze raz.
            for _ in range(2):
                source = _mark(vocals)
                _join(vocals, instrumental, part)
                if _mark(vocals) == source:
                    os.replace(part, final)     # gdy wynik właśnie usunięto z cache, katalogu nie ma i to się nie uda
                    return final
            raise RuntimeError("ścieżki zmieniły się w trakcie pracy")
        finally:
            part.unlink(missing_ok=True)


def _mark(file: Path) -> tuple[int, int]:
    st = file.stat()
    return st.st_ino, st.st_mtime_ns


def _join(vocals: Path, instrumental: Path, out: Path) -> None:
    # join z jawną mapą: zwykłe amerge + pan miesza kanały przy zamianie układu.
    run = subprocess.run(
        ["nice", "-n", "5", "ffmpeg", "-nostdin", "-v", "error", "-y", "-i", str(vocals), "-i", str(instrumental), "-filter_complex",
         "[0:a]aformat=channel_layouts=stereo[v];[1:a]aformat=channel_layouts=stereo[i];[v][i]join=inputs=2:channel_layout=quad:map=0.0-FL|0.1-FR|1.0-BL|1.1-BR", "-map_metadata", "-1",
         "-c:a", "flac", "-sample_fmt", "s16", "-compression_level", "3", str(out)], capture_output=True, timeout=300)
    if run.returncode:
        raise RuntimeError(run.stderr.decode("utf-8", "replace").strip()[:300] or "ffmpeg")
