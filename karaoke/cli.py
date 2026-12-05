"""Befehle im Terminal:

  prepare  QUELLE LYRICS   Download, Gesangstrennung, Ausrichtung → project.json + SRT
  render   SONG            Karaoke-Video aus der Projektdatei rendern
  run      QUELLE LYRICS   beides nacheinander (wie früher karaoke_srt.py)

QUELLE: YouTube-Link oder Video-/Audiodatei. LYRICS: Pfad oder Name aus lyrics/.
SONG: Ordnername in work/ (z.B. der_pfahl) oder Pfad zum Ordner.
"""

from __future__ import annotations

import argparse
import dataclasses
from datetime import datetime
import shutil
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path

from .paths import CONFIG_FILE, WORK_DIR, end_of_line, find_project_dir, pick_workdir
from .project import LEGACY_SOURCE_FILE, PROJECT_FILE, Project


@contextmanager
def temp_dir(folder: Path):
    """Download und Original-Audio sind nur Zwischenschritte → temporärer
    Ordner, der am Ende (auch bei Fehlern) gelöscht wird."""
    tmp = Path(tempfile.mkdtemp(prefix="_tmp_", dir=folder))
    try:
        yield tmp
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _remembered_source(folder: Path) -> str | None:
    if (folder / PROJECT_FILE).exists():
        return Project.load(folder).source_path()
    f = folder / LEGACY_SOURCE_FILE
    return f.read_text(encoding="utf-8").strip() if f.exists() else None


def prepare(source: str | None, lyrics_text: str, folder: Path, *, tmp: Path,
            language=None, model="auto", device="auto", separator="auto",
            no_separate=False, meta: dict | None = None, align_now: bool = True):
    """Erzeugt/aktualisiert <folder>/project.json, metadata.json und die SRT.
    meta: Nutzerangaben wie title/artist (fehlende werden aus YouTube-Angaben bzw.
    Datei-Tags vorgeschlagen). Gibt (Projekt, Quelldatei) zurück; eine
    heruntergeladene Quelle liegt in tmp.
    align_now=False: nur Quelle + Trennung – die Ausrichtung folgt später mit
    align_project() (vorher können im Editor Bereiche „rein instrumental“
    markiert werden, die sie dann ignoriert)."""
    import json
    from .lyrics import parse_lyrics_ex
    from .media import (device_name, extract_audio, fetch_media, resolve_device,
                        separate_vocals, source_info, suggest_meta)
    from .project import read_meta

    lines, stanzas, breaks = parse_lyrics_ex(lyrics_text)
    if breaks:
        print(f"  Hinweis aus den Lyrics: {len(breaks)} instrumentale Pause(n)")
    if no_separate:
        align_now = True                    # ohne Gesangsspur gibt es nichts zu markieren
    print(f"Ordner: {folder}")
    if source is None:
        source = _remembered_source(folder)
        if not source:
            raise SystemExit(f"Keine Quelle angegeben und keine gemerkte Quelle in {folder}")
        print(f"Quelle (gemerkt): {source}")
    elif Path(source).expanduser().is_file():
        source = str(Path(source).expanduser().resolve())

    device = resolve_device(device)
    print(f"Gerät: {device_name(device)}")
    if model == "auto":
        model = "medium"
    stored = source                         # Datei im Song-Ordner: relativ merken
    if Path(source).is_file() and Path(source).resolve().parent == folder.resolve():
        stored = Path(source).name
    proj = Project(folder=folder, source=stored, lyrics=lyrics_text, language=language,
                   meta=read_meta(folder))   # mit --reuse: bisherige Angaben behalten
    if (folder / PROJECT_FILE).exists():    # … und markierte Instrumental-Bereiche
        proj.instrumental_ranges = Project.load(folder).instrumental_ranges

    print("[1/3] Quelle")
    media = fetch_media(source, tmp)
    try:                                    # Vorschläge für Titel, Interpret, Dauer …
        info_json = tmp / "video.info.json"
        found = (suggest_meta(json.loads(info_json.read_text(encoding="utf-8")))
                 if info_json.exists() else source_info(str(media)))
    except Exception:
        found = {}
    given = {k: v for k, v in (meta or {}).items() if v}
    for k, v in found.items():
        if v and (k not in ("title", "artist", "album", "year") or not proj.meta.get(k)):
            proj.meta[k] = v
    proj.meta.update(given)
    print(f"  Titel: {proj.title}" + (f" – Interpret: {proj.artist}" if proj.artist else ""))
    print("[2/3] Gesangstrennung")
    if no_separate:
        vocals = extract_audio(media, tmp)
    elif proj.vocals.exists() and proj.instrumental.exists():
        print("Gesang/Instrumental bereits vorhanden – übersprungen")
        vocals = proj.vocals
    else:
        separate_vocals(extract_audio(media, tmp), folder, device, separator)
        vocals = proj.vocals
        proj.meta["separator"] = (separator if separator != "auto"
                                  else "roformer" if device == "cuda" else "demucs")
    if not align_now:
        proj.words = []
        proj.meta["alignment"] = {"model": model, "language": language, "pending": True,
                                  "separator": proj.meta.get("separator")
                                  or (proj.meta.get("alignment") or {}).get("separator")}
        proj.save()
        print(f"Projekt gespeichert: {folder / PROJECT_FILE} – Ausrichtung folgt nach dem "
              "Markieren der Instrumental-Bereiche")
        return proj, media
    align_project(proj, tmp=tmp, model=model, device=device,
                  vocals=None if not no_separate else vocals)
    return proj, media


