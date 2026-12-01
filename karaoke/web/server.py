"""Web-Oberfläche: Song-Liste, Editor für die Wortzeiten, Rendern mit Download.

Start:  uv run karaoke.py ui            (nur auf diesem Rechner erreichbar)
        uv run karaoke.py ui --lan      (auch von anderen Rechnern im Heimnetz)
"""

from __future__ import annotations

import threading
import time
import uuid
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from ..paths import CONFIG_FILE, WORK_DIR, load_config
from ..project import PROJECT_FILE, Project

STATIC = Path(__file__).parent / "static"
FRAME = 0.02            # s: Auflösung der Lautstärkekurve (wie in align.py)

app = FastAPI(title="Karaoke Generator")
app.mount("/static", StaticFiles(directory=STATIC), name="static")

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
            out.append({
                "name": d.name,
                "modified": max(f.stat().st_mtime for f in d.iterdir()) if any(d.iterdir()) else 0,
                "has_video": video.exists(),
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
        "lyrics": proj.lyrics,
        "words": [w.__dict__ for w in proj.words],
        "has_video": proj.video_path.exists(),
        "tracks": [t for t in ("vocals", "instrumental") if (proj.folder / f"{t}.wav").exists()],
    }


class WordIn(BaseModel):
    text: str
    start: float
    end: float


class WordsIn(BaseModel):
    words: list[WordIn]


@app.put("/api/projects/{name}/words")
def save_words(name: str, body: WordsIn):
    """Speichert die Wortzeiten (und korrigierte Schreibweisen). Zeilen- und
    Strophenstruktur bleiben wie im Projekt."""
    from ..paths import end_of_line

    proj = _project(name)
    if len(body.words) != len(proj.words):
        raise HTTPException(400, "Wortanzahl passt nicht zum Projekt")
    for w, new in zip(proj.words, body.words):
        text = new.text.strip()
        if text and " " not in text:
            w.text = text
        w.start = max(0.0, new.start)
        w.end = max(w.start + 0.01, new.end)
    proj.lyrics = proj.lyrics_from_words()
    proj.save()
    proj.export_srt(end_of_line())
    return {"ok": True, "saved": time.time()}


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
    return FileResponse(path, media_type="video/mp4", filename=f"{name}.mp4")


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
        for job in _jobs.values():
            if job["project"] == name and job["status"] == "running":
                return job
        job = {"id": uuid.uuid4().hex[:8], "project": name, "status": "running",
               "progress": 0.0, "message": "Starte …", "error": None}
        _jobs[job["id"]] = job
    threading.Thread(target=_render_job, args=(job, proj), daemon=True).start()
    return job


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


def serve(host: str = "127.0.0.1", port: int = 8000) -> None:
    import uvicorn

    uvicorn.run(app, host=host, port=port, log_level="warning")
