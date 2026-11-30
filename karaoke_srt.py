#!/usr/bin/env python3
"""
karaoke_srt.py – erzeugt aus YouTube-Link (oder Video-/Audiodatei) + Lyrics ein
fertiges Karaoke-Video und eine wortgenaue SRT-Datei.

Pipeline:
  1. yt-dlp      : Video laden (oder lokale Datei nutzen)
  2. RoFormer/Demucs : Gesang vom Instrumental trennen
  3. stable-ts   : Forced Alignment – die bekannten Lyrics werden direkt an die
                   Gesangsspur angelegt (keine fehleranfällige Transkription)
  4. SRT-Export  : ein Eintrag pro Wort, am Zeilenende wird ein Marker (Standard "&") angehängt
  5. Video       : abgedunkeltes Originalvideo + Karaoke-Text + Instrumental

Beispiel (Lyrics liegen in lyrics/keine_arbeit_ohne_lohn.txt):
  uv run karaoke_srt.py "https://youtu.be/..." keine_arbeit_ohne_lohn -l de
  uv run karaoke_srt.py "C:\\Videos\\song.mp4" keine_arbeit_ohne_lohn -l de

Ergebnis in work/keine_arbeit_ohne_lohn/ (bei erneutem Lauf …_v2, _v3, …):
  keine_arbeit_ohne_lohn.srt   Wortgenaue Untertitel
  vocals.wav                   Gesang
  instrumental.wav             Musik ohne Gesang
  karaoke_video.mp4            Fertiges Karaoke-Video – Stil: config/config.json
"""

from __future__ import annotations

import argparse
import re
import shutil
import subprocess
import tempfile
import sys
from dataclasses import dataclass
from pathlib import Path

SAMPLE_RATE = 44100
BASE_DIR = Path(__file__).resolve().parent
LYRICS_DIR = BASE_DIR / "lyrics"
STYLE_FILE = BASE_DIR / "config" / "config.json"
DEFAULT_END_OF_LINE = "&"   # Zeilenende-Marker in der SRT, falls config.json keinen nennt
SOURCE_FILE = ".source"     # gemerkte Quelle (URL/Pfad) im Ergebnisordner


# --------------------------------------------------------------------------- #
# 1. Audio beschaffen
# --------------------------------------------------------------------------- #
def fetch_media(source: str, tmp: Path) -> Path:
    """Gibt die Quelldatei zurück: eine lokale Video-/Audiodatei direkt, eine
    YouTube-URL wird per yt-dlp als MP4 in den temporären Ordner geladen."""
    local = Path(source).expanduser()
    if local.is_file():
        print(f"[1/5] Nutze lokale Datei {local.name}")
        return local.resolve()
    media = tmp / "video.mp4"
    print("[1/5] Lade Video mit yt-dlp …")
    subprocess.run(
        [sys.executable, "-m", "yt_dlp", "--no-playlist", "--quiet", "--progress",
         "-f", "bv*+ba/b", "-S", "vcodec:h264,ext:mp4:m4a",
         "--merge-output-format", "mp4", "-o", str(media), source],
        check=True,
    )
    if not media.exists():
        raise RuntimeError("yt-dlp hat kein Video erzeugt – URL prüfen")
    return media


def extract_audio(media: Path, tmp: Path) -> Path:
    out = tmp / "audio.wav"
    subprocess.run(
        ["ffmpeg", "-y", "-loglevel", "error", "-i", str(media), "-vn",
         "-ac", "2", "-ar", str(SAMPLE_RATE), str(out)],
        check=True,
    )
    return out


def load_audio(path: Path, sr: int, mono: bool):
    """Lädt Audio über ffmpeg als float32-Array (vermeidet torchaudio-IO-Probleme)."""
    import numpy as np

    ch = 1 if mono else 2
    raw = subprocess.run(
        ["ffmpeg", "-loglevel", "error", "-i", str(path), "-f", "f32le",
         "-ac", str(ch), "-ar", str(sr), "-"],
        check=True, capture_output=True,
    ).stdout
    # bytearray → beschreibbares Array (PyTorch warnt sonst bei read-only Daten)
    data = np.frombuffer(bytearray(raw), dtype=np.float32)
    return data if mono else data.reshape(-1, 2).T  # (channels, samples)