def align_project(proj: Project, *, tmp: Path, model: str | None = None, device="auto",
                  vocals: Path | None = None) -> Project:
    """Schritt 3: Lyrics an die Gesangsspur ausrichten → Wortzeiten, SRT.
    Bereiche „rein instrumental“ werden in der Gesangsspur vorher stumm
    geschaltet – Whisper sucht dort keine Wörter.
    vocals: eigene Tonspur (z.B. ohne Trennung der volle Mix), sonst vocals.wav."""
    from .align import align, fit_to_vocals
    from .lyrics import parse_lyrics_full
    from .media import mute_ranges, resolve_device

    if not proj.lyrics.strip():
        raise SystemExit("Projekt enthält keine Lyrics")
    lines, stanzas, breaks, backing = parse_lyrics_full(proj.lyrics)
    if any(backing):
        print(f"  Hintergrundgesang (in Klammern) in {sum(map(bool, backing))} Zeile(n) – "
              "wird nicht ausgerichtet, sondern unter der Zeile angezeigt")
    pending = proj.meta.get("alignment") or {}
    model = model if model and model != "auto" else pending.get("model") or "medium"
    language = proj.language or pending.get("language")
    separated = vocals is None
    vocals = vocals or proj.vocals
    if not vocals.exists():
        raise SystemExit(f"Gesangsspur fehlt: {vocals}")
    print("[3/3] Ausrichtung")
    if separated and proj.instrumental_ranges:
        print(f"  {len(proj.instrumental_ranges)} Bereich(e) „rein instrumental“ werden ignoriert")
        vocals = mute_ranges(vocals, proj.instrumental_ranges, tmp / "vocals_for_alignment.wav")
    words, proj.language = align(vocals, lines, stanzas, model, language,
                                 resolve_device(device), breaks)
    if separated:                           # im vollen Mix gibt es keine Gesangspausen
        rejoined, moved, trimmed = fit_to_vocals(words, vocals)
        print(f"  Korrektur anhand der Gesangsspur: {rejoined} abgerutschte Wörter "
              f"zurückgeholt, {moved} aus Pausen verschoben, {trimmed} Wortenden gekürzt")
    ends = [w for w in words if w.line_end]
    for w, back in zip(ends, [b for b, l in zip(backing, lines) if l]):
        w.backing = back
    proj.words = words
    proj.meta["alignment"] = {"model": model,
                              "separator": "keine" if not separated else proj.meta.get("separator")
                              or pending.get("separator"),
                              "date": datetime.now().astimezone().isoformat(timespec="seconds")}
    proj.save()
    srt = proj.export_srt(end_of_line())
    print(f"Projekt gespeichert: {proj.folder / PROJECT_FILE}\nSRT: {srt}")
    return proj


