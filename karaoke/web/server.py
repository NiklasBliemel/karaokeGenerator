"""Web-Oberfläche: neuen Song anlegen, Song-Liste, Editor für die Wortzeiten,
Rendern mit Download.

Start:  uv run karaoke.py ui            (nur auf diesem Rechner erreichbar)
        uv run karaoke.py ui --lan      (auch von anderen Rechnern im Heimnetz)
"""

from __future__ import annotations

import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from ..paths import CONFIG_FILE, LYRICS_DIR, WORK_DIR, load_config, pick_workdir
from ..project import (BACKGROUND_EXTS, META_USER_FIELDS, PROJECT_FILE, Project,
                       clean_ranges, default_title, find_background, read_meta,
                       set_background)

STATIC = Path(__file__).parent / "static"
FRAME = 0.02            # s: Auflösung der Lautstärkekurve (wie in align.py)

app = FastAPI(title="Karaoke Generator")
app.mount("/static", StaticFiles(directory=STATIC), name="static")



@app.middleware("http")
async def no_stale_pages(request: Request, call_next):
    """Browser sollen Seiten/Skripte immer neu prüfen – nach einem Update gilt
    sofort die neue Version (Audio/Video dürfen weiter zwischengespeichert werden)."""
    response = await call_next(request)
    path = request.url.path
    if path.startswith("/static") or not path.startswith("/api"):
        response.headers["Cache-Control"] = "no-cache"
    return response


_STARTED = time.time()
_CODE = Path(__file__).resolve().parents[1]      # Ordner karaoke/


@app.get("/api/status")
def status():
    """outdated: der Programmcode wurde nach dem Start geändert (z.B. git pull) –
    neue Funktionen gibt es erst nach einem Neustart."""
    newest = max((f.stat().st_mtime for f in _CODE.rglob("*.py")), default=0)
    return {"outdated": newest > _STARTED + 1}


_jobs: dict[str, dict] = {}
_lock = threading.Lock()


def _folder(name: str) -> Path:
    """Song-Ordner in work/ – nur direkte Unterordner (kein ../ usw.)."""
    folder = (WORK_DIR / name).resolve()
    if folder.parent != WORK_DIR.resolve() or not folder.is_dir():
        raise HTTPException(404, f"Song '{name}' nicht gefunden")
    return folder


def _project(name: str) -> Project:
    folder = _folder(name)
    try:
        return Project.load(folder)
    except SystemExit as exc:           # z.B. Ordner ohne SRT/project.json
        raise HTTPException(400, str(exc))


# --------------------------------------------------------------------------- #
# Seiten
# --------------------------------------------------------------------------- #
@app.get("/")
def index():
    return FileResponse(STATIC / "index.html")


@app.get("/new")
def new_page():
    return FileResponse(STATIC / "new.html")


@app.get("/edit/{name}")
def edit_page(name: str):
    _folder(name)
    return FileResponse(STATIC / "editor.html")


@app.get("/favicon.ico")
def favicon():
    return RedirectResponse("/static/favicon.svg")


# --------------------------------------------------------------------------- #
# Projekte
# --------------------------------------------------------------------------- #
@app.get("/api/projects")
def list_projects():
    out = []
    if WORK_DIR.is_dir():
        for d in sorted(WORK_DIR.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True):
            if not d.is_dir() or d.name.startswith((".", "_")):
                continue
            has_proj = (d / PROJECT_FILE).exists()
            if not has_proj and not (d / f"{d.name}.srt").exists():
                continue
            video = d / "karaoke_video.mp4"
            meta = read_meta(d)
            pending = has_proj and bool((meta.get("alignment") or {}).get("pending"))
            out.append({
                "name": d.name,
                "title": meta.get("title") or default_title(d.name),
                "artist": meta.get("artist") or "",
                "modified": max(f.stat().st_mtime for f in d.iterdir()) if any(d.iterdir()) else 0,
                "has_video": video.exists(),
                "pending": pending,
                "has_background": find_background(d) is not None,
                "video_outdated": video.exists() and has_proj
                and (d / PROJECT_FILE).stat().st_mtime > video.stat().st_mtime,
            })
    return out