# --------------------------------------------------------------------------- #
# 2. Gesang separieren
# --------------------------------------------------------------------------- #
ROFORMER_MODEL = "model_bs_roformer_ep_317_sdr_12.9755.ckpt"


def separate_vocals(audio: Path, workdir: Path, device: str, method: str) -> Path:
    """Schreibt vocals.wav (Gesang) und instrumental.wav (Musik ohne Gesang)."""
    out = workdir / "vocals.wav"
    if out.exists() and (workdir / "instrumental.wav").exists():
        print("[2/5] Gesang/Instrumental bereits vorhanden – Separation übersprungen")
        return out
    if method == "roformer":
        _separate_roformer(audio, workdir)
    else:
        _separate_demucs(audio, workdir, device)
    # Trennmodell vor dem Laden von Whisper aus RAM/VRAM entfernen
    import gc
    import torch
    gc.collect()
    if torch.cuda.is_available():
        torch.cuda.empty_cache()
    return out


def _separate_roformer(audio: Path, workdir: Path) -> None:
    """BS-RoFormer: deutlich sauberere Trennung als Demucs, braucht aber eine GPU,
    um schnell zu sein (CPU: >10 Min. pro Song)."""
    print("[2/5] Trenne Gesang mit BS-RoFormer …")
    from audio_separator.separator import Separator

    sep = Separator(output_dir=str(workdir), output_format="WAV",
                    model_file_dir=str(BASE_DIR / "models"))
    sep.load_model(ROFORMER_MODEL)
    sep.separate(str(audio), custom_output_names={
        "Vocals": "vocals", "Instrumental": "instrumental"})


def _separate_demucs(audio: Path, workdir: Path, device: str) -> None:
    print("[2/5] Trenne Gesang mit Demucs (htdemucs) …")
    import numpy as np
    import soundfile as sf
    import types

    import torch
    import tqdm
    import demucs.apply
    from demucs.apply import apply_model
    from demucs.pretrained import get_model

    # Demucs erzwingt einen 120 Zeichen breiten Ladebalken. In schmaleren
    # Terminals bricht er um und jede Aktualisierung landet in einer neuen
    # Zeile – stattdessen an die tatsächliche Fensterbreite anpassen.
    class _FitBar(tqdm.tqdm):
        def __init__(self, *a, **kw):
            kw.pop("ncols", None)
            super().__init__(*a, dynamic_ncols=True, **kw)

    demucs.apply.tqdm = types.SimpleNamespace(tqdm=_FitBar)

    model = get_model("htdemucs")
    model.eval()
    mix = load_audio(audio, model.samplerate, mono=False)
    wav = torch.from_numpy(mix.copy())
    ref = wav.mean(0)
    wav = (wav - ref.mean()) / (ref.std() + 1e-8)
    with torch.no_grad():
        sources = apply_model(model, wav[None], device=device, split=True,
                              overlap=0.25, progress=True)[0]
    sources = sources * (ref.std() + 1e-8) + ref.mean()
    vocals = sources[model.sources.index("vocals")].cpu().numpy()
    # Instrumental = Original − Gesang: alles, was nicht als Gesang erkannt
    # wurde, bleibt erhalten (nichts von der Musik geht zusätzlich verloren).
    instrumental = mix - vocals
    sf.write(workdir / "vocals.wav", np.ascontiguousarray(vocals.T), model.samplerate)
    sf.write(workdir / "instrumental.wav", np.ascontiguousarray(instrumental.T),
             model.samplerate)


# --------------------------------------------------------------------------- #
# 3. Lyrics + Forced Alignment
# --------------------------------------------------------------------------- #
SECTION_RE = re.compile(r"^\s*[\[(].*[\])]\s*$")  # z.B. [Chorus], (Refrain)