def render(proj: Project, *, media: Path | None = None, tmp: Path, offset=0.0,
           config: Path = CONFIG_FILE, device="auto", marker=None,
           strip_punct=False, progress=None) -> Path:
    from .media import fetch_media, resolve_device
    from .render import render_video, wants_original_audio

    if not proj.words:
        raise SystemExit("Projekt enthält noch keine Wortzeiten – zuerst 'prepare'")
    proj.export_srt(marker if marker is not None else end_of_line(config), offset,
                    strip_punct=strip_punct)
    instrumental = proj.instrumental if proj.instrumental.exists() else None
    if instrumental and proj.instrumental_ranges and not wants_original_audio(config):
        from .media import mix_vocal_ranges
        print(f"  {len(proj.instrumental_ranges)} Bereich(e) „rein instrumental“: "
              "Gesangsspur dort zur Musik gemischt")
        instrumental = mix_vocal_ranges(instrumental, proj.vocals, proj.instrumental_ranges,
                                        tmp / "instrumental_mix.wav")
    background = proj.background
    # Mit Hintergrundbild + Instrumental wird die Quelle nicht gebraucht (kein Download)
    need_media = not (background and instrumental and not wants_original_audio(config))
    if media is None and need_media:
        if not proj.source:
            raise SystemExit("Projekt kennt keine Quelle – Video/Audio kann nicht geladen werden")
        media = fetch_media(proj.source_path(), tmp)
    words = [dataclasses.replace(w, start=w.start + offset, end=w.end + offset)
             for w in proj.words]
    render_video(words, proj.video_path, config, media, instrumental,
                 background=background, use_gpu=resolve_device(device) == "cuda", progress=progress,
                 metadata={"title": proj.title, "artist": proj.artist,
                           "album": proj.meta.get("album"), "date": proj.meta.get("year"),
                           "comment": "Karaoke-Version"})
    proj.meta["video_rendered"] = datetime.now().astimezone().isoformat(timespec="seconds")
    proj.save_meta()
    print(f"Video: {proj.video_path}")
    return proj.video_path


def video_outdated(proj: Project) -> bool:
    """Kein Video oder Wortzeiten/Hintergrund nach dem letzten Rendern geändert."""
    video, pf = proj.video_path, proj.folder / PROJECT_FILE
    return not video.exists() or (pf.exists() and pf.stat().st_mtime > video.stat().st_mtime)


def export_video(proj: Project, vocals_pct: float, out: Path, *, tmp: Path) -> Path:
    """Fertiges Karaoke-Video mit Gesang in vocals_pct % Lautstärke → out.
    Das Bild kommt unverändert aus karaoke_video.mp4 (vorher rendern), nur der
    Ton wird neu gemischt: Instrumental + Gesangsspur · vocals_pct/100
    (in Bereichen „rein instrumental“ immer voll)."""
    import subprocess

    from .media import mix_vocal_ranges

    video = proj.video_path
    if not video.exists():
        raise SystemExit(f"{proj.name}: noch kein Video gerendert")
    if not (proj.instrumental.exists() and proj.vocals.exists()):
        print(f"  {proj.name}: keine getrennten Spuren – Video unverändert übernommen")
        shutil.copyfile(video, out)
        return out
    mix = mix_vocal_ranges(proj.instrumental, proj.vocals, proj.instrumental_ranges,
                           tmp / "export_mix.wav", gain=max(0.0, vocals_pct) / 100)
    cmd = ["ffmpeg", "-y", "-loglevel", "error", "-i", str(video), "-i", str(mix),
           "-map", "0:v", "-map", "1:a", "-c:v", "copy", "-c:a", "aac", "-b:a", "192k",
           "-map_metadata", "0", "-movflags", "+faststart", str(out)]
    if subprocess.run(cmd).returncode != 0:
        raise RuntimeError(f"{proj.name}: ffmpeg konnte den Ton nicht neu mischen")
    mix.unlink(missing_ok=True)
    return out