@app.get("/api/projects/{name}")
def get_project(name: str):
    proj = _project(name)
    return {
        "name": proj.name,
        "source": proj.source,
        "language": proj.language,
        "meta": {k: proj.meta.get(k) or "" for k in META_USER_FIELDS} | {"title": proj.title},
        "lyrics": proj.lyrics,
        "words": [w.__dict__ for w in proj.words],
        "instrumental_ranges": proj.instrumental_ranges,
        "alignment_pending": not proj.words and bool(proj.lyrics.strip()),
        "align_job": next((j["id"] for j in _jobs.values() if j["kind"] == "align"
                           and j["project"] == name and j["status"] in ("waiting", "running")), None),
        "has_video": proj.video_path.exists(),
        "background": bg.name if (bg := proj.background) else None,
        "tracks": [t for t in ("vocals", "instrumental") if (proj.folder / f"{t}.wav").exists()],
    }


class WordIn(BaseModel):
    text: str
    start: float
    end: float
    line_end: bool | None = None    # mit Struktur: Wörter dürfen hinzukommen/wegfallen
    stanza: int | None = None
    backing: str | None = None      # Hintergrundgesang (am letzten Wort einer Zeile)


class WordsIn(BaseModel):
    words: list[WordIn]
    instrumental_ranges: list[tuple[float, float]] | None = None


@app.put("/api/projects/{name}/words")
def save_words(name: str, body: WordsIn):
    """Speichert die Wortzeiten und Schreibweisen. Schickt der Editor auch
    line_end/stanza mit, ersetzt die Liste die bisherigen Wörter (Wörter und
    Zeilen hinzugefügt oder gelöscht); sonst bleibt die Struktur wie im Projekt."""
    from ..paths import end_of_line
    from ..project import Word

    proj = _project(name)
    if not body.words:
        raise HTTPException(400, "Mindestens ein Wort muss bleiben")
    if all(w.line_end is not None for w in body.words):
        words = []
        for new in body.words:
            text = re.sub(r"\s+", "", new.text)
            if not text:
                raise HTTPException(400, "Leeres Wort")
            start = max(0.0, new.start)
            words.append(Word(text, start, max(start + 0.01, new.end), bool(new.line_end),
                              int(new.stanza or 0),
                              " ".join((new.backing or "").replace("(", "").replace(")", "").split())))
        # Hintergrundgesang gehört ans Zeilenende: verwaiste ans nächste Zeilenende hängen
        carry = ""
        for w in words:
            if w.backing and not w.line_end:
                carry, w.backing = " / ".join(filter(None, (carry, w.backing))), ""
            elif w.line_end and carry:
                w.backing, carry = " / ".join(filter(None, (carry, w.backing))), ""
        words[-1].line_end = True
        # Strophen fortlaufend nummerieren (0, 1, 2 …)
        ids: dict[int, int] = {}
        for w in words:
            w.stanza = ids.setdefault(w.stanza, len(ids))
        proj.words = words
    else:
        if len(body.words) != len(proj.words):
            raise HTTPException(400, "Wortanzahl passt nicht zum Projekt")
        for w, new in zip(proj.words, body.words):
            text = new.text.strip()
            if text and " " not in text:
                w.text = text
            w.start = max(0.0, new.start)
            w.end = max(w.start + 0.01, new.end)
            if new.backing is not None and w.line_end:
                w.backing = " ".join(new.backing.replace("(", "").replace(")", "").split())
    proj.lyrics = proj.lyrics_from_words()
    if body.instrumental_ranges is not None:
        proj.instrumental_ranges = clean_ranges(body.instrumental_ranges)
    proj.save()
    proj.export_srt(end_of_line())
    return {"ok": True, "saved": time.time()}


class RangesIn(BaseModel):
    instrumental_ranges: list[tuple[float, float]]


@app.put("/api/projects/{name}/ranges")
def save_ranges(name: str, body: RangesIn):
    """Nur die Bereiche „rein instrumental“ speichern – z.B. vor der Ausrichtung,
    wenn es noch keine Wörter gibt."""
    proj = _project(name)
    proj.instrumental_ranges = clean_ranges(body.instrumental_ranges)
    proj.save()
    return {"ok": True, "saved": time.time()}


class MetaIn(BaseModel):
    title: str
    artist: str = ""
    album: str = ""
    year: str = ""


@app.put("/api/projects/{name}/meta")
def save_meta(name: str, body: MetaIn):
    """Titel, Interpret usw. ändern (→ metadata.json)."""
    proj = _project(name)
    if not body.title.strip():
        raise HTTPException(400, "Titel darf nicht leer sein")
    proj.meta.update({k: getattr(body, k).strip()[:200] for k in META_USER_FIELDS})
    proj.save_meta()
    return {k: proj.meta.get(k) or "" for k in META_USER_FIELDS}


