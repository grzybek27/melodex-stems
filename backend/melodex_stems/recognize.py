"""Podproces rozpoznający tekst jednego utworu: python -m melodex_stems.recognize <plik> <wynik.json> <katalog modeli> <model> [język].

Powtarzalność: przypięty model i biblioteka, dekodowanie zachłanne (bez losowości), podział nagrania zależny tylko
od dźwięku. Cohere czasem pomija śpiew w źle przyciętym fragmencie i nie podaje pewności słów, dlatego są dwa przebiegi
z innym podziałem: drugi uzupełnia luki pierwszego, a słowa, w których się różnią, dostają znacznik do sprawdzenia.
Whisper sam podaje pewność słów, więc wystarcza mu jeden przebieg.
Powtórzone refreny zostają (styl „verbatim”). Postęp trafia na stderr w formacie tqdm, czyta go kolejka.
"""
from __future__ import annotations

import importlib.metadata
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import numpy as np

from . import lyrics_model

RATE = 16000
PIECE = 35 * RATE               # tyle najwyżej przyjmuje model naraz
SECOND_PIECE = 24 * RATE        # drugi przebieg tnie w innych miejscach
LOOK_BACK = 5 * RATE            # cięcie w najcichszym miejscu ostatnich 5 s
WINDOW = RATE // 10
GAP = 2.0                       # w takiej przerwie bez słów wierzymy drugiemu przebiegowi
SAME = 0.6                      # sekundy: tak blisko to samo słowo musi paść w obu przebiegach
MAX_UNSURE = 0.5                # powyżej tego udziału niepewnych słów tekst jest zmyślony (np. język spoza listy modelu)
WHISPER_SURE = 0.7              # poniżej tej pewności słowo z Whispera jest niepewne
CLEAR_LANGUAGE = 0.85           # w piosenkach język jest pewny na 0,94 i więcej, w utworach bez śpiewu na 0,54–0,74
# Napisy końcowe z filmów, na których uczono Whispera: dopisuje je po ostatnim słowie piosenki.
CREDITS = re.compile(r"(dziękuj[eę] za (uwagę|oglądanie)|thank you( for watching)?|thanks for watching|koniec|the end|napisy .*|.*amara\.org.*)\W*", re.I)
SENTENCE_END = (".", "?", "!", "…")

Word = tuple[float, float, str, bool]    # początek, koniec, słowo, niepewne

# Częste krótkie słowa: wystarczą, żeby poznać język całej piosenki (nie pojedynczej linijki).
_COMMON = {
    "pl": "nie się jest że mnie jak mi ty już tylko cię ja gdy dla mam bo tak czy ale ze",
    "en": "the you and my me it is of that your we be for all this with know don't i'm on",
    "de": "ich du und nicht die das ist mich dich wir der mir ein bist wie es auf mein war so",
    "es": "que el los yo tu mi me con una por te no lo es se quiero como para pero más",
    "fr": "je tu les et le pas est mon que dans moi des une on pour c'est j'ai toi qui sur",
    "it": "che non il mi sono di per ti una con gli io è come più della tu amore ma nel",
    "nl": "ik je het een niet van dat mij jij maar met wat zo mijn en voor de is ben wil",
    "pt": "que eu não você um uma meu com pra mais é te de minha seu vai quando amor só tem",
}
_COMMON = {lang: frozenset(words.split()) for lang, words in _COMMON.items()}


def guess_language(words: list[Word]) -> str | None:
    """Język utworu albo None, gdy nie ma wyraźnej przewagi."""
    tokens = [t for w in words for t in re.findall(r"[^\W\d_]+(?:'[^\W\d_]+)?", w[2].lower().replace("’", "'"))]
    score = sorted(((sum(t in common for t in tokens), lang) for lang, common in _COMMON.items()), reverse=True)
    (best, lang), (second, _) = score[0], score[1]
    return lang if best >= 5 and best >= 1.5 * second else None


def load_audio(source: Path) -> np.ndarray:
    raw = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-i", str(source), "-map", "0:a:0", "-vn",
                          "-ar", str(RATE), "-ac", "1", "-f", "f32le", "-"], stdout=subprocess.PIPE, check=True).stdout
    return np.frombuffer(raw, np.float32)


