"""Lyrics einlesen: Zeilen, Wörter und Strophen."""

from __future__ import annotations

import re
from pathlib import Path

from .paths import LYRICS_DIR

# Abschnittsmarker: [Strophe 1], [Refrain], [Instrumental] … (eckige Klammern
# immer; runde nur mit typischem Abschnittswort – „(Unser Lager)“ wird gesungen)
SECTION_WORDS = (r"refrain|chorus|hook|strophe|vers|verse|bridge|intro|outro|"
                 r"pre-?chorus|post-?chorus|instrumental|instr\.?|solo|zwischenspiel|"
                 r"interlude|break|pause|wiederholung|repeat|\d+\s*x|x\s*\d+")
BRACKET_RE = re.compile(r"^\s*\[[^\]]*\]\s*$")
PAREN_RE = re.compile(rf"^\s*\(\s*(?:{SECTION_WORDS})\b[^)]*\)\s*$", re.IGNORECASE)
# Marker, nach denen eine längere Pause ohne Gesang kommt
BREAK_RE = re.compile(r"instrument|instr\b|solo|zwischenspiel|interlude|break|pause",
                      re.IGNORECASE)
# Reste beim Kopieren von Genius: „12 ContributorsTitel Lyrics“, „…Embed“
JUNK_RE = re.compile(r"^\d*\s*Contributors?\b.*Lyrics$|^You might also like$", re.IGNORECASE)

# Genius & Co. streuen kyrillische/griechische Doppelgänger lateinischer
# Buchstaben ein (Kopierschutz) – für Whisper sind das fremde Zeichen
_HOMOGLYPHS = str.maketrans(
    "АВЕКМНОРСТХаеорсухіјѕԁԛԝΑΒΕΖΗΙΚΜΝΟΡΤΥΧον",
    "ABEKMHOPCTXaeopcyxijsdqwABEZHIKMNOPTYXov")
_INVISIBLE_RE = re.compile("[\u200b-\u200f\u2060\ufeff\u00ad]")


def is_section(line: str) -> bool:
    return bool(BRACKET_RE.match(line) or PAREN_RE.match(line))


def clean_lyrics(text: str) -> str:
    """Unsichtbare Zeichen entfernen, Doppelgänger-Buchstaben in lateinischen
    Wörtern ersetzen, Genius-Reste („…Embed“, Kopfzeile) wegnehmen."""
    out = []
    for line in _INVISIBLE_RE.sub("", text).splitlines():
        words = []
        for w in line.split(" "):
            if re.search(r"[A-Za-zÄÖÜäöüß]", w):          # lateinisches Wort
                w = w.translate(_HOMOGLYPHS)
            words.append(w)
        line = " ".join(words)
        if JUNK_RE.match(line.strip()):
            continue
        out.append(re.sub(r"\d*Embed$", "", line.rstrip()))
    return "\n".join(out)


def parse_lyrics(text: str) -> tuple[list[list[str]], list[int]]:
    """Gibt die Zeilen (je eine Liste von Wörtern) und zu jeder Zeile die Nummer
    ihrer Strophe zurück. Leerzeilen und Abschnittsmarker wie [Chorus] trennen
    Strophen und werden selbst nicht gesungen."""
    lines, stanzas, _ = parse_lyrics_ex(text)
    return lines, stanzas


BACKING_RE = re.compile(r"\(([^()]*)\)")


def split_backing(line: str) -> tuple[str, str]:
    """Hintergrundgesang steht in runden Klammern in der Zeile, zu der er
    gesungen wird: „Wir sind die Moorsoldaten (Moorsoldaten)“ → Hauptzeile und
    „Moorsoldaten“. Besteht die ganze Zeile aus Klammern, wird sie normal
    gesungen (z.B. „(Unser Edelweißpiratenlager)“)."""
    main = BACKING_RE.sub(" ", line)
    if not main.strip():
        return line, ""
    backing = " / ".join(g.strip() for g in BACKING_RE.findall(line) if g.strip())
    return " ".join(main.split()), backing


def parse_lyrics_ex(text: str) -> tuple[list[list[str]], list[int], set[int]]:
    """Wie parse_lyrics, zusätzlich die Strophen, vor denen ein Marker wie
    [Instrumental] oder [Solo] steht (dort kommt eine längere Gesangspause)."""
    lines, stanzas, breaks, _ = parse_lyrics_full(text)
    return lines, stanzas, breaks


def parse_lyrics_full(text: str) -> tuple[list[list[str]], list[int], set[int], list[str]]:
    """Wie parse_lyrics_ex, zusätzlich je Zeile ihr Hintergrundgesang (Text in
    runden Klammern, sonst ""). Er wird nicht ausgerichtet, sondern im Video
    klein unter der Zeile angezeigt."""
    lines, stanzas, breaks, backing = [], [], set(), []
    stanza, new_stanza, brk = 0, False, False
    for raw in clean_lyrics(text.lstrip("\ufeff")).splitlines():
        line = raw.strip()
        if not line or is_section(line):
            new_stanza = bool(lines)
            brk = brk or bool(lines and line and BREAK_RE.search(line))
            continue
        if new_stanza:
            stanza += 1
            new_stanza = False
            if brk:
                breaks.add(stanza)
        brk = False
        main, back = split_backing(line)
        lines.append(main.split())
        stanzas.append(stanza)
        backing.append(back)
    if not lines:
        raise ValueError("Keine Lyrics gefunden")
    return lines, stanzas, breaks, backing


def read_lyrics_text(path: Path) -> str:
    # utf-8-sig: ignoriert das BOM, das z.B. Windows-Editoren an den Anfang setzen
    return path.read_text(encoding="utf-8-sig")


def resolve_lyrics(arg: str) -> Path:
    """Akzeptiert einen echten Pfad oder nur einen Namen (mit/ohne .txt),
    der dann im lyrics-Ordner gesucht wird."""
    candidates = [Path(arg).expanduser(), LYRICS_DIR / arg, LYRICS_DIR / f"{arg}.txt"]
    for c in candidates:
        if c.is_file():
            return c
    raise SystemExit(f"Lyrics-Datei nicht gefunden: {arg} (gesucht auch in {LYRICS_DIR})")
