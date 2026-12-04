"""Wortzeiten bestimmen: Forced Alignment der bekannten Lyrics an die
Gesangsspur (stable-ts / Whisper) und Korrekturen anhand der Gesangslautstärke.
Das Ergebnis ist eine gute erste Fassung – Fehler werden im Editor korrigiert."""

from __future__ import annotations

import re
import sys
from pathlib import Path

from .media import load_audio
from .project import Word

COLLAPSED = 0.03        # s: so kurze Wörter hat stable-ts nicht wirklich gefunden


def _word_times(result, tokens: list[str]) -> list[tuple[float, float]]:
    """stable-ts-Wörter → Zeichenpositionen → (Start, Ende) je Original-Wort.
    So ist egal, wie stable-ts Wörter intern zerlegt hat."""
    char_times: list[tuple[float, float]] = []
    for seg in result.segments:
        for w in seg.words:
            chars = re.sub(r"\s+", "", w.word)
            char_times.extend([(w.start, w.end)] * len(chars))
    expected = sum(len(t) for t in tokens)
    if len(char_times) != expected:
        print(f"  Warnung: Zeichenanzahl weicht ab ({len(char_times)} vs. "
              f"{expected}); Timing kann am Ende ungenau sein.", file=sys.stderr)
    times, pos, last = [], 0, (0.0, 0.0)
    for tok in tokens:
        span = char_times[pos:pos + len(tok)] or [last]
        pos += len(tok)
        times.append((span[0][0], span[-1][1]))
        last = (span[-1][1], span[-1][1])
    return times


def vocal_onset(audio, sr: int, block: float = 0.5, below: float = 12.0, sustain: int = 3) -> float:
    """Beginn des kräftigen Gesangs: erste 1,5 s, die durchgehend höchstens 12 dB
    unter dem lauten Gesang liegen. Davor ist in der Gesangsspur oft nur leises
    Übersprechen der Instrumente – dort sucht Whisper sonst die ersten Zeilen."""
    import numpy as np

    hop = int(sr * block)
    n = len(audio) // hop
    if n < sustain:
        return 0.0
    db = 20 * np.log10(np.sqrt((audio[:n * hop].astype(np.float64).reshape(n, hop) ** 2).mean(1)) + 1e-9)
    strong = db >= np.percentile(db, 95) - below
    for k in range(n - sustain + 1):
        if strong[k:k + sustain].all():
            return k * block
    return 0.0


def _realign_collapsed(model, audio, sr: int, tokens: list[str],
                       times: list[tuple[float, float]], language) -> int:
    """Whisper schiebt manchmal mehrere Wörter auf denselben Zeitpunkt (typisch:
    eine wiederholte Zeile oder die ersten Zeilen nach einem langen Intro). Der
    richtige Gesang liegt dann zwischen dem Wort davor und dem Wort danach.
    Die Gruppe wird deshalb samt Vorgänger- und Folgewort (die meist die Zeit
    der Gruppe abbekommen haben) nur auf diesem Abschnitt neu ausgerichtet:
    - einzelne Wörter zwischen zwei zusammengefallenen gehören mit zur Gruppe,
    - am Liedanfang beginnt der Abschnitt erst kurz vor dem kräftigen Gesang,
    - bis zu drei Durchgänge, solange sich etwas verbessert."""
    n = len(tokens)
    start = max(0.0, vocal_onset(audio, sr) - 1.0)
    col = lambda k: times[k][1] - times[k][0] < COLLAPSED
    total = 0
    for _ in range(3):
        fixed, i = 0, 0
        while i < n:
            j = i
            while j < n and col(j):
                j += 1
            if j - i < 2:
                i = max(j, i + 1)
                continue
            while j + 1 < n and col(j + 1):     # ein Wort Abstand: gleiche Gruppe
                j += 2
                while j < n and col(j):
                    j += 1
            g0, g1 = max(0, i - 1), min(n, j + 1)  # + Vorgänger- und Folgewort
            t0 = times[g0][0] if g0 < i else start
            t1 = times[g1][1] if g1 < n else len(audio) / sr
            if t1 - t0 >= 0.5:
                res = model.align(audio[int(t0 * sr):int(t1 * sr)],
                                  " ".join(tokens[g0:g1]), language=language)
                new = _word_times(res, tokens[g0:g1])
                before = sum(col(k) for k in range(g0, g1))
                still = sum(e - s < COLLAPSED for s, e in new)
                if still < before:
                    times[g0:g1] = [(s + t0, e + t0) for s, e in new]
                    fixed += before - still
            i = g1
        total += fixed
        if not fixed:
            break
    return total