def pieces(pcm: np.ndarray, size: int = PIECE) -> list[tuple[int, int]]:
    out, start = [], 0
    while len(pcm) - start > size:
        lo = start + size - LOOK_BACK
        tail = pcm[lo:start + size].reshape(-1, WINDOW)
        cut = lo + int(np.argmin((tail.astype(np.float64) ** 2).mean(axis=1))) * WINDOW + WINDOW // 2
        out.append((start, cut))
        start = cut
    if len(pcm) - start > RATE // 10:
        out.append((start, len(pcm)))
    return out


def to_lines(words: list[Word], starts: frozenset[float] = frozenset()) -> list[dict]:
    """Linijki z pauz i interpunkcji; zbyt długie dzielimy w największej pauzie. Niczego nie scalamy ani nie usuwamy.
    `starts`: początki fraz, które podał sam model. `words`: czasy słów w tej samej kolejności, do której odnosi się `unsure`."""
    groups: list[list[Word]] = []
    for w in words:
        prev = groups[-1][-1] if groups else None
        gap = w[0] - prev[1] if prev else 0.0
        if prev is None or gap >= 0.6 or w[0] in starts or prev[2].endswith(SENTENCE_END) or (prev[2].endswith(",") and gap >= 0.25):
            groups.append([w])
        else:
            groups[-1].append(w)
    lines = [part for g in groups for part in _split_long(g)]
    return [{"start": round(g[0][0], 2), "end": round(g[-1][1], 2), "text": " ".join(w[2] for w in g),
             "unsure": [i for i, w in enumerate(g) if w[3]],
             "words": [[round(w[0], 2), round(w[1], 2), w[2]] for w in g]} for g in lines]


def _split_long(g: list[Word]) -> list[list[Word]]:
    if len(g) <= 10 and g[-1][1] - g[0][0] <= 7:
        return [g]
    gaps = [(round(g[i][0] - g[i - 1][1], 3), -abs(i - len(g) / 2), i) for i in range(2, len(g) - 1)]
    if not gaps or max(gaps)[0] < 0.15 and len(g) <= 14:
        return [g]
    at = max(gaps)[2]
    return _split_long(g[:at]) + _split_long(g[at:])


def _plain(word: str) -> str:
    return "".join(re.findall(r"\w+", word.lower()))


def merge(first: list[Word], second: list[Word]) -> list[Word]:
    """Słowa pierwszego przebiegu; drugi uzupełnia luki. Niepewne = nie ma tego słowa w tym miejscu w obu przebiegach.
    """
    def confirmed(w: Word, others: list[Word]) -> bool:
        return any(abs(o[0] - w[0]) <= SAME and _plain(o[2]) == _plain(w[2]) for o in others)

    out = [(a, b, text, not confirmed((a, b, text, False), second)) for a, b, text, _ in first]
    edges = zip([0.0, *(w[1] for w in first)], [*(w[0] for w in first), float("inf")])
    for lo, hi in edges:
        if hi - lo >= GAP:
            out += [(a, b, text, True) for a, b, text, _ in second if a >= lo and b <= hi]
    return sorted(out)


def reliable(words: list[Word]) -> list[Word]:
    """Pusty wynik, gdy niepewna jest większość słów: to nie jest tekst tej piosenki."""
    return words if sum(w[3] for w in words) <= MAX_UNSURE * len(words) else []


