"""Lyrics einlesen: Zeilen, Wörter und Strophen."""

from __future__ import annotations

import re
from pathlib import Path

from .paths import LYRICS_DIR

SECTION_RE = re.compile(r"^\s*[\[(].*[\])]\s*$")  # z.B. [Chorus], (Refrain)


def parse_lyrics(text: str) -> tuple[list[list[str]], list[int]]:
    """Gibt die Zeilen (je eine Liste von Wörtern) und zu jeder Zeile die Nummer
    ihrer Strophe zurück. Leerzeilen und Abschnittsmarker wie [Chorus] trennen
    Strophen und werden selbst nicht gesungen."""
    lines, stanzas = [], []
    stanza, new_stanza = 0, False
    for raw in text.lstrip("﻿").splitlines():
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
        raise ValueError("Keine Lyrics gefunden")
    return lines, stanzas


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