BREAK_MIN = 3.0         # s: so lange Gesangspause erwarten wir bei [Instrumental]
BREAK_DB = 25.0         # so viel leiser als der laute Gesang gilt dort als Stille
BREAK_SLACK = 0.3       # s: so weit dürfen Wörter in die Pause hineinragen


def _silences(audio, sr: int, min_len: float) -> list[tuple[float, float]]:
    """Stille Strecken der Gesangsspur (≥ min_len) zwischen erstem und letztem Gesang."""
    import numpy as np

    hop = int(sr * 0.02)
    n = len(audio) // hop
    db = 20 * np.log10(np.sqrt((audio[:n * hop].astype(np.float64).reshape(n, hop) ** 2).mean(1)) + 1e-9)
    quiet = np.concatenate([[False], db < np.percentile(db, 95) - BREAK_DB, [False]]).astype(int)
    edges = np.flatnonzero(np.diff(quiet))
    runs: list[list[int]] = []
    for a, b in zip(edges[::2], edges[1::2]):
        if runs and a - runs[-1][1] < 25:       # < 0,5 s Gesang dazwischen: Ausreißer
            runs[-1][1] = b
        else:
            runs.append([a, b])
    return [(a * 0.02, b * 0.02) for a, b in runs
            if a > 0 and b < n and (b - a) * 0.02 >= min_len]


def _respect_breaks(model, audio, sr: int, tokens: list[str], times: list[tuple[float, float]],
                    breaks: list[int], language) -> int:
    """[Instrumental], [Solo] … in den Lyrics: vor dem Wort breaks[k] kommt eine
    längere Gesangspause. Liegt sie nicht zwischen den beiden Strophen, wird
    die passende Pause der Gesangsspur gesucht (die nächstgelegene, in der
    richtigen Reihenfolge) und der Text zwischen zwei Pausen nur auf seinem
    eigenen Abschnitt neu ausgerichtet. Gibt die Zahl neu ausgerichteter Abschnitte zurück."""
    if not breaks:
        return 0
    runs = _silences(audio, sr, BREAK_MIN)
    found: list[tuple[float, float] | None] = []
    used = -1                                   # Index der zuletzt vergebenen Pause
    for F in breaks:
        a, b = times[F - 1][1], times[F][0]
        mid = (a + b) / 2
        inside = [k for k, (s, e) in enumerate(runs)
                  if k > used and min(e, b) - max(s, a) >= BREAK_MIN]
        cand = inside or [k for k in range(used + 1, len(runs))]
        if not cand:
            found.append(None)
            continue
        k = min(cand, key=lambda k: abs((runs[k][0] + runs[k][1]) / 2 - mid))
        found.append(runs[k])
        used = k
    # Abschnitte zwischen den Pausen
    bounds = [0] + breaks + [len(tokens)]
    edges = [(None, None)] + found + [(None, None)]
    start = max(0.0, vocal_onset(audio, sr) - 1.0)
    end = len(audio) / sr
    redone = 0
    for k in range(len(bounds) - 1):
        i0, i1 = bounds[k], bounds[k + 1]
        if (k > 0 and edges[k] is None) or (k + 1 < len(edges) - 1 and edges[k + 1] is None):
            continue                            # Pause nicht gefunden: nichts erzwingen
        t0 = edges[k][1] - BREAK_SLACK if k > 0 else start
        t1 = edges[k + 1][0] + BREAK_SLACK if k + 1 < len(bounds) - 1 else end
        outside = sum(s < t0 - BREAK_SLACK or e > t1 + BREAK_SLACK for s, e in times[i0:i1])
        if not outside or t1 - t0 < 1.0:
            continue
        res = model.align(audio[int(t0 * sr):int(t1 * sr)], " ".join(tokens[i0:i1]),
                          language=language)
        times[i0:i1] = [(s + t0, e + t0) for s, e in _word_times(res, tokens[i0:i1])]
        print(f"  Pause vor Wort {i0} ({tokens[i0]!r}): {outside} Wörter lagen außerhalb "
              f"ihres Abschnitts {t0:.1f}–{t1:.1f} s → neu ausgerichtet")
        redone += 1
    return redone