def cohere(pcm: np.ndarray, model_dir: Path, language: str | None = None) -> tuple[list[Word], str | None]:
    import transcribe_cpp

    words: list[Word] = []
    done, total = 0, 0

    def run(session, a: int, b: int, lang: str | None) -> list[Word]:
        nonlocal done
        options = {"timestamps": "word", "transcript_style": "verbatim", **({"language": lang} if lang else {})}
        try:
            result = session.run(pcm[a:b], **options)
            found = [(a / RATE + w.t0_ms / 1000, a / RATE + w.t1_ms / 1000, w.text.strip(), False)
                     for w in result.words or ()]
        except transcribe_cpp.OutputTruncated:
            found = []  # zapętlenie na fragmencie bez śpiewu: taki fragment nie ma wiarygodnego tekstu
        done += 1
        print(f" {min(99, 100 * done // total)}%| {done}/{total}", file=sys.stderr, flush=True)
        return [w for w in found if w[2]]

    with transcribe_cpp.Model(str(model_dir / lyrics_model.MODELS["cohere"].files[0][0])) as model, \
            model.session(n_threads=int(os.environ.get("OMP_NUM_THREADS", "4"))) as session:
        parts, again = pieces(pcm), pieces(pcm, SECOND_PIECE)
        total = len(parts) + len(again)
        for a, b in parts:
            words += run(session, a, b, language)
        language = language or guess_language(words)
        # Bez żadnego słowa w pierwszym przebiegu utwór jest instrumentalny: drugi mógłby już tylko coś zmyślić.
        second = [w for a, b in again for w in run(session, a, b, language)] if words else []
    return merge(words, second), language


def whisper(pcm: np.ndarray, model_dir: Path, language: str | None = None) -> tuple[list[list[tuple[float, float, str, float]]], str | None]:
    """Frazy, a w nich słowa z pewnością 0–1 zamiast znacznika."""
    from faster_whisper import WhisperModel

    model = WhisperModel(str((model_dir / lyrics_model.MODELS["whisper"].files[0][0]).parent), device="cpu", compute_type="int8",
                         cpu_threads=int(os.environ.get("OMP_NUM_THREADS", "4")), local_files_only=True)
    print(" 1%| 0", file=sys.stderr, flush=True)
    if not language:
        if not len(pcm):
            return [], None
        # Język z wielu miejsc nagrania: sam początek to często wstęp bez śpiewu.
        language, sure, _ = model.detect_language(pcm, language_detection_segments=8, language_detection_threshold=0.9)
        if sure < CLEAR_LANGUAGE:
            return [], None     # nikt nie śpiewa; Whisper zmyśliłby tu tekst
    # Bez losowości i bez przenoszenia błędów do następnych fragmentów.
    segments, _ = model.transcribe(pcm, language=language, beam_size=5, temperature=0.0, condition_on_previous_text=False,
                                   word_timestamps=True, hallucination_silence_threshold=2.0)
    phrases = []
    for s in segments:
        print(f" {min(99, max(1, round(100 * s.end * RATE / len(pcm))))}%| {s.end:.0f}", file=sys.stderr, flush=True)
        if s.compression_ratio > 2.4 and s.no_speech_prob > 0.6:
            continue            # zapętlenie na fragmencie bez śpiewu
        words = [(float(w.start), float(w.end), w.word.strip(), float(w.probability)) for w in s.words or () if w.word.strip()]
        if words:
            phrases.append(words)
    return without_credits(phrases), language


def without_credits(phrases: list[list[tuple]]) -> list[list[tuple]]:
    while phrases and CREDITS.fullmatch(" ".join(w[2] for w in phrases[-1])):
        phrases = phrases[:-1]
    return phrases


def recognize(pcm: np.ndarray, model_dir: Path, model: str = lyrics_model.DEFAULT, language: str | None = None) -> tuple[list[dict], str | None]:
    if model == "whisper":
        phrases, language = whisper(pcm, model_dir, language)
        words = [(a, b, text, p < WHISPER_SURE) for phrase in phrases for a, b, text, p in phrase]
        return to_lines(reliable(words), frozenset(phrase[0][0] for phrase in phrases)), language
    words, language = cohere(pcm, model_dir, language)
    return to_lines(reliable(words)), language


def main(source: Path, out: Path, model_dir: Path, model: str, language: str = "") -> None:
    lines, lang = recognize(load_audio(source), model_dir, model, language or None)
    m = lyrics_model.MODELS[model]
    engine = {"cohere": "transcribe-cpp", "whisper": "faster-whisper"}[model]
    out.write_text(json.dumps({
        "text": "\n".join(x["text"] for x in lines), "lines": lines, "language": lang, "model_id": model,
        "model": f"{m.name} {m.revision[:8]}, {engine} {importlib.metadata.version(engine)}",
    }, ensure_ascii=False), "utf-8")


if __name__ == "__main__":
    main(Path(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3]), *sys.argv[4:6])