@app.get("/api/projects/{name}/suggest-meta")
def suggest_project_meta(name: str):
    """Titel/Interpret aus der gemerkten Quelle (YouTube bzw. Datei-Tags) vorschlagen."""
    proj = _project(name)
    if not proj.source:
        raise HTTPException(400, "Keine Quelle bekannt")
    info = _source_info(proj.source_path())
    # Sachangaben zur Quelle gleich merken; Titel/Interpret erst beim Speichern
    extra = {k: info[k] for k in ("source_title", "channel") if info.get(k)}
    if extra:
        proj.meta.update(extra)
        proj.save_meta()
    return info


@app.get("/api/projects/{name}/audio/{track}")
def audio(name: str, track: str):
    if track not in ("vocals", "instrumental"):
        raise HTTPException(404)
    path = _folder(name) / f"{track}.wav"
    if not path.exists():
        raise HTTPException(404, f"{track}.wav fehlt")
    return FileResponse(path, media_type="audio/wav")


@app.get("/api/projects/{name}/levels")
def levels(name: str):
    """Lautstärke der Gesangsspur in dB je 20 ms – für Wellenform und Warnungen."""
    import numpy as np

    from ..media import load_audio

    path = _folder(name) / "vocals.wav"
    if not path.exists():
        raise HTTPException(404, "vocals.wav fehlt")
    sr = 16000
    hop = int(sr * FRAME)
    a = load_audio(path, sr, mono=True)
    frames = a[:len(a) // hop * hop].reshape(-1, hop)
    db = 20 * np.log10(np.sqrt((frames ** 2).mean(1)) + 1e-9)
    ref = float(np.percentile(db, 95))
    return {"frame": FRAME, "ref": round(ref, 1),
            "db": np.round(np.maximum(db, ref - 60), 1).tolist()}


@app.get("/api/projects/{name}/video")
def video(name: str):
    path = _folder(name) / "karaoke_video.mp4"
    if not path.exists():
        raise HTTPException(404, "Noch kein Video gerendert")
    proj = _project(name)
    fname = re.sub(r'[\\/:*?"<>|]+', "", proj.display_name).strip() or name
    return FileResponse(path, media_type="video/mp4", filename=f"{fname}.mp4")


# --------------------------------------------------------------------------- #
# Hintergrundbild (statt des Videos beim Rendern)
# --------------------------------------------------------------------------- #
def _check_image(filename: str) -> str:
    ext = Path(filename).suffix.lower()
    if ext not in BACKGROUND_EXTS:
        raise HTTPException(400, "Hintergrundbild: bitte eine JPG-, PNG- oder WebP-Datei")
    return ext


def _touch_project(proj: Project) -> None:
    """Hintergrund geändert → vorhandenes Video gilt als veraltet."""
    f = proj.folder / PROJECT_FILE
    if f.exists():
        f.touch()


@app.get("/api/projects/{name}/background")
def get_background(name: str):
    bg = find_background(_folder(name))
    if not bg:
        raise HTTPException(404, "Kein Hintergrundbild")
    return FileResponse(bg)


@app.put("/api/projects/{name}/background/{filename}")
async def put_background(name: str, filename: str, request: Request):
    proj = _project(name)
    ext = _check_image(filename)
    tmp = proj.folder / f"_upload_background{ext}"
    with open(tmp, "wb") as f:
        async for chunk in request.stream():
            f.write(chunk)
    if not tmp.stat().st_size:
        tmp.unlink()
        raise HTTPException(400, "Leere Datei")
    bg = set_background(proj.folder, tmp, move=True)
    _touch_project(proj)
    return {"background": bg.name}


@app.delete("/api/projects/{name}/background")
def delete_background(name: str):
    proj = _project(name)
    set_background(proj.folder, None)
    _touch_project(proj)
    return {"background": None}


# --------------------------------------------------------------------------- #
# Stil (für die Vorschau im Browser)
# --------------------------------------------------------------------------- #
@app.get("/api/style")
def style():
    from .. import render as R

    cfg = load_config()
    st = R.Style.load(CONFIG_FILE)
    return {
        "colors": cfg.get("colors", {}),
        "position": {"x": st.x, "y1": st.y1, "y2": st.y2},
        "slots": st.slots,
        "brightness": st.brightness,
        "has_font": bool(st.font_path),
        "timing": {"lead": R.LEAD, "hold": R.HOLD, "fade": R.FADE,
                   "countdown_gap": R.COUNTDOWN_GAP, "countdown_dots": R.COUNTDOWN_DOTS},
    }


@app.get("/api/font")
def font():
    from .. import render as R

    st = R.Style.load(CONFIG_FILE)
    if not st.font_path:
        raise HTTPException(404)
    return FileResponse(st.font_path)


# --------------------------------------------------------------------------- #
# Rendern im Hintergrund
# --------------------------------------------------------------------------- #
@app.post("/api/projects/{name}/render")
def start_render(name: str):
    proj = _project(name)
    with _lock:
        if job := _busy(name):
            if job["kind"] == "render":
                return job
            raise HTTPException(409, f"„{name}“ wird gerade benutzt ({job['message']}) – "
                                     "bitte warten, bis der Job fertig ist")
        job = {"id": uuid.uuid4().hex[:8], "kind": "render", "project": name, "status": "running",
               "progress": 0.0, "message": "Starte …", "error": None}
        _jobs[job["id"]] = job
    threading.Thread(target=_render_job, args=(job, proj), daemon=True).start()
    return job


@app.get("/api/jobs")
def list_jobs():
    return [j for j in _jobs.values() if j["status"] in ("waiting", "running")]


@app.get("/api/jobs/{job_id}")
def get_job(job_id: str):
    job = _jobs.get(job_id)
    if not job:
        raise HTTPException(404)
    return job


def _render_job(job: dict, proj: Project) -> None:
    from ..cli import render, temp_dir

    def progress(f: float) -> None:
        job["progress"] = round(f, 3)
        job["message"] = f"Rendere Video … {f:.0%}"

    try:
        job["message"] = "Lade Quelle …"
        with temp_dir(proj.folder) as tmp:
            render(proj, tmp=tmp, progress=progress)
        job.update(status="done", progress=1.0, message="Fertig")
    except BaseException as exc:        # auch SystemExit aus render()
        job.update(status="error", error=str(exc) or exc.__class__.__name__,
                   message="Fehler beim Rendern")


def _busy(name: str) -> dict | None:
    """Laufender Job (Vorbereitung, Rendern, Export), der diesen Song benutzt."""
    for job in _jobs.values():
        if job["status"] in ("waiting", "running") and name in job.get("projects", [job["project"]]):
            return job
    return None


# --------------------------------------------------------------------------- #
# Song löschen (in den Papierkorb)
# --------------------------------------------------------------------------- #
def _trash_dir() -> tuple[Path, str]:
    mac_trash = Path.home() / ".Trash"
    if sys.platform == "darwin" and mac_trash.is_dir():
        return mac_trash, "Papierkorb"
    return WORK_DIR / "_papierkorb", "work/_papierkorb"


@app.delete("/api/projects/{name}")
def delete_project(name: str):
    folder = _folder(name)
    with _lock:
        if job := _busy(name):
            raise HTTPException(409, f"„{name}“ wird gerade benutzt ({job['message']}) – "
                                     "bitte warten, bis der Job fertig ist")
        trash, label = _trash_dir()
        trash.mkdir(exist_ok=True)
        target = trash / name
        if target.exists():
            target = trash / f"{name} {time.strftime('%Y-%m-%d %H.%M.%S')}"
        try:
            shutil.move(str(folder), str(target))
        except OSError as exc:
            raise HTTPException(500, f"Löschen fehlgeschlagen: {exc}")
    return {"ok": True, "trash": label}


# --------------------------------------------------------------------------- #
# Export: fertige Videos mit wählbarer Gesangslautstärke (mehrere → ZIP)
# --------------------------------------------------------------------------- #
EXPORTS = WORK_DIR / "_exports"


class ExportIn(BaseModel):
    projects: list[str]
    vocals: float = 0          # Gesangslautstärke in Prozent (0 = reines Karaoke)


def _file_name(text: str) -> str:
    return re.sub(r'[\\/:*?"<>|]+', "", text).strip()


@app.post("/api/export")
def start_export(body: ExportIn):
    names = list(dict.fromkeys(body.projects))
    if not names:
        raise HTTPException(400, "Keine Songs ausgewählt")
    projs = [_project(n) for n in names]
    for p in projs:
        if not p.words:
            raise HTTPException(400, f"„{p.display_name}“ hat noch keine Wortzeiten")
    vocals = min(100.0, max(0.0, body.vocals))
    with _lock:
        for n in names:
            if job := _busy(n):
                raise HTTPException(409, f"„{n}“ wird gerade benutzt ({job['message']}) – "
                                         "bitte warten, bis der Job fertig ist")
        label = projs[0].display_name if len(projs) == 1 else f"{len(projs)} Songs"
        job = {"id": uuid.uuid4().hex[:8], "kind": "export", "project": label,
               "projects": names, "status": "running", "progress": 0.0,
               "message": "Starte Export …", "error": None, "file": None}
        _jobs[job["id"]] = job
    _cleanup_exports()
    threading.Thread(target=_export_job, args=(job, projs, vocals), daemon=True).start()
    return job


def _cleanup_exports(max_age: float = 24 * 3600) -> None:
    if not EXPORTS.is_dir():
        return
    for d in EXPORTS.iterdir():
        if time.time() - d.stat().st_mtime > max_age:
            shutil.rmtree(d, ignore_errors=True) if d.is_dir() else d.unlink(missing_ok=True)


def _export_job(job: dict, projs: list[Project], vocals: float) -> None:
    import zipfile

    from ..cli import export_video, render, temp_dir, video_outdated

    out_dir = EXPORTS / job["id"]
    out_dir.mkdir(parents=True, exist_ok=True)
    pct = f"{vocals:g}"
    suffix = " (Karaoke)" if vocals == 0 else f" (Gesang {pct} %)"
    n = len(projs)
    try:
        files, used = [], set()
        for i, proj in enumerate(projs):
            head = f"{proj.display_name} ({i + 1}/{n})" if n > 1 else proj.display_name

            def progress(f: float, i=i, head=head) -> None:
                job["progress"] = round((i + 0.9 * f) / n, 3)
                job["message"] = f"{head}: rendere Video … {f:.0%}"

            with temp_dir(proj.folder) as tmp:
                if video_outdated(proj):
                    job["message"] = f"{head}: lade Quelle …"
                    render(proj, tmp=tmp, progress=progress)
                job["progress"] = round((i + 0.9) / n, 3)
                job["message"] = f"{head}: mische Ton …"
                base = _file_name(proj.display_name) or proj.name
                fname, k = f"{base}{suffix}.mp4", 2
                while fname.lower() in used:
                    fname, k = f"{base}{suffix} {k}.mp4", k + 1
                used.add(fname.lower())
                files.append(export_video(proj, vocals, out_dir / fname, tmp=tmp))
        if n == 1:
            job["file"] = str(files[0])
        else:
            job["message"] = "Packe ZIP …"
            zpath = out_dir / f"Karaoke-Export ({n} Songs{'' if vocals == 0 else f', Gesang {pct} %'}).zip"
            with zipfile.ZipFile(zpath, "w", zipfile.ZIP_STORED) as z:   # MP4 ist schon komprimiert
                for f in files:
                    z.write(f, f.name)
                    f.unlink()
            job["file"] = str(zpath)
        job.update(status="done", progress=1.0, message="Fertig")
    except BaseException as exc:
        job.update(status="error", error=str(exc) or exc.__class__.__name__,
                   message="Fehler beim Export")


@app.get("/api/exports/{job_id}")
def get_export(job_id: str):
    job = _jobs.get(job_id)
    if not job or job.get("kind") != "export" or not job.get("file") or not Path(job["file"]).exists():
        raise HTTPException(404, "Export nicht (mehr) vorhanden")
    path = Path(job["file"])
    media = "application/zip" if path.suffix == ".zip" else "video/mp4"
    return FileResponse(path, media_type=media, filename=path.name)


# --------------------------------------------------------------------------- #
# Neuer Song: Lyrics, Upload, Vorbereitung (Download, Trennung, Ausrichtung)
# --------------------------------------------------------------------------- #
UPLOADS = WORK_DIR / "_uploads"
_prepare_lock = threading.Lock()        # Trennung/Ausrichtung brauchen viel RAM/GPU
_capture: dict[int, object] = {}        # Thread-ID → Log des Jobs


@app.get("/api/lyrics")
def list_lyrics():
    return sorted(p.stem for p in LYRICS_DIR.glob("*.txt"))


@app.get("/api/lyrics/{name}")
def get_lyrics(name: str):
    from ..lyrics import read_lyrics_text

    path = (LYRICS_DIR / f"{name}.txt").resolve()
    if path.parent != LYRICS_DIR.resolve() or not path.is_file():
        raise HTTPException(404)
    return {"name": name, "text": read_lyrics_text(path)}


def _source_info(source: str) -> dict:
    from ..media import source_info

    try:
        return source_info(source)
    except subprocess.TimeoutExpired:
        raise HTTPException(504, "Zeitüberschreitung")
    except Exception as exc:
        raise HTTPException(400, str(exc))


@app.get("/api/source-info")
def source_info_url(url: str):
    """Titel/Interpret zu einem YouTube-Link vorschlagen."""
    if not re.match(r"https?://", url):
        raise HTTPException(400, "Keine URL")
    return _source_info(url)


@app.get("/api/uploads/{uid}/info")
def upload_info(uid: str):
    """Titel/Interpret aus den Tags bzw. dem Namen einer hochgeladenen Datei."""
    return _source_info(str(_upload_file(uid)))


@app.put("/api/uploads/{filename}")
async def upload(filename: str, request: Request):
    """Video-/Audiodatei vom Browser (kann ein anderer Rechner sein) speichern."""
    safe = re.sub(r"[^\w.\-]+", "_", Path(filename).name).lstrip(".") or "datei"
    uid = uuid.uuid4().hex[:12]
    folder = UPLOADS / uid
    folder.mkdir(parents=True)
    size = 0
    with open(folder / safe, "wb") as f:
        async for chunk in request.stream():
            f.write(chunk)
            size += len(chunk)
    if not size:
        shutil.rmtree(folder, ignore_errors=True)
        raise HTTPException(400, "Leere Datei")
    return {"id": uid, "filename": safe, "size": size}


def _upload_file(uid: str) -> Path:
    if not re.fullmatch(r"[0-9a-f]{12}", uid):
        raise HTTPException(400, "Ungültige Upload-ID")
    files = list((UPLOADS / uid).glob("*"))
    if not files:
        raise HTTPException(404, "Hochgeladene Datei nicht mehr vorhanden – bitte erneut wählen")
    return files[0]


def _cleanup_uploads(keep: str | None, max_age: float = 24 * 3600) -> None:
    """Liegengebliebene Uploads (z.B. nach einem Fehler) nach einem Tag löschen."""
    if not UPLOADS.is_dir():
        return
    for d in UPLOADS.iterdir():
        if d.name != keep and time.time() - d.stat().st_mtime > max_age:
            shutil.rmtree(d, ignore_errors=True)


def safe_name(name: str) -> str:
    """Ordnername: Leerzeichen → _, nur Buchstaben/Ziffern/_/-."""
    name = re.sub(r"\s+", "_", name.strip())
    name = re.sub(r"[^\w\-]+", "", name).strip("_-.")
    return name[:80]


class PrepareIn(BaseModel):
    name: str
    title: str = ""
    artist: str = ""
    lyrics: str
    url: str | None = None          # YouTube-Link (oder Pfad auf dem Server)
    upload: str | None = None       # ID aus /api/uploads
    background: str | None = None   # Upload-ID eines Hintergrundbilds (optional)
    language: str | None = None
    model: str = "auto"
    # erst nur trennen, im Editor Bereiche „rein instrumental“ markieren,
    # dann ausrichten (POST /api/projects/{name}/align)
    mark_first: bool = False


@app.post("/api/prepare")
def start_prepare(body: PrepareIn):
    from ..lyrics import parse_lyrics

    if not body.title.strip():
        raise HTTPException(400, "Bitte einen Titel angeben")
    name = safe_name(body.name or body.title)
    if not name:
        raise HTTPException(400, "Bitte einen Ordnernamen angeben")
    try:
        lines, _ = parse_lyrics(body.lyrics)
    except ValueError:
        raise HTTPException(400, "Bitte Lyrics eingeben")
    if body.upload:
        source = str(_upload_file(body.upload))
    elif body.url and body.url.strip():
        source = body.url.strip()
        if not re.match(r"https?://", source) and not Path(source).expanduser().is_file():
            raise HTTPException(400, "Weder ein Link (https://…) noch eine Datei auf dem Server")
    else:
        raise HTTPException(400, "Bitte einen YouTube-Link angeben oder eine Datei wählen")
    if body.model not in ("auto", "tiny", "base", "small", "medium", "large-v3"):
        raise HTTPException(400, "Unbekanntes Whisper-Modell")
    background = None
    if body.background:
        background = _upload_file(body.background)
        _check_image(background.name)
    language = (body.language or "").strip() or None
    _cleanup_uploads(keep=body.upload)

    with _lock:
        folder = pick_workdir(name, reuse=False)
        folder.mkdir(parents=True)          # Namen sofort reservieren
        job = {"id": uuid.uuid4().hex[:8], "kind": "prepare", "project": folder.name,
               "status": "waiting", "progress": 0.0, "step": 0,
               "message": "Wartet …", "detail": "", "log": [], "error": None,
               "steps": STEPS_SPLIT if body.mark_first else STEPS}
        _jobs[job["id"]] = job
    _install_router()
    threading.Thread(target=_prepare_job,
                     args=(job, folder, name, source, body.upload, body.lyrics, language, body.model,
                           {"title": body.title.strip(), "artist": body.artist.strip()},
                           background, not body.mark_first),
                     daemon=True).start()
    return job


STEPS = {1: (0.0, 0.1), 2: (0.1, 0.6), 3: (0.6, 1.0)}   # Anteil am Gesamtfortschritt
STEPS_SPLIT = {1: (0.0, 0.15), 2: (0.15, 1.0)}          # erst nur Quelle + Trennung
STEPS_ALIGN = {3: (0.0, 1.0)}                           # Ausrichtung allein
STEP_NAMES = {1: "Quelle laden", 2: "Gesang trennen", 3: "Wörter ausrichten"}


class _JobLog:
    """Sammelt die Ausgaben (print, Fortschrittsbalken) eines Jobs."""
    STEP_RE = re.compile(r"\[(\d)/3\]")
    PCT_RE = re.compile(r"(\d{1,3})%\|")

    def __init__(self, job: dict):
        self.job, self.cur = job, ""

    def write(self, s: str) -> None:
        for part in re.split(r"(\r|\n)", s):
            if part == "\n":
                self._line(self.cur.strip())
                self.cur = ""
            elif part == "\r":
                self.cur = ""               # Fortschrittsbalken zeichnet sich neu
            else:
                self.cur += part
        self._bar(self.cur)

    def _line(self, line: str) -> None:
        if not line:
            return
        job = self.job
        m = self.STEP_RE.match(line)
        if m:
            job["step"] = int(m.group(1))
            job["message"] = STEP_NAMES.get(job["step"], line) + " …"
            steps = job.get("steps") or STEPS
            if job["step"] in steps:
                job["progress"] = max(job["progress"], steps[job["step"]][0])
        if not self.PCT_RE.search(line):
            job["log"] = (job["log"] + [line])[-200:]

    def _bar(self, text: str) -> None:
        m = self.PCT_RE.search(text)
        if not m or not self.job["step"]:
            return
        steps = self.job.get("steps") or STEPS
        if self.job["step"] not in steps:
            return
        lo, hi = steps[self.job["step"]]
        f = min(int(m.group(1)), 100) / 100
        self.job["progress"] = round(max(self.job["progress"], lo + (hi - lo) * f), 3)
        self.job["detail"] = text.strip()[:160]


class _Router:
    """Leitet print()/Fortschrittsbalken aus Job-Threads zusätzlich in deren Log."""

    def __init__(self, real):
        self._real = real

    def write(self, s):
        sink = _capture.get(threading.get_ident())
        if sink is not None:
            try:
                sink.write(s)
            except Exception:
                pass
        return self._real.write(s)

    def flush(self):
        self._real.flush()

    def __getattr__(self, name):
        return getattr(self._real, name)


def _install_router() -> None:
    if not isinstance(sys.stdout, _Router):
        sys.stdout = _Router(sys.stdout)
    if not isinstance(sys.stderr, _Router):
        sys.stderr = _Router(sys.stderr)


def _prepare_job(job: dict, folder: Path, name: str, source: str, upload: str | None,
                 lyrics: str, language: str | None, model: str, meta: dict,
                 background: Path | None = None, align_now: bool = True) -> None:
    from ..cli import prepare, temp_dir

    tid = threading.get_ident()
    _capture[tid] = _JobLog(job)
    try:
        with _prepare_lock:
            job.update(status="running", message="Starte …")
            with temp_dir(folder) as tmp:
                proj, _ = prepare(source, lyrics, folder, tmp=tmp,
                                  language=language, model=model, meta=meta,
                                  align_now=align_now)
            if upload:                      # Datei in den Song-Ordner übernehmen
                src = Path(source)
                dest = folder / f"source{src.suffix.lower()}"
                shutil.move(str(src), dest)
                shutil.rmtree(src.parent, ignore_errors=True)
                proj.source = dest.name
                proj.save()
            if background:                  # Hintergrundbild übernehmen
                set_background(folder, background, move=True)
                shutil.rmtree(background.parent, ignore_errors=True)
                proj.save_meta()
        # Lyrics auch als Datei ablegen (wie im Terminal: lyrics/<name>.txt)
        LYRICS_DIR.mkdir(exist_ok=True)
        (LYRICS_DIR / f"{name}.txt").write_text(lyrics.strip() + "\n", encoding="utf-8")
        job.update(status="done", progress=1.0, message="Fertig", detail="",
                   words=len(proj.words), pending=not proj.words)
    except BaseException as exc:            # auch SystemExit
        shutil.rmtree(folder, ignore_errors=True)
        job.update(status="error", error=str(exc) or exc.__class__.__name__,
                   message="Fehler bei der Vorbereitung")
    finally:
        _capture.pop(tid, None)


# --------------------------------------------------------------------------- #
# Ausrichtung allein (nach dem Markieren der Bereiche „rein instrumental“)
# --------------------------------------------------------------------------- #
class AlignIn(BaseModel):
    model: str | None = None


@app.post("/api/projects/{name}/align")
def start_align(name: str, body: AlignIn | None = None):
    proj = _project(name)
    if not proj.lyrics.strip():
        raise HTTPException(400, "Projekt enthält keine Lyrics")
    if not proj.vocals.exists():
        raise HTTPException(400, "vocals.wav fehlt – ohne Gesangsspur geht die Ausrichtung nicht")
    model = (body.model if body else None) or None
    if model and model not in ("auto", "tiny", "base", "small", "medium", "large-v3"):
        raise HTTPException(400, "Unbekanntes Whisper-Modell")
    with _lock:
        if job := _busy(name):
            if job["kind"] == "align":
                return job
            raise HTTPException(409, f"„{name}“ wird gerade benutzt ({job['message']}) – "
                                     "bitte warten, bis der Job fertig ist")
        job = {"id": uuid.uuid4().hex[:8], "kind": "align", "project": name,
               "status": "waiting", "progress": 0.0, "step": 0,
               "message": "Wartet …", "detail": "", "log": [], "error": None,
               "steps": STEPS_ALIGN}
        _jobs[job["id"]] = job
    _install_router()
    threading.Thread(target=_align_job, args=(job, name, model), daemon=True).start()
    return job


def _align_job(job: dict, name: str, model: str | None) -> None:
    from ..cli import align_project, temp_dir

    tid = threading.get_ident()
    _capture[tid] = _JobLog(job)
    try:
        with _prepare_lock:
            job.update(status="running", message="Wörter ausrichten …")
            proj = _project(name)           # frisch laden: gerade markierte Bereiche
            if proj.words:                  # Neu ausrichten: bisherige Fassung sichern
                shutil.copyfile(proj.folder / PROJECT_FILE,
                                proj.folder / "project.vor-neuausrichtung.json")
            with temp_dir(proj.folder) as tmp:
                align_project(proj, tmp=tmp, model=model)
        job.update(status="done", progress=1.0, message="Fertig", detail="",
                   words=len(proj.words))
    except BaseException as exc:
        job.update(status="error", error=str(exc) or exc.__class__.__name__,
                   message="Fehler bei der Ausrichtung")
    finally:
        _capture.pop(tid, None)


# --------------------------------------------------------------------------- #
# Beenden (Knopf auf der Startseite)
# --------------------------------------------------------------------------- #
_server = None


@app.post("/api/shutdown")
def shutdown():
    """Beendet das Programm. Laufende Jobs werden dabei abgebrochen."""
    if _server is None:
        raise HTTPException(400, "Server nicht über 'ui' gestartet")
    print("Beendet über die Oberfläche.")
    threading.Timer(0.3, lambda: setattr(_server, "should_exit", True)).start()
    return {"ok": True}


def serve(host: str = "127.0.0.1", port: int = 8000) -> None:
    import uvicorn

    global _server
    _server = uvicorn.Server(uvicorn.Config(app, host=host, port=port, log_level="warning"))
    _server.run()