LATE_MIN = 0.1          # s: ab so viel Verspätung wird ein Zeilenanfang korrigiert
ONSET_BACK = 1.2        # s: so weit vor dem Zeilenanfang wird nach dem Atemloch gesucht
DIP_DB = 15.0           # so viel leiser als der laute Gesang gilt als Atemloch …
DIP_DEEP = 20.0         # … und so tief muss es an seiner tiefsten Stelle sein
DIP_MERGE = 0.15        # s: kürzere Gesangsfetzen im Atemloch zählen dazu
LETTER = 0.06           # s je Buchstabe: Mindestdauer des letzten Worts der Vorzeile


def _loudness(audio, sr: int):
    """Lautstärke in dB je FRAME und Bezugswert (lauter Gesang)."""
    import numpy as np

    hop = int(sr * FRAME)
    n = len(audio) // hop
    db = 20 * np.log10(np.sqrt((audio[:n * hop].astype(np.float64).reshape(n, hop) ** 2).mean(1)) + 1e-9)
    return db, float(np.percentile(db, 95))


def _line_onset(db, ref: float, lo: float, start: float) -> tuple[float, float] | None:
    """Einsatz einer Zeile, die laut Whisper bei start beginnt: Ende des
    deutlichsten Atemlochs zwischen lo und start. Gibt (Einsatz, Beginn des
    Atemlochs) zurück, falls der Gesang dort klar früher wieder einsetzt."""
    import numpy as np

    f_lo, f_hi = max(0, int(lo / FRAME)), min(len(db), int(start / FRAME) + 2)
    if f_hi - f_lo < 4:
        return None
    seg = db[f_lo:f_hi]
    dip = np.concatenate([[False], seg < ref - DIP_DB, [False]]).astype(int)
    edges = np.flatnonzero(np.diff(dip))
    runs: list[list[int]] = []
    for a, b in zip(edges[::2], edges[1::2]):
        if runs and a - runs[-1][1] < DIP_MERGE / FRAME:
            runs[-1][1] = b
        else:
            runs.append([a, b])
    runs = [r for r in runs if r[1] - r[0] >= 2 and seg[r[0]:r[1]].min() < ref - DIP_DEEP
            and r[1] < len(seg)]                # Atemloch muss vor dem Einsatz enden
    if not runs:
        return None
    # das „tiefste“ Loch (Tiefe × Länge) – kurze Löcher sind meist Konsonanten (k, t, p)
    a, b = max(runs, key=lambda r: (np.clip(ref - DIP_DB - seg[r[0]:r[1]], 0, None).sum(), r[0]))
    onset = (f_lo + b) * FRAME
    if onset > start - LATE_MIN:
        return None
    sung = db[f_lo + b:int(start / FRAME)] >= ref - DIP_DB
    if not sung.size or sung.mean() < 0.7:      # dazwischen muss gesungen werden
        return None
    return onset, (f_lo + a) * FRAME