def read_lyrics(path: Path) -> tuple[list[list[str]], list[int]]:
    """Gibt die Zeilen (je eine Liste von Wörtern) und zu jeder Zeile die Nummer
    ihrer Strophe zurück. Leerzeilen und Abschnittsmarker wie [Chorus] trennen
    Strophen und werden selbst nicht gesungen."""
    lines, stanzas = [], []
    stanza, new_stanza = 0, False
    # utf-8-sig: ignoriert das BOM, das z.B. Windows-Editoren an den Anfang setzen
    for raw in path.read_text(encoding="utf-8-sig").splitlines():
        line = raw.strip()
        if not line or SECTION_RE.match(line):
            new_stanza = bool(lines)
            continue
        if new_stanza:
            stanza += 1
            new_stanza = False
        lines.append(line.split())
        stanzas.append(stanza)
    if not lines:
        raise ValueError(f"Keine Lyrics in {path} gefunden")
    return lines, stanzas


@dataclass
class Word:
    text: str
    start: float
    end: float
    line_end: bool
    stanza: int = 0     # Nummer der Strophe (durch Leerzeilen getrennt)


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


def _realign_collapsed(model, audio, sr: int, tokens: list[str],
                       times: list[tuple[float, float]], language) -> int:
    """Whisper schiebt manchmal mehrere Wörter auf denselben Zeitpunkt (typisch:
    eine wiederholte Zeile). Der richtige Gesang liegt dann zwischen dem Wort
    davor und dem Wort danach – je nach Fall vor oder hinter dem Zeitpunkt.
    Die Gruppe wird deshalb samt Vorgänger- und Folgewort (die meist die Zeit
    der Gruppe abbekommen haben) nur auf diesem Abschnitt neu ausgerichtet."""
    fixed, i, n = 0, 0, len(tokens)
    while i < n:
        j = i
        while j < n and times[j][1] - times[j][0] < COLLAPSED:
            j += 1
        if j - i < 2:
            i = max(j, i + 1)
            continue
        g0, g1 = max(0, i - 1), min(n, j + 1)  # + Vorgänger- und Folgewort
        t0 = times[g0][0] if g0 < i else 0.0
        t1 = times[g1][0] if g1 < n else len(audio) / sr
        if t1 - t0 >= 0.5:
            res = model.align(audio[int(t0 * sr):int(t1 * sr)],
                              " ".join(tokens[g0:g1]), language=language)
            new = _word_times(res, tokens[g0:g1])
            still = sum(e - s < COLLAPSED for s, e in new)
            if still < j - i:
                times[g0:g1] = [(s + t0, e + t0) for s, e in new]
                fixed += j - i - still
        i = g1
    return fixed


def align(vocals: Path, lines: list[list[str]], stanzas: list[int], model_name: str,
          language: str | None, device: str) -> list[Word]:
    print(f"[3/5] Forced Alignment mit stable-ts / Whisper '{model_name}' …")
    import stable_whisper

    sr = 16000
    text = "\n".join(" ".join(l) for l in lines)
    model = stable_whisper.load_model(model_name, device=device)
    audio = load_audio(vocals, sr, mono=True)
    result = model.align(audio, text, language=language, original_split=True)

    tokens = [tok for line in lines for tok in line]
    times = _word_times(result, tokens)
    fixed = _realign_collapsed(model, audio, sr, tokens, times, language)
    if fixed:
        print(f"  {fixed} zusammengefallene Wörter neu ausgerichtet")

    words: list[Word] = []
    it = iter(times)
    for line, stanza in zip(lines, stanzas):
        for i, tok in enumerate(line):
            start, end = next(it)
            words.append(Word(tok, start, max(end, start + 0.05),
                              line_end=(i == len(line) - 1), stanza=stanza))
    return words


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
    return rejoined, moved, len(trimmed)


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