# --------------------------------------------------------------------------- #
def _add_prepare_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("source", help="YouTube-Link oder Video-/Audiodatei "
                   "(mit --reuse weglassbar: die gemerkte Quelle wird verwendet)")
    p.add_argument("lyrics", nargs="?",
                   help="Lyrics-Datei (Pfad) oder nur der Name aus dem lyrics-Ordner")
    p.add_argument("--title", help="Titel des Songs (Standard: von YouTube bzw. aus dem Namen)")
    p.add_argument("--artist", help="Interpret (Standard: von YouTube bzw. aus den Datei-Tags)")
    p.add_argument("-l", "--language", help="Sprachcode, z.B. de oder en (Standard: automatisch)")
    p.add_argument("-m", "--model", default="auto",
                   help="Whisper-Modell: tiny/base/small/medium/large-v3 (Standard: medium)")
    p.add_argument("--separator", choices=["auto", "roformer", "demucs"], default="auto",
                   help="Trennverfahren (Standard: GPU → roformer, sonst demucs)")
    p.add_argument("--no-separate", action="store_true", help="Gesangstrennung überspringen")
    p.add_argument("--no-align", action="store_true",
                   help="nur Quelle + Trennung; danach im Editor Bereiche „rein instrumental“ "
                        "markieren und mit 'align' ausrichten")
    p.add_argument("--reuse", action="store_true",
                   help="Neuesten vorhandenen Ordner wiederverwenden statt _vN anzulegen "
                        "(überspringt die Trennung)")
    p.add_argument("--workdir", type=Path, default=WORK_DIR,
                   help="Basisordner für die Song-Ordner (Standard: work/)")


def _add_render_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--offset", type=float, default=0.0,
                   help="Alle Zeiten um X Sekunden verschieben (negativ = früher)")
    p.add_argument("--config", "--style", type=Path, default=CONFIG_FILE,
                   help="Konfigurationsdatei (Standard: config/config.json)")
    p.add_argument("--marker", default=None,
                   help="Zeilenende-Marker in der SRT (Standard: end_of_line aus config.json)")
    p.add_argument("--strip-punct", action="store_true",
                   help="Satzzeichen in der SRT entfernen")


def _lyrics_args(args, parser):
    from .lyrics import read_lyrics_text, resolve_lyrics

    if args.lyrics is None:                 # nur ein Argument: das sind die Lyrics
        args.source, args.lyrics = None, args.source
        if not args.reuse:
            parser.error("ohne Quelle (YouTube-Link oder Datei) geht es nur mit --reuse")
    path = resolve_lyrics(args.lyrics)
    return read_lyrics_text(path), path.stem