def _fix_line_starts(model, audio, sr: int, tokens: list[str], times: list[tuple[float, float]],
                     line_starts: list[int], language) -> int:
    """Whisper setzt das erste Wort einer Zeile oft zu spät an – meist erst
    nach der ersten Silbe – und drängt damit die folgenden Wörter nach hinten.
    Vor einer Zeile liegt aber fast immer ein Atemloch in der Gesangsspur, nach
    dem die Zeile einsetzt. Setzt der Gesang deutlich vor dem ersten Wort
    wieder ein, wird die Zeile ab diesem Einsatz neu ausgerichtet (bis zum
    Einsatz der nächsten Zeile); das letzte Wort der Vorzeile endet spätestens
    am Atemloch. Gibt die Zahl korrigierter Zeilen zurück."""
    n = len(tokens)
    if not line_starts:
        return 0
    db, ref = _loudness(audio, sr)
    col = lambda t: t[1] - t[0] < COLLAPSED
    bounds = line_starts + [n]
    onsets: list[tuple[float, float] | None] = []
    for k, i0 in enumerate(line_starts):
        start = times[i0][0]
        # das letzte Wort der Vorzeile braucht seine Zeit – Löcher darin
        # sind Konsonanten (z.B. „schre-ck-en“), kein Atemholen
        lo = times[i0 - 1][0] + max(0.3, LETTER * len(tokens[i0 - 1])) if i0 > 0 else 0.0
        found = None
        if not col(times[i0]):
            found = _line_onset(db, ref, max(lo, start - ONSET_BACK), start)
        onsets.append(found)
    end = len(audio) / sr
    fixed = 0
    for k, found in enumerate(onsets):
        if not found:
            continue
        onset, dip0 = found
        i0, i1 = bounds[k], bounds[k + 1]
        old = times[i0:i1]
        t0 = max(0.0, onset - 0.1)
        t1 = (onsets[k + 1][0] if k + 1 < len(onsets) and onsets[k + 1]
              else times[i1][0] if i1 < n else min(end, old[-1][1] + 0.5))
        new = None
        if t1 - t0 >= 0.3 * (i1 - i0):
            res = model.align(audio[int(t0 * sr):int(t1 * sr)], " ".join(tokens[i0:i1]),
                              language=language)
            new = [(s + t0, e + t0) for s, e in _word_times(res, tokens[i0:i1])]
            # nur übernehmen, wenn es den Anfang verbessert, nichts zusammenfällt
            # und die Zeile nicht deutlich früher endet (Whisper quetscht lang
            # gehaltene Zeilen sonst gern an den Anfang des Abschnitts)
            if (sum(map(col, new)) > sum(map(col, old)) or new[0][0] > old[0][0] - LATE_MIN / 2
                    or new[0][0] < onset - 0.15 or new[-1][1] < old[-1][1] - 0.4):
                new = None
        if new is None:                         # sonst nur das erste Wort vorziehen
            new = [(onset, old[0][1])] + old[1:]
        elif new[0][0] > onset + 0.05:
            new[0] = (onset, new[0][1])
        times[i0:i1] = new
        if i0 > 0 and times[i0 - 1][1] > dip0:
            s, _ = times[i0 - 1]
            times[i0 - 1] = (s, max(s + 0.1, min(dip0, onset)))
        fixed += 1
    return fixed