# --------------------------------------------------------------------------- #
# 4. SRT schreiben
# --------------------------------------------------------------------------- #
def fmt(t: float) -> str:
    ms = max(0, round(t * 1000))
    h, ms = divmod(ms, 3_600_000)
    m, ms = divmod(ms, 60_000)
    s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def end_of_line(config: Path) -> str:
    """Zeilenende-Marker aus config.json ("end_of_line"), sonst Standard."""
    import json

    try:
        cfg = json.loads(config.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return DEFAULT_END_OF_LINE
    return str(cfg.get("end_of_line", DEFAULT_END_OF_LINE))


def write_srt(words: list[Word], out: Path, marker: str, offset: float,
              fill_gaps: float, strip_punct: bool = False) -> None:
    print(f"[4/5] Schreibe {out}")
    entries = []
    for i, w in enumerate(words):
        start, end = w.start + offset, w.end + offset
        # Kleine Lücken zum nächsten Wort schließen (verhindert Flackern)
        if fill_gaps > 0 and i + 1 < len(words):
            nxt = words[i + 1].start + offset
            if 0 < nxt - end <= fill_gaps:
                end = nxt
        # Keine Überlappung mit dem nächsten Wort
        if i + 1 < len(words) and words[i + 1].start + offset > start:
            end = min(end, words[i + 1].start + offset)
        text = w.text
        if strip_punct:
            text = re.sub(r"[^\w'’-]", "", text) or text
        if w.line_end:
            text += marker
        entries.append(f"{len(entries) + 1}\n{fmt(start)} --> {fmt(end)}\n{text}\n")
    out.write_text("\n".join(entries), encoding="utf-8")


# --------------------------------------------------------------------------- #
# Pfade
# --------------------------------------------------------------------------- #
def resolve_lyrics(arg: str) -> Path:
    """Akzeptiert einen echten Pfad oder nur einen Namen (mit/ohne .txt),
    der dann im lyrics-Ordner neben diesem Skript gesucht wird."""
    candidates = [Path(arg).expanduser()]
    for name in (arg, f"{arg}.txt"):
        candidates.append(LYRICS_DIR / name)
    for c in candidates:
        if c.is_file():
            return c
    raise SystemExit(f"Lyrics-Datei nicht gefunden: {arg} (gesucht auch in {LYRICS_DIR})")


def pick_workdir(base: Path, name: str, reuse: bool) -> Path:
    """work/<name>, bei Dopplung work/<name>_v2, _v3, … – mit reuse die neueste."""
    versions = [base / name] + [base / f"{name}_v{i}" for i in range(2, 1000)]
    existing = [v for v in versions if v.exists()]
    if reuse and existing:
        return existing[-1]
    return versions[len(existing)] if existing else versions[0]


# --------------------------------------------------------------------------- #
def main() -> None:
    # Windows-Konsolen nutzen teils cp1252 – Umlaute/Pfeile sicher ausgeben
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")

    p = argparse.ArgumentParser(description="Wortgenaue Karaoke-SRT aus YouTube-Link + Lyrics")
    p.add_argument("source", help="YouTube-URL oder lokale Audio-/Videodatei "
                   "(mit --reuse weglassbar: die gemerkte Quelle wird verwendet)")
    p.add_argument("lyrics", nargs="?",
                   help="Lyrics-Datei (Pfad) oder nur der Name aus dem lyrics-Ordner")
    p.add_argument("-o", "--output", type=Path,
                   help="Ziel-SRT (Standard: work/<name>/<name>.srt)")
    p.add_argument("-l", "--language", help="Sprachcode, z.B. de oder en (Standard: automatisch)")
    p.add_argument("-m", "--model", default="medium",
                   help="Whisper-Modell: tiny/base/small/medium/large-v3 (Standard: medium)")
    p.add_argument("--marker", default=None,
                   help='Zeilenende-Marker in der SRT (Standard: "end_of_line" aus '
                        f'config/config.json, sonst "{DEFAULT_END_OF_LINE}")')
    p.add_argument("--offset", type=float, default=0.0, help="Globale Zeitverschiebung in Sekunden")
    p.add_argument("--fill-gaps", type=float, default=0.3,
                   help="Lücken bis zu X s zwischen Wörtern schließen (0 = aus)")
    p.add_argument("--strip-punct", action="store_true",
                   help="Satzzeichen aus den Wörtern entfernen (star, → star)")
    p.add_argument("--no-separate", action="store_true", help="Gesangstrennung überspringen")
    p.add_argument("--separator", choices=["auto", "roformer", "demucs"], default="auto",
                   help="Trennverfahren: roformer (beste Qualität, GPU empfohlen), "
                        "demucs (schneller auf CPU). Standard auto: GPU → roformer, sonst demucs")
    p.add_argument("--device", default="auto",
                   help="auto / cpu / cuda (Standard: auto = NVIDIA-GPU falls vorhanden, sonst CPU)")
    p.add_argument("--no-video", action="store_true",
                   help="Kein karaoke_video.mp4 rendern")
    p.add_argument("--style", type=Path, default=STYLE_FILE,
                   help="Konfigurationsdatei (Standard: config/config.json)")
    p.add_argument("--reuse", action="store_true",
                   help="Neuesten vorhandenen Ordner wiederverwenden statt _vN anzulegen "
                        "(überspringt die Trennung, z.B. für neuen Stil oder --offset)")
    p.add_argument("--workdir", type=Path, default=BASE_DIR / "work",
                   help="Basisordner für die Ausgabe (Standard: work/ neben dem Skript)")
    args = p.parse_args()
    if args.lyrics is None:          # nur ein Argument: das sind die Lyrics
        args.source, args.lyrics = None, args.source
        if not args.reuse:
            p.error("ohne Quelle (YouTube-Link oder Datei) geht es nur mit --reuse")

    lyrics = resolve_lyrics(args.lyrics)
    lines, stanzas = read_lyrics(lyrics)
    workdir = pick_workdir(args.workdir, lyrics.stem, args.reuse)
    workdir.mkdir(parents=True, exist_ok=True)
    print(f"Ordner: {workdir}")

    # Quelle im Ergebnisordner merken (versteckte Datei .source), damit
    # --reuse später ohne Link bzw. Pfad funktioniert
    source_file = workdir / SOURCE_FILE
    if args.source is None:
        if not source_file.exists():
            raise SystemExit("Keine Quelle angegeben und keine gemerkte Quelle in "
                             f"{workdir} – bitte YouTube-Link oder Datei angeben.")
        args.source = source_file.read_text(encoding="utf-8").strip()
        print(f"Quelle (gemerkt): {args.source}")
    else:
        local = Path(args.source).expanduser()
        if local.is_file():
            args.source = str(local.resolve())
        source_file.write_text(args.source + "\n", encoding="utf-8")

    if args.device == "auto":
        import torch
        args.device = "cuda" if torch.cuda.is_available() else "cpu"
    if args.device == "cuda":
        import torch
        print(f"Gerät: GPU ({torch.cuda.get_device_name(0)})")
    else:
        print(f"Gerät: {args.device}")
    if args.separator == "auto":
        args.separator = "roformer" if args.device == "cuda" else "demucs"

    # Download + Original-Audio sind nur Zwischenschritte → temporärer Ordner,
    # der am Ende gelöscht wird. Im Ergebnisordner bleiben SRT, WAVs und Video.
    tmp = Path(tempfile.mkdtemp(prefix="_tmp_", dir=workdir))
    try:
        media = fetch_media(args.source, tmp)
        if args.no_separate:
            vocals = extract_audio(media, tmp)
        elif (workdir / "vocals.wav").exists() and (workdir / "instrumental.wav").exists():
            print("[2/5] Gesang/Instrumental bereits vorhanden – Separation übersprungen")
            vocals = workdir / "vocals.wav"
        else:
            vocals = separate_vocals(extract_audio(media, tmp), workdir,
                                     args.device, args.separator)
        words = align(vocals, lines, stanzas, args.model, args.language, args.device)
        if not args.no_separate:  # im vollen Mix gibt es keine Gesangspausen
            rejoined, moved, trimmed = fit_to_vocals(words, vocals)
            print(f"  Korrektur anhand der Gesangsspur: {rejoined} abgerutschte Wörter "
                  f"zurückgeholt, {moved} Wörter aus Pausen verschoben, "
                  f"{trimmed} Wortenden gekürzt")
        out = args.output or workdir / f"{workdir.name}.srt"
        marker = args.marker if args.marker is not None else end_of_line(args.style)
        write_srt(words, out, marker, args.offset, args.fill_gaps, args.strip_punct)

        if not args.no_video:
            import dataclasses
            from karaoke_overlay import render_video
            shifted = [dataclasses.replace(w, start=w.start + args.offset,
                                           end=w.end + args.offset) for w in words]
            instrumental = workdir / "instrumental.wav"
            render_video(shifted, workdir / "karaoke_video.mp4", args.style, media,
                         instrumental if instrumental.exists() else None,
                         use_gpu=args.device == "cuda")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print(f"Fertig: {len(words)} Wörter in {len(lines)} Zeilen, "
          f"{stanzas[-1] + 1} Strophen → {workdir}")


if __name__ == "__main__":
    main()