def main(argv=None) -> None:
    # Windows-Konsolen nutzen teils cp1252 – Umlaute/Pfeile sicher ausgeben
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")

    parser = argparse.ArgumentParser(prog="karaoke", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--device", default="auto",
                        help="auto / cpu / cuda (Standard: NVIDIA-GPU falls vorhanden)")
    common.add_argument("--background", type=Path, metavar="BILD",
                        help="Standbild (jpg/png/webp) als Hintergrund statt des Videos; "
                             "wird im Song-Ordner gemerkt. --background none entfernt es")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_prep = sub.add_parser("prepare", parents=[common],
                            help="Download, Trennung, Ausrichtung → project.json + SRT")
    _add_prepare_args(p_prep)
    p_rend = sub.add_parser("render", parents=[common], help="Karaoke-Video aus project.json rendern")
    p_rend.add_argument("song", help="Ordnername in work/ (z.B. der_pfahl) oder Pfad")
    _add_render_args(p_rend)
    p_align = sub.add_parser("align", parents=[common],
                             help="Lyrics (neu) ausrichten – ignoriert Bereiche „rein instrumental“")
    p_align.add_argument("song", help="Ordnername in work/ (z.B. der_pfahl) oder Pfad")
    p_align.add_argument("-m", "--model", default="auto",
                         help="Whisper-Modell (Standard: wie bei prepare gewählt, sonst medium)")
    p_ui = sub.add_parser("ui", help="Web-Oberfläche starten (Editor im Browser)")
    p_ui.add_argument("--lan", action="store_true",
                      help="auch von anderen Rechnern im Heimnetz erreichbar machen")
    p_ui.add_argument("--port", type=int, default=8000)
    p_ui.add_argument("--no-browser", action="store_true", help="Browser nicht automatisch öffnen")
    p_run = sub.add_parser("run", parents=[common], help="prepare + render in einem Durchgang")
    _add_prepare_args(p_run)
    _add_render_args(p_run)
    args = parser.parse_args(argv)

    if args.cmd == "ui":
        _run_ui(args)
        return

    if args.cmd == "render":
        proj = Project.load(find_project_dir(args.song))
        _apply_background(proj.folder, args.background)
        with temp_dir(proj.folder) as tmp:
            render(proj, tmp=tmp, offset=args.offset, config=args.config,
                   device=args.device, marker=args.marker, strip_punct=args.strip_punct)
        return

    if args.cmd == "align":
        proj = Project.load(find_project_dir(args.song))
        _apply_background(proj.folder, args.background)
        with temp_dir(proj.folder) as tmp:
            align_project(proj, tmp=tmp, model=args.model, device=args.device)
        print(f"Fertig: {len(proj.words)} Wörter → {proj.folder}")
        return

    lyrics_text, name = _lyrics_args(args, parser)
    if args.cmd == "run" and args.no_align:
        parser.error("--no-align geht nur mit prepare")
    folder = pick_workdir(name, args.reuse, args.workdir)
    folder.mkdir(parents=True, exist_ok=True)
    _apply_background(folder, args.background)
    with temp_dir(folder) as tmp:
        proj, media = prepare(args.source, lyrics_text, folder, tmp=tmp,
                              language=args.language, model=args.model, device=args.device,
                              separator=args.separator, no_separate=args.no_separate,
                              meta={"title": args.title, "artist": args.artist},
                              align_now=not args.no_align)
        if not proj.words:
            print(f"Ausrichtung offen – Bereiche markieren, dann: "
                  f"uv run karaoke.py align {proj.folder.name}")
            return
        if args.cmd == "run":
            render(proj, media=media, tmp=tmp, offset=args.offset, config=args.config,
                   device=args.device, marker=args.marker, strip_punct=args.strip_punct)
    print(f"Fertig: {len(proj.words)} Wörter → {proj.folder}")


def _apply_background(folder: Path, image: Path | None) -> None:
    from .project import set_background

    if image is None:
        return
    if str(image).lower() == "none":
        set_background(folder, None)
        print("Hintergrundbild entfernt – es wird wieder das Video verwendet")
        return
    if not image.is_file():
        raise SystemExit(f"Hintergrundbild nicht gefunden: {image}")
    try:
        print(f"Hintergrundbild: {set_background(folder, image)}")
    except ValueError as exc:
        raise SystemExit(str(exc))


def _run_ui(args) -> None:
    import socket
    import threading
    import webbrowser

    from .web.server import serve

    host = "0.0.0.0" if args.lan else "127.0.0.1"
    url = f"http://127.0.0.1:{args.port}/"
    print(f"Karaoke-Oberfläche: {url}")
    if args.lan:
        try:                            # eigene Adresse im Heimnetz ermitteln
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.connect(("192.168.0.1", 1))
                print(f"Im Heimnetz erreichbar unter: http://{s.getsockname()[0]}:{args.port}/")
        except OSError:
            pass
        print("Achtung: ohne Passwort – nur in einem vertrauenswürdigen Netz verwenden.")
    print("Beenden mit Strg+C")
    if not args.no_browser:
        threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    serve(host, args.port)
