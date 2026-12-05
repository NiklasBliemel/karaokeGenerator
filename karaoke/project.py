"""Projektdatei work/<song>/project.json – die „Quelle der Wahrheit“ für einen
Song: Quelle, Lyrics und die (von Hand korrigierbaren) Wortzeiten. Die SRT wird
daraus exportiert.

Daneben metadata.json: Titel, Interpret und weitere Angaben zum Song."""

from __future__ import annotations

import json
import os
import re
import shutil
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path

from .lyrics import parse_lyrics, read_lyrics_text
from .paths import LYRICS_DIR

PROJECT_FILE = "project.json"
META_FILE = "metadata.json"
# Angaben, die der Nutzer eingibt/ändern kann
META_USER_FIELDS = ("title", "artist", "album", "year")
BACKGROUND_EXTS = (".jpg", ".jpeg", ".png", ".webp", ".bmp")   # Hintergrundbild
LEGACY_SOURCE_FILE = ".source"      # ältere Ordner: gemerkte Quelle
VERSION = 1


@dataclass
class Word:
    text: str
    start: float
    end: float
    line_end: bool
    stanza: int = 0     # Nummer der Strophe (durch Leerzeilen getrennt)
    backing: str = ""   # nur am letzten Wort einer Zeile: Hintergrundgesang dazu


@dataclass
class Project:
    folder: Path
    source: str | None = None
    lyrics: str = ""
    language: str | None = None
    words: list[Word] = field(default_factory=list)
    meta: dict = field(default_factory=dict)     # Inhalt von metadata.json
    # Bereiche „rein instrumental“ [(Start, Ende)]: was die Gesangsspur dort
    # enthält (Summen, Begleitstimmen …), gehört beim Rendern zur Musik
    instrumental_ranges: list = field(default_factory=list)

    @property
    def name(self) -> str:
        return self.folder.name

    @property
    def title(self) -> str:
        return self.meta.get("title") or default_title(self.folder.name)

    @property
    def artist(self) -> str:
        return self.meta.get("artist") or ""

    @property
    def display_name(self) -> str:
        """„Interpret - Titel“ – z.B. als Dateiname für den Download."""
        return f"{self.artist} - {self.title}" if self.artist else self.title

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

    @property
    def background(self) -> Path | None:
        """Hintergrundbild background.<ext> im Song-Ordner (ersetzt beim Rendern
        das Video) – oder None."""
        return find_background(self.folder)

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
            "words": [{**{k: v for k, v in asdict(w).items() if k != "backing" or v},
                       "start": round(w.start, 3), "end": round(w.end, 3)}
                      for w in self.words],
        }
        if self.instrumental_ranges:
            data["instrumental_ranges"] = [[round(a, 3), round(b, 3)]
                                           for a, b in self.instrumental_ranges]
        _write_json(self.folder / PROJECT_FILE, data, indent=1)
        self.save_meta()

    def save_meta(self) -> None:
        """Schreibt metadata.json: Nutzerangaben + aktuelle Kennzahlen des Songs."""
        now = datetime.now().astimezone().isoformat(timespec="seconds")
        m = self.meta
        lines = sum(w.line_end for w in self.words)
        if not m.get("duration") and self.vocals.exists():
            try:
                import soundfile
                m["duration"] = round(soundfile.info(str(self.vocals)).duration, 2)
            except Exception:
                pass
        video = self.video_path
        data = {
            "title": self.title,
            "artist": self.artist,
            "album": m.get("album") or "",
            "year": m.get("year") or "",
            "language": self.language,
            "duration": round(m["duration"], 2) if m.get("duration") else None,
            "source": self.source,
            "source_title": m.get("source_title"),
            "channel": m.get("channel"),
            "lines": lines,
            "words": len(self.words),
            "stanzas": len({w.stanza for w in self.words}),
            "alignment": m.get("alignment"),
            "background": bg.name if (bg := self.background) else None,
            "video": {"file": video.name, "rendered": m.get("video_rendered")}
                     if video.exists() else None,
            "created": m.get("created") or now,
            "updated": now,
        }
        self.meta.update({k: v for k, v in data.items() if k not in ("video",)})
        _write_json(self.folder / META_FILE, data, indent=2)

    @classmethod
    def load(cls, folder: Path) -> "Project":
        path = folder / PROJECT_FILE
        if not path.exists():
            return cls.import_legacy(folder)
        data = json.loads(path.read_text(encoding="utf-8"))
        return cls(folder=folder, source=data.get("source"), lyrics=data.get("lyrics", ""),
                   language=data.get("language"),
                   words=[Word(**w) for w in data.get("words", [])],
                   meta=read_meta(folder),
                   instrumental_ranges=clean_ranges(data.get("instrumental_ranges") or []))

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
        proj = cls(folder=folder, source=source, lyrics=lyrics, words=words,
                   meta=read_meta(folder))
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
                out.append(" ".join(cur) + (f" ({w.backing})" if w.backing else ""))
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


def _write_json(path: Path, data, indent: int) -> None:
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=indent), encoding="utf-8")
    os.replace(tmp, path)                   # nie eine halb geschriebene Datei


def read_meta(folder: Path) -> dict:
    try:
        data = json.loads((folder / META_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    video = data.pop("video", None) or {}
    if video.get("rendered"):
        data["video_rendered"] = video["rendered"]
    return data


def clean_ranges(ranges) -> list[tuple[float, float]]:
    """Sortiert, verwirft leere und verschmilzt überlappende Bereiche."""
    out: list[list[float]] = []
    for a, b in sorted((float(a), float(b)) for a, b in ranges):
        a = max(0.0, a)
        if b - a < 0.05:
            continue
        if out and a <= out[-1][1]:
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b])
    return [(a, b) for a, b in out]


def find_background(folder: Path) -> Path | None:
    return next((f for f in sorted(folder.glob("background.*"))
                 if f.suffix.lower() in BACKGROUND_EXTS), None)


def set_background(folder: Path, image: Path | None, *, move: bool = False) -> Path | None:
    """Setzt (oder mit image=None: entfernt) das Hintergrundbild des Songs."""
    if image is not None and image.suffix.lower() not in BACKGROUND_EXTS:
        raise ValueError(f"Hintergrundbild: nur {', '.join(BACKGROUND_EXTS)} möglich")
    for old in folder.glob("background.*"):
        if old.suffix.lower() in BACKGROUND_EXTS:
            old.unlink()
    if image is None:
        return None
    dest = folder / f"background{image.suffix.lower()}"
    if move:
        shutil.move(str(image), dest)
    else:
        shutil.copyfile(image, dest)
    return dest


def default_title(folder_name: str) -> str:
    """Titel aus dem Ordnernamen raten: der_pfahl_v2 → Der pfahl."""
    t = re.sub(r"_v\d+$", "", folder_name).replace("_", " ").strip()
    return t[:1].upper() + t[1:]
