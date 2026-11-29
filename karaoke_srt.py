#!/usr/bin/env python3
"""
karaoke_srt.py – erzeugt aus YouTube-Link (oder Video-/Audiodatei) + Lyrics ein
fertiges Karaoke-Video und eine wortgenaue SRT-Datei.

Pipeline:
  1. yt-dlp      : Video laden (oder lokale Datei nutzen)
  2. RoFormer/Demucs : Gesang vom Instrumental trennen
  3. stable-ts   : Forced Alignment – die bekannten Lyrics werden direkt an die
                   Gesangsspur angelegt (keine fehleranfällige Transkription)
  4. SRT-Export  : ein Eintrag pro Wort, am Zeilenende wird ein Marker ("?") angehängt
  5. Video       : abgedunkeltes Originalvideo + Karaoke-Text + Instrumental

Beispiel (Lyrics liegen in lyrics/keine_arbeit_ohne_lohn.txt):
  uv run karaoke_srt.py "https://youtu.be/..." keine_arbeit_ohne_lohn -l de
  uv run karaoke_srt.py "C:\\Videos\\song.mp4" keine_arbeit_ohne_lohn -l de

Ergebnis in work/keine_arbeit_ohne_lohn/ (bei erneutem Lauf …_v2, _v3, …):
  keine_arbeit_ohne_lohn.srt   Wortgenaue Untertitel
  vocals.wav                   Gesang
  instrumental.wav             Musik ohne Gesang
  karaoke_video.mp4            Fertiges Karaoke-Video – Stil: content/content.json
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
STYLE_FILE = BASE_DIR / "content" / "content.json"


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
    import torch
    from demucs.apply import apply_model
    from demucs.pretrained import get_model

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


def read_lyrics(path: Path) -> list[list[str]]:
    """Gibt eine Liste von Zeilen zurück, jede Zeile als Liste von Wörtern.
    Leere Zeilen und Abschnittsmarker wie [Chorus] werden ignoriert."""
    lines = []
    # utf-8-sig: ignoriert das BOM, das z.B. Windows-Editoren an den Anfang setzen
    for raw in path.read_text(encoding="utf-8-sig").splitlines():
        line = raw.strip()
        if not line or SECTION_RE.match(line):
            continue
        lines.append(line.split())
    if not lines:
        raise ValueError(f"Keine Lyrics in {path} gefunden")
    return lines


@dataclass
class Word:
    text: str
    start: float
    end: float
    line_end: bool


def align(vocals: Path, lines: list[list[str]], model_name: str,
          language: str | None, device: str) -> list[Word]:
    print(f"[3/5] Forced Alignment mit stable-ts / Whisper '{model_name}' …")
    import stable_whisper

    text = "\n".join(" ".join(l) for l in lines)
    model = stable_whisper.load_model(model_name, device=device)
    audio = load_audio(vocals, 16000, mono=True)
    result = model.align(audio, text, language=language, original_split=True)

    # Aligned words → Zeichenpositionen, dann zurück auf die Original-Wörter
    # abbilden. So ist egal, wie stable-ts Wörter intern zerlegt hat.
    char_times: list[tuple[float, float]] = []
    for seg in result.segments:
        for w in seg.words:
            chars = re.sub(r"\s+", "", w.word)
            char_times.extend([(w.start, w.end)] * len(chars))

    expected = sum(len(w) for l in lines for w in l)
    if len(char_times) != expected:
        print(f"  Warnung: Zeichenanzahl weicht ab ({len(char_times)} vs. "
              f"{expected}); Timing kann am Ende ungenau sein.", file=sys.stderr)

    words: list[Word] = []
    pos = 0
    last = (0.0, 0.0)
    for line in lines:
        for i, tok in enumerate(line):
            span = char_times[pos:pos + len(tok)] or [last]
            pos += len(tok)
            start, end = span[0][0], span[-1][1]
            last = (end, end)
            words.append(Word(tok, start, max(end, start + 0.05),
                              line_end=(i == len(line) - 1)))
    return words


# --------------------------------------------------------------------------- #
# 4. SRT schreiben
# --------------------------------------------------------------------------- #
def fmt(t: float) -> str:
    ms = max(0, round(t * 1000))
    h, ms = divmod(ms, 3_600_000)
    m, ms = divmod(ms, 60_000)
    s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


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
    p.add_argument("source", help="YouTube-URL oder lokale Audio-/Videodatei")
    p.add_argument("lyrics", help="Lyrics-Datei (Pfad) oder nur der Name aus dem lyrics-Ordner")
    p.add_argument("-o", "--output", type=Path,
                   help="Ziel-SRT (Standard: work/<name>/<name>.srt)")
    p.add_argument("-l", "--language", help="Sprachcode, z.B. de oder en (Standard: automatisch)")
    p.add_argument("-m", "--model", default="medium",
                   help="Whisper-Modell: tiny/base/small/medium/large-v3 (Standard: medium)")
    p.add_argument("--marker", default="?", help='Zeilenende-Marker (Standard: "?")')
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
                   help="Stil-Datei für das Video (Standard: content/content.json)")
    p.add_argument("--reuse", action="store_true",
                   help="Neuesten vorhandenen Ordner wiederverwenden statt _vN anzulegen "
                        "(überspringt die Trennung, z.B. für neuen Stil oder --offset)")
    p.add_argument("--workdir", type=Path, default=BASE_DIR / "work",
                   help="Basisordner für die Ausgabe (Standard: work/ neben dem Skript)")
    args = p.parse_args()

    lyrics = resolve_lyrics(args.lyrics)
    lines = read_lyrics(lyrics)
    workdir = pick_workdir(args.workdir, lyrics.stem, args.reuse)
    workdir.mkdir(parents=True, exist_ok=True)
    print(f"Ordner: {workdir}")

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
        words = align(vocals, lines, args.model, args.language, args.device)
        out = args.output or workdir / f"{workdir.name}.srt"
        write_srt(words, out, args.marker, args.offset, args.fill_gaps, args.strip_punct)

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
    print(f"Fertig: {len(words)} Wörter in {len(lines)} Zeilen → {workdir}")


if __name__ == "__main__":
    main()