def detect_language(model, audio, sr: int) -> str:
    """Sprache mit Whisper erkennen – an den 30 s mit dem meisten Gesang."""
    import numpy as np
    import whisper

    win, hop = 30 * sr, sr
    if len(audio) > win:
        n = len(audio) // hop
        per_sec = (audio[:n * hop].astype(np.float64) ** 2).reshape(n, hop).sum(1)
        per_win = np.convolve(per_sec, np.ones(win // hop), "valid")
        start = int(np.argmax(per_win)) * hop
        audio = audio[start:start + win]
    mel = whisper.log_mel_spectrogram(whisper.pad_or_trim(audio), model.dims.n_mels)
    _, probs = model.detect_language(mel.to(model.device))
    return max(probs, key=probs.get)


def align(vocals: Path, lines: list[list[str]], stanzas: list[int], model_name: str,
          language: str | None, device: str, breaks: set[int] | None = None
          ) -> tuple[list[Word], str]:
    """Gibt die Wörter und die (ggf. erkannte) Sprache zurück.
    breaks: Strophen, vor denen in den Lyrics [Instrumental] o.ä. steht."""
    print(f"Forced Alignment mit stable-ts / Whisper '{model_name}' …")
    import stable_whisper

    sr = 16000
    text = "\n".join(" ".join(l) for l in lines)
    model = stable_whisper.load_model(model_name, device=device)
    audio = load_audio(vocals, sr, mono=True)
    if not language:                        # stable-ts braucht eine Sprache
        language = detect_language(model, audio, sr)
        print(f"  Erkannte Sprache: {language}")
    result = model.align(audio, text, language=language, original_split=True)

    tokens = [tok for line in lines for tok in line]
    times = _word_times(result, tokens)
    first = {}                                  # Strophe → Index ihres ersten Worts
    k = 0
    for line, stanza in zip(lines, stanzas):
        first.setdefault(stanza, k)
        k += len(line)
    _respect_breaks(model, audio, sr, tokens, times,
                    sorted(first[s] for s in (breaks or ()) if s in first and first[s] > 0),
                    language)
    fixed = _realign_collapsed(model, audio, sr, tokens, times, language)
    if fixed:
        print(f"  {fixed} zusammengefallene Wörter neu ausgerichtet")
    starts = [0]
    for line in lines[:-1]:
        starts.append(starts[-1] + len(line))
    late = _fix_line_starts(model, audio, sr, tokens, times,
                            [s for s, l in zip(starts, lines) if l], language)
    if late:
        print(f"  {late} zu spät beginnende Zeilen am Atemloch davor neu angesetzt")

    words: list[Word] = []
    it = iter(times)
    for line, stanza in zip(lines, stanzas):
        for i, tok in enumerate(line):
            start, end = next(it)
            words.append(Word(tok, start, max(end, start + 0.05),
                              line_end=(i == len(line) - 1), stanza=stanza))
    return words, language


SILENCE_DB = 25.0       # so viel leiser als der laute Gesang gilt als Stille
WEAK_DB = 15.0          # so viel leiser gilt als schwacher Gesang (Hintergrund, Atmen)
SILENCE_MIN = 0.2       # s: so lange Stille beendet ein Wort
MIN_WORD = 0.1          # s: Mindestlänge eines Worts nach der Korrektur
FRAME = 0.02            # s: Auflösung der Lautstärkemessung
REJOIN_GAP = 1.0        # s: so lange stumme Pause mitten in einer Zeile ist verdächtig
SQUASHED = 0.2          # s: kürzere Wörter gelten als zusammengequetscht
GLUED = 0.3             # s: so nah aneinander gelten zwei Wörter als zusammenhängend


def fit_to_vocals(words: list[Word], vocals: Path) -> tuple[int, int, int]:
    """Korrigiert typische Alignment-Fehler anhand der Gesangsspur, die in
    Pausen praktisch still ist:
      - Wörter, die Whisper in eine Pause gelegt hat, werden auf den noch
        freien Gesang zwischen ihren Nachbarwörtern verteilt.
      - Wörter, die über eine Pause hinaus gedehnt sind (oft das letzte Wort
        vor einer Pause), enden dort, wo der Gesang aufhört.
      - Wörter, die durch eine lange Pause von ihrer Zeile getrennt und dabei
        zusammengequetscht sind (z.B. das letzte Wort einer Zeile, das auf den
        Einsatz der nächsten Zeile gerutscht ist), teilen sich den Gesang
        ihres Nachbarworts.
    Gibt (zurückgeholte, verschobene, gekürzte) Wörter zurück."""
    import numpy as np

    sr = 16000
    hop = int(sr * FRAME)
    audio = load_audio(vocals, sr, mono=True)
    frames = audio[:len(audio) // hop * hop].reshape(-1, hop)
    db = 20 * np.log10(np.sqrt((frames ** 2).mean(1)) + 1e-9)
    quiet = db < np.percentile(db, 95) - SILENCE_DB
    weak = db < np.percentile(db, 95) - WEAK_DB

    trimmed = {id(w) for w in _trim_ends(words, quiet)}
    moved = _move_silent_words(words, quiet)
    # erst nach dem Verschieben: vorher liegt das Nachbarwort oft selbst noch
    # in der Pause, sodass die Lücke zum abgerutschten Wort nicht sichtbar ist
    rejoined = (_fix_stanza_borders(words, quiet) + _rejoin_line_words(words, quiet, weak)
                + _claim_free_vocals(words, quiet))
    trimmed |= {id(w) for w in _trim_ends(words, quiet)}
    _extend_held(words, quiet)
    _snap_line_starts(words, *_loudness(audio, sr))
    return rejoined, moved, len(trimmed)


def _snap_line_starts(words: list[Word], db, ref: float) -> int:
    """Letzte Kontrolle der Zeilenanfänge (siehe _fix_line_starts): beginnt der
    Gesang nach dem Atemloch klar vor dem ersten Wort, beginnt es dort; das
    letzte Wort der Vorzeile endet spätestens am Atemloch."""
    fixed = 0
    for i, w in enumerate(words):
        if i and not words[i - 1].line_end:
            continue
        p = words[i - 1] if i else None
        lo = p.start + max(0.3, LETTER * len(p.text)) if p else 0.0
        found = _line_onset(db, ref, max(lo, w.start - ONSET_BACK), w.start)
        if not found:
            continue
        w.start = found[0]
        if p and p.end > found[1]:
            p.end = max(p.start + MIN_WORD, min(found[1], w.start))
        fixed += 1
    return fixed


def _extend_held(words: list[Word], quiet) -> None:
    """Wird zwischen zwei Wörtern derselben Zeile weitergesungen, ist das erste
    Wort gehalten – es reicht bis zum Ende dieses Gesangs (sonst stockt die
    Einfärbung mitten in der Zeile)."""
    n = len(quiet)
    for a, b in zip(words, words[1:]):
        if a.line_end or b.start - a.end <= GLUED:
            continue
        f, f1 = int(a.end / FRAME), min(n, int(b.start / FRAME))
        while f < f1 and not quiet[f]:
            f += 1
        a.end = max(a.end, f * FRAME)


def _silent_gap(a: Word, b: Word, quiet) -> float:
    """Länge der Pause zwischen a und b, falls dort (fast) nicht gesungen wird."""
    gap = quiet[int(a.end / FRAME):min(len(quiet), int(b.start / FRAME))]
    return b.start - a.end if gap.size and gap.mean() >= 0.8 else 0.0


def _longest_run(voiced):
    """Längstes zusammenhängendes Gesangsstück (Lücken < SILENCE_MIN zählen mit)."""
    import numpy as np

    if not len(voiced):
        return voiced
    runs = np.split(voiced, np.flatnonzero(np.diff(voiced) > SILENCE_MIN / FRAME) + 1)
    run = max(runs, key=lambda r: r[-1] - r[0])
    return voiced[(voiced >= run[0]) & (voiced <= run[-1])]


def _spread(group: list[Word], voiced) -> None:
    """Verteilt die Wörter anteilig nach Textlänge auf die Gesangs-Frames."""
    import numpy as np

    cum = np.cumsum([0] + [len(w.text) for w in group])
    bounds = np.round(cum / cum[-1] * len(voiced)).astype(int)
    for w, lo, hi in zip(group, bounds[:-1], bounds[1:]):
        w.start = voiced[lo] * FRAME
        w.end = (voiced[max(lo, hi - 1)] + 1) * FRAME


def _longest_silence(t0: float, t1: float, quiet) -> tuple[float, float, float]:
    """Längste stille Strecke zwischen t0 und t1: (Länge, Beginn, Ende) in s."""
    import numpy as np

    f0, f1 = int(t0 / FRAME), min(len(quiet), int(t1 / FRAME))
    if f1 <= f0:
        return 0.0, t0, t0
    q = np.concatenate([[False], quiet[f0:f1], [False]]).astype(int)
    edges = np.flatnonzero(np.diff(q))
    if not len(edges):
        return 0.0, t0, t0
    starts, ends = edges[::2], edges[1::2]
    k = int(np.argmax(ends - starts))
    return (ends[k] - starts[k]) * FRAME, (f0 + starts[k]) * FRAME, (f0 + ends[k]) * FRAME


def _fix_stanza_borders(words: list[Word], quiet) -> int:
    """Zwischen zwei Strophen liegt meist die längste Pause der Umgebung. Liegt
    die lange Pause stattdessen in der letzten Zeile der einen bzw. der ersten
    Zeile der nächsten Strophe, sind die Wörter dahinter bzw. davor über die
    Strophengrenze gerutscht. Sie werden – zusammen mit dem Wort direkt an der
    Pause – auf den Gesang auf ihrer Seite der Pause verteilt. Gemessen wird
    die längste stille Strecke zwischen zwei Wörtern, auch wenn dazwischen
    teilweise gesungen wird (der Gesang der abgerutschten Wörter)."""
    import numpy as np

    n = len(quiet)
    min_frames = round(MIN_WORD / FRAME)
    fixed = 0
    for L in range(len(words) - 1):
        F = L + 1
        if words[L].stanza == words[F].stanza:
            continue
        border = _longest_silence(words[L].end, words[F].start, quiet)[0]
        # letzte Zeile der alten Strophe: Wörter hinter einer langen Pause?
        j0 = L
        while j0 > 0 and not words[j0 - 1].line_end:
            j0 -= 1
        gaps = [(_longest_silence(words[j - 1].end, words[j].start, quiet), j)
                for j in range(j0 + 1, L + 1)]
        (g, sil0, _), j = max(gaps, default=((0.0, 0.0, 0.0), 0))
        if g >= REJOIN_GAP and g > border + 0.5:
            group = words[j - 1:L + 1]          # Wort vor der Pause + abgerutschte
            t0 = words[j - 2].end if j >= 2 else group[0].start
            f0, f1 = int(np.ceil(t0 / FRAME)), min(n, int(sil0 / FRAME))
            voiced = np.flatnonzero(~quiet[f0:f1]) + f0
            if len(voiced) >= len(group) * min_frames:
                _spread(group, voiced)
                fixed += len(group) - 1
                continue
        # erste Zeile der neuen Strophe: Wörter vor einer langen Pause?
        k1 = F
        while k1 < len(words) - 1 and not words[k1].line_end:
            k1 += 1
        gaps = [(_longest_silence(words[k].end, words[k + 1].start, quiet), k)
                for k in range(F, k1)]
        (g, _, sil1), k = max(gaps, default=((0.0, 0.0, 0.0), 0))
        if g >= REJOIN_GAP and g > border + 0.5:
            group = words[F:k + 2]              # abgerutschte + Wort nach der Pause
            t1 = words[k + 2].start if k + 2 < len(words) else group[-1].end
            f0, f1 = int(np.ceil(sil1 / FRAME)), min(n, int(t1 / FRAME))
            voiced = np.flatnonzero(~quiet[f0:f1]) + f0
            if len(voiced) >= len(group) * min_frames:
                _spread(group, voiced)
                fixed += len(group) - 1
    return fixed


def _weak_chain(words: list[Word], i: int, step: int, weak) -> list[Word]:
    """Wörter derselben Zeile, die (in Richtung step) direkt an words[i] kleben
    und nur auf schwachem Gesang liegen – Whisper hat sie mit words[i] an die
    falsche Stelle gelegt."""
    import numpy as np

    chain, k = [], i
    while 0 <= k + step < len(words):
        a, b = sorted((words[k], words[k + step]), key=lambda w: w.start)
        nb = words[k + step]
        seg = weak[int(nb.start / FRAME):min(len(weak), int(np.ceil(nb.end / FRAME)))]
        if a.line_end or b.start - a.end > GLUED or not seg.size or seg.mean() <= 0.5:
            break
        chain.append(nb)
        k += step
    return chain if step > 0 else chain[::-1]


def _rejoin_line_words(words: list[Word], quiet, weak) -> int:
    """Zwei Nachbarwörter derselben Zeile mit einer langen Lücke dazwischen,
    von denen eins zusammengequetscht ist: Whisper hat das gequetschte Wort an
    den falschen Gesang geklebt (typisch: letztes Wort der Zeile sitzt auf dem
    ersten Wort der nächsten Zeile).
      - Lücke stumm: beide Wörter teilen sich den Gesang des intakten Worts.
      - In der Lücke wird gesungen: das ist der Gesang des gequetschten Worts –
        und der Wörter, die auf schwachem Gesang daran kleben (z.B. "Wir kommen
        in" vor "schwarz," in Siamo Tutti, 2:32)."""
    import numpy as np

    n = len(quiet)
    fixed = 0
    for i in range(len(words) - 1):
        a, b = words[i], words[i + 1]
        if a.line_end:                      # Pause zwischen Zeilen ist normal
            continue
        gap = quiet[int(a.end / FRAME):min(n, int(b.start / FRAME))]
        if b.start - a.end < REJOIN_GAP or gap.size == 0:
            continue
        a_sq, b_sq = a.end - a.start < SQUASHED, b.end - b.start < SQUASHED
        if gap.mean() <= 0.5 and a_sq != b_sq:
            voiced = _longest_run(np.flatnonzero(~gap) + int(a.end / FRAME))
            group = ([b] + _weak_chain(words, i + 1, 1, weak) if b_sq
                     else _weak_chain(words, i, -1, weak) + [a])
            if len(voiced) >= len(group) * round(MIN_WORD / FRAME):
                _spread(group, voiced)
                fixed += len(group)
            continue
        if gap.mean() < 0.8:
            continue
        if b.end - b.start < SQUASHED <= a.end - a.start:
            host = a
        elif a.end - a.start < SQUASHED <= b.end - b.start:
            host = b
        else:
            continue
        f0, f1 = int(host.start / FRAME), min(n, int(np.ceil(host.end / FRAME)))
        voiced = np.flatnonzero(~quiet[f0:f1]) + f0
        if len(voiced) < 2 * round(MIN_WORD / FRAME):
            continue
        cum = np.cumsum([0, len(a.text), len(b.text)])
        bounds = np.round(cum / cum[-1] * len(voiced)).astype(int)
        for w, lo, hi in zip((a, b), bounds[:-1], bounds[1:]):
            w.start = voiced[lo] * FRAME
            w.end = (voiced[max(lo, hi - 1)] + 1) * FRAME
        fixed += 1
    return fixed


def _claim_free_vocals(words: list[Word], quiet) -> int:
    """Ein zusammengequetschtes Wort, direkt neben dem Gesang liegt, den kein
    Wort abdeckt (typisch: erstes Wort einer Zeile klebt am Anfang des zweiten,
    obwohl davor schon gesungen wird). Das Wort und sein Nachbar auf der
    anderen Seite werden auf diesen freien Gesang plus den Gesang des Nachbarn
    verteilt."""
    import numpy as np

    n = len(quiet)
    need = round(MIN_WORD / FRAME)
    fixed = 0
    for i, w in enumerate(words):
        if w.end - w.start >= MIN_WORD:
            continue
        # freier Gesang direkt davor (bis zum Ende des Vorgängers) …
        lo = words[i - 1].end if i > 0 else 0.0
        f0, f1 = int(np.ceil(lo / FRAME)), min(n, int(w.start / FRAME))
        free = np.flatnonzero(~quiet[f0:f1]) + f0
        if len(free) >= need and free[-1] >= f1 - 2:
            free = _longest_run(free)
            nb = words[i + 1] if i + 1 < len(words) and not w.line_end else None
            if free[-1] >= f1 - 2 and nb and nb.start - w.end <= GLUED:
                g0, g1 = free[0], min(n, int(np.ceil(nb.end / FRAME)))
                voiced = np.flatnonzero(~quiet[g0:g1]) + g0
                if len(voiced) >= 2 * need:
                    _spread([w, nb], voiced)
                    fixed += 1
                    continue
        # … oder direkt danach (bis zum Anfang des Nachfolgers)
        hi = words[i + 1].start if i + 1 < len(words) else n * FRAME
        f0, f1 = int(np.ceil(w.end / FRAME)), min(n, int(hi / FRAME))
        free = np.flatnonzero(~quiet[f0:f1]) + f0
        if len(free) >= need and free[0] <= f0 + 2 and i > 0 and not words[i - 1].line_end:
            free = _longest_run(free)
            nb = words[i - 1]
            if free[0] <= f0 + 2 and w.start - nb.end <= GLUED:
                g0, g1 = int(nb.start / FRAME), free[-1] + 1
                voiced = np.flatnonzero(~quiet[g0:g1]) + g0
                if len(voiced) >= 2 * need:
                    _spread([nb, w], voiced)
                    fixed += 1
    return fixed


def _trim_ends(words: list[Word], quiet) -> list[Word]:
    need = round(SILENCE_MIN / FRAME)
    min_len = round(MIN_WORD / FRAME)
    trimmed = []
    for w in words:
        f0, f1 = int(w.start / FRAME), min(len(quiet), int(w.end / FRAME))
        run = 0
        for f in range(f0 + min_len, f1):
            run = run + 1 if quiet[f] else 0
            if run >= need:
                w.end = (f - run + 1) * FRAME
                trimmed.append(w)
                break
    return trimmed


def _move_silent_words(words: list[Word], quiet) -> int:
    import numpy as np

    n = len(quiet)

    def silent(w: Word) -> bool:
        f0 = int(w.start / FRAME)
        seg = quiet[f0:min(n, max(f0 + 1, int(w.end / FRAME)))]
        return seg.size == 0 or seg.mean() > 0.5

    bad = [silent(w) for w in words]
    moved, i = 0, 0
    while i < len(words):
        if not bad[i]:
            i += 1
            continue
        j = i
        while j < len(words) and bad[j]:
            j += 1
        group = words[i:j]
        # Freier Gesang zwischen den korrekt liegenden Nachbarwörtern
        lo = words[i - 1].end if i > 0 else 0.0
        hi = words[j].start if j < len(words) else n * FRAME
        f0, f1 = int(np.ceil(lo / FRAME)), min(n, int(hi / FRAME))
        voiced = np.flatnonzero(~quiet[f0:f1]) + f0
        # Nur das längste zusammenhängende Gesangsstück (Lücken < SILENCE_MIN
        # zählen mit) – kurze Reste sind meist Nachhall der Nachbarwörter
        if len(voiced):
            runs = np.split(voiced, np.flatnonzero(np.diff(voiced) > SILENCE_MIN / FRAME) + 1)
            run = max(runs, key=lambda r: r[-1] - r[0])
            voiced = voiced[(voiced >= run[0]) & (voiced <= run[-1])]
        if len(voiced) >= len(group) * round(MIN_WORD / FRAME):
            # anteilig nach Wortlänge auf die Gesangs-Frames verteilen
            cum = np.cumsum([0] + [len(w.text) for w in group])
            bounds = np.round(cum / cum[-1] * len(voiced)).astype(int)
            for w, a, b in zip(group, bounds[:-1], bounds[1:]):
                w.start = voiced[a] * FRAME
                w.end = (voiced[max(a, b - 1)] + 1) * FRAME
            moved += len(group)
        i = j
    return moved
