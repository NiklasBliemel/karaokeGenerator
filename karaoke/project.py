"""Projektdatei work/<song>/project.json – die „Quelle der Wahrheit“ für einen
Song: Quelle, Lyrics und die (von Hand korrigierbaren) Wortzeiten. Die SRT wird
daraus exportiert."""

from __future__ import annotations

import json
import os
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .lyrics import parse_lyrics, read_lyrics_text
from .paths import LYRICS_DIR

PROJECT_FILE = "project.json"
LEGACY_SOURCE_FILE = ".source"      # ältere Ordner: gemerkte Quelle
VERSION = 1


@dataclass
class Word:
    text: str
    start: float
    end: float
    line_end: bool
    stanza: int = 0     # Nummer der Strophe (durch Leerzeilen getrennt)


@dataclass
class Project:
    folder: Path
    source: str | None = None
    lyrics: str = ""
    language: str | None = None
    words: list[Word] = field(default_factory=list)

    @property
    def name(self) -> str:
        return self.folder.name

    @property
    def vocals(self) -> Path:
        return self.folder / "vocals.wav"

    @property
    def instrumental(self) -> Path:
        return self.folder / "instrumental.wav"

    @property
    def srt_path(self) -> Path:
        return self.folder / f"{self.name}.srt"

    @property
    def video_path(self) -> Path:
        return self.folder / "karaoke_video.mp4"

    def source_path(self) -> str | None:
        """Quelle für fetch_media: URL, absoluter Pfad oder – bei hochgeladenen
        Dateien – ein Dateiname relativ zum Song-Ordner (bleibt beim Sync gültig)."""
        s = self.source
        if s and "://" not in s and not Path(s).expanduser().is_absolute():
            return str(self.folder / s)
        return s

    # ------------------------------------------------------------------ #
    def save(self) -> None:
        data = {
            "version": VERSION,
            "source": self.source,
            "language": self.language,
            "lyrics": self.lyrics,
            "words": [{**asdict(w), "start": round(w.start, 3), "end": round(w.end, 3)}
                      for w in self.words],
        }
        path = self.folder / PROJECT_FILE
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, path)               # nie eine halb geschriebene Datei

    @classmethod
    def load(cls, folder: Path) -> "Project":
        path = folder / PROJECT_FILE
        if not path.exists():
            return cls.import_legacy(folder)
        data = json.loads(path.read_text(encoding="utf-8"))
        return cls(folder=folder, source=data.get("source"), lyrics=data.get("lyrics", ""),
                   language=data.get("language"),
                   words=[Word(**w) for w in data.get("words", [])])

    @classmethod
    def import_legacy(cls, folder: Path) -> "Project":
        """Ältere Song-Ordner (nur SRT, .source, Lyrics in lyrics/) übernehmen."""
        srt = folder / f"{folder.name}.srt"
        if not srt.exists():
            raise SystemExit(f"Weder {PROJECT_FILE} noch {srt.name} in {folder}")
        src_file = folder / LEGACY_SOURCE_FILE
        source = src_file.read_text(encoding="utf-8").strip() if src_file.exists() else None
        base = re.sub(r"_v\d+$", "", folder.name)
        lyr_path = LYRICS_DIR / f"{base}.txt"
        lyrics = read_lyrics_text(lyr_path) if lyr_path.exists() else ""

        entries = read_srt(srt)
        tokens: list[tuple[str, bool, int]] = []
        if lyrics:
            lines, stanzas = parse_lyrics(lyrics)
            tokens = [(t, i == len(l) - 1, s) for l, s in zip(lines, stanzas)
                      for i, t in enumerate(l)]
        if len(tokens) != len(entries):     # Lyrics passen nicht: SRT allein nutzen
            tokens = [(text.rstrip("&?¶"), text[-1:] in "&?¶", 0) for _, _, text in entries]
            lyrics = lyrics or _lyrics_from_tokens(tokens)
        words = [Word(t, s, e, le, st) for (s, e, _), (t, le, st) in zip(entries, tokens)]
        proj = cls(folder=folder, source=source, lyrics=lyrics, words=words)
        proj.save()
        return proj

    def lyrics_from_words(self) -> str:
        """Lyrics-Text aus den Wörtern (Zeilen, Leerzeile zwischen Strophen)."""
        out, cur, stanza = [], [], None
        for w in self.words:
            if stanza is not None and w.stanza != stanza and not cur:
                out.append("")
            stanza = w.stanza
            cur.append(w.text)
            if w.line_end:
                out.append(" ".join(cur))
                cur = []
        if cur:
            out.append(" ".join(cur))
        return "\n".join(out) + "\n"

    # ------------------------------------------------------------------ #
    def export_srt(self, marker: str, offset: float = 0.0, fill_gaps: float = 0.3,
                   strip_punct: bool = False, out: Path | None = None) -> Path:
        """Ein SRT-Eintrag pro Wort, am Zeilenende wird der Marker angehängt."""
        out = out or self.srt_path
        ws, entries = self.words, []
        for i, w in enumerate(ws):
            start, end = w.start + offset, w.end + offset
            nxt = ws[i + 1].start + offset if i + 1 < len(ws) else None
            # Kleine Lücken zum nächsten Wort schließen (verhindert Flackern)
            if nxt is not None and fill_gaps > 0 and 0 < nxt - end <= fill_gaps:
                end = nxt
            # Keine Überlappung mit dem nächsten Wort
            if nxt is not None and nxt > start:
                end = min(end, nxt)
            text = w.text
            if strip_punct:
                text = re.sub(r"[^\w'’-]", "", text) or text
            if w.line_end:
                text += marker
            entries.append(f"{len(entries) + 1}\n{fmt(start)} --> {fmt(end)}\n{text}\n")
        out.write_text("\n".join(entries), encoding="utf-8")
        return out


def _lyrics_from_tokens(tokens) -> str:
    lines, cur = [], []
    for t, le, _ in tokens:
        cur.append(t)
        if le:
            lines.append(" ".join(cur))
            cur = []
    return "\n".join(lines + ([" ".join(cur)] if cur else []))


def fmt(t: float) -> str:
    ms = max(0, round(t * 1000))
    h, ms = divmod(ms, 3_600_000)
    m, ms = divmod(ms, 60_000)
    s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def _parse_time(s: str) -> float:
    h, m, rest = s.strip().split(":")
    sec, ms = rest.split(",")
    return int(h) * 3600 + int(m) * 60 + int(sec) + int(ms) / 1000


def read_srt(path: Path) -> list[tuple[float, float, str]]:
    out = []
    for block in path.read_text(encoding="utf-8-sig").strip().split("\n\n"):
        parts = block.strip().split("\n", 2)
        if len(parts) < 3:
            continue
        a, e = parts[1].split(" --> ")
        out.append((_parse_time(a), _parse_time(e), parts[2].strip()))
    return out
