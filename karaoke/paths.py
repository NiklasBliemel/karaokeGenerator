"""Ordner und Konfiguration."""

from __future__ import annotations

import json
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
LYRICS_DIR = BASE_DIR / "lyrics"
WORK_DIR = BASE_DIR / "work"
MODELS_DIR = BASE_DIR / "models"
CONFIG_FILE = BASE_DIR / "config" / "config.json"
DEFAULT_END_OF_LINE = "&"   # Zeilenende-Marker in der SRT, falls config.json keinen nennt


def load_config(path: Path = CONFIG_FILE) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {}


def end_of_line(path: Path = CONFIG_FILE) -> str:
    """Zeilenende-Marker aus config.json ("end_of_line"), sonst Standard."""
    return str(load_config(path).get("end_of_line", DEFAULT_END_OF_LINE))


def pick_workdir(name: str, reuse: bool, base: Path = WORK_DIR) -> Path:
    """work/<name>, bei Dopplung work/<name>_v2, _v3, … – mit reuse die neueste."""
    versions = [base / name] + [base / f"{name}_v{i}" for i in range(2, 1000)]
    existing = [v for v in versions if v.exists()]
    if reuse and existing:
        return existing[-1]
    return versions[len(existing)] if existing else versions[0]


def find_project_dir(name: str, base: Path = WORK_DIR) -> Path:
    """Ordner eines Songs: Pfad, Ordnername in work/ oder neueste Version davon."""
    p = Path(name).expanduser()
    if p.is_dir():
        return p
    d = pick_workdir(name, reuse=True, base=base)
    if not d.is_dir():
        raise SystemExit(f"Kein Song-Ordner '{name}' in {base}")
    return d
