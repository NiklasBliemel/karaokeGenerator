"""Audio und Video beschaffen, Gesang vom Instrumental trennen."""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

from .paths import MODELS_DIR

SAMPLE_RATE = 44100
ROFORMER_MODEL = "model_bs_roformer_ep_317_sdr_12.9755.ckpt"


def resolve_device(device: str = "auto") -> str:
    """'auto' → 'cuda', wenn eine NVIDIA-GPU nutzbar ist, sonst 'cpu'."""
    if device != "auto":
        return device
    import torch
    return "cuda" if torch.cuda.is_available() else "cpu"


def device_name(device: str) -> str:
    if device == "cuda":
        import torch
        return f"GPU ({torch.cuda.get_device_name(0)})"
    return device


def free_memory() -> None:
    """Modelle aus RAM/VRAM entfernen, bevor das nächste geladen wird."""
    import gc

    gc.collect()
    try:
        import torch
        if torch.cuda.is_available():
            torch.cuda.empty_cache()
    except ImportError:
        pass


BOT_HINT = ("YouTube verlangt eine Anmeldung („Sign in to confirm you're not a bot“). "
            "Abhilfe: in config/config.json \"youtube_cookies\": \"chrome\" (oder safari/"
            "firefox) eintragen – dann nutzt yt-dlp die YouTube-Anmeldung dieses Browsers – "
            "oder später erneut versuchen.")


def ytdlp_auth() -> list[str]:
    """config.json "youtube_cookies": Browsername (chrome, safari, firefox, …) →
    yt-dlp nutzt dessen YouTube-Anmeldung; ein Pfad zu einer cookies.txt geht auch."""
    from .paths import CONFIG_FILE, load_config

    value = str(load_config().get("youtube_cookies") or "").strip()
    if not value:
        return []
    path = Path(value).expanduser()
    if not path.is_absolute():
        path = CONFIG_FILE.parent / path
    if path.suffix == ".txt" and path.is_file():
        return ["--cookies", str(path)]
    return ["--cookies-from-browser", value]


def fetch_media(source: str, tmp: Path) -> Path:
    """Gibt die Quelldatei zurück: eine lokale Video-/Audiodatei direkt, eine
    YouTube-URL wird per yt-dlp als MP4 in den temporären Ordner geladen."""
    local = Path(source).expanduser()
    if local.is_file():
        print(f"Nutze lokale Datei {local.name}")
        return local.resolve()
    media = tmp / "video.mp4"
    print("Lade Video mit yt-dlp …")
    auth = ytdlp_auth()
    if auth:
        print(f"  mit YouTube-Anmeldung aus {auth[1]}")
    proc = subprocess.run(
        [sys.executable, "-m", "yt_dlp", "--no-playlist", "--quiet", "--progress", *auth,
         "-f", "bv*+ba/b", "-S", "vcodec:h264,ext:mp4:m4a",
         "--merge-output-format", "mp4", "--write-info-json", "-o", str(media), source],
        stderr=subprocess.PIPE, text=True, errors="replace",
    )
    if proc.returncode != 0:
        err = proc.stderr.strip()
        print(err[-2000:], file=sys.stderr)
        if "not a bot" in err or "Sign in to confirm" in err:
            raise RuntimeError(BOT_HINT)
        if auth and "cookie" in err.lower():
            raise RuntimeError(f"yt-dlp konnte die Browser-Anmeldung ({auth[1]}) nicht lesen: "
                               f"{err.splitlines()[-1][:300]}")
        raise RuntimeError("yt-dlp konnte das Video nicht laden – Link prüfen "
                           f"({err.splitlines()[-1][:300] if err else 'keine Details'})")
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


def separate_vocals(audio: Path, workdir: Path, device: str, method: str = "auto") -> None:
    """Schreibt vocals.wav (Gesang) und instrumental.wav (Musik ohne Gesang).
    method: roformer (beste Qualität, braucht GPU), demucs (schneller auf CPU)
    oder auto (GPU → roformer, sonst demucs)."""
    if method == "auto":
        method = "roformer" if device == "cuda" else "demucs"
    if method == "roformer":
        _separate_roformer(audio, workdir)
    else:
        _separate_demucs(audio, workdir, device)
    free_memory()


def _separate_roformer(audio: Path, workdir: Path) -> None:
    """BS-RoFormer: deutlich sauberere Trennung als Demucs, braucht aber eine GPU,
    um schnell zu sein (CPU: >10 Min. pro Song)."""
    print("Trenne Gesang mit BS-RoFormer …")
    from audio_separator.separator import Separator

    sep = Separator(output_dir=str(workdir), output_format="WAV",
                    model_file_dir=str(MODELS_DIR))
    sep.load_model(ROFORMER_MODEL)
    sep.separate(str(audio), custom_output_names={
        "Vocals": "vocals", "Instrumental": "instrumental"})


def _separate_demucs(audio: Path, workdir: Path, device: str) -> None:
    print("Trenne Gesang mit Demucs (htdemucs) …")
    import types

    import numpy as np
    import soundfile as sf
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
# Titel / Interpret vorschlagen
# --------------------------------------------------------------------------- #
_NOISE_RE = re.compile(
    r"\s*[\(\[][^\)\]]*(official|video|audio|lyrics?|hd|4k|remaster|visuali[sz]er|"
    r"musikvideo|clip)[^\)\]]*[\)\]]", re.I)


def mix_vocal_ranges(instrumental: Path, vocals: Path, ranges, out: Path,
                     fade: float = 0.05, gain: float = 0.0) -> Path:
    """Instrumental + Gesangsspur in den Bereichen „rein instrumental“ voll
    (mit kurzen Blenden), sonst mit Lautstärke gain (0 = stumm, 1 = voll) → out.
    So bleibt z.B. Summen im Karaoke-Ton hörbar."""
    import numpy as np
    import soundfile as sf

    inst, sr = sf.read(str(instrumental), dtype="float32", always_2d=True)
    voc, sr_v = sf.read(str(vocals), dtype="float32", always_2d=True)
    if sr_v != sr:
        raise RuntimeError("Gesang und Instrumental haben unterschiedliche Abtastraten")
    if voc.shape[1] != inst.shape[1]:
        voc = np.repeat(voc.mean(1, keepdims=True), inst.shape[1], axis=1)
    n = min(len(inst), len(voc))
    env = np.full(n, gain, dtype=np.float32)
    t = np.arange(n, dtype=np.float32) / sr
    for a, b in ranges:
        env = np.maximum(env, np.clip(np.minimum((t - a) / fade + 0.5, (b - t) / fade + 0.5), 0, 1))
    mix = inst.copy()
    mix[:n] += voc[:n] * env[:, None]
    sf.write(str(out), mix, sr, subtype="FLOAT")
    return out


def mute_ranges(audio: Path, ranges, out: Path, fade: float = 0.05) -> Path:
    """Tonspur mit stumm geschalteten Bereichen (kurze Blenden) → out."""
    import numpy as np
    import soundfile as sf

    data, sr = sf.read(str(audio), dtype="float32", always_2d=True)
    t = np.arange(len(data), dtype=np.float32) / sr
    env = np.ones(len(data), dtype=np.float32)
    for a, b in ranges:
        env = np.minimum(env, 1 - np.clip(np.minimum((t - a) / fade + 0.5, (b - t) / fade + 0.5), 0, 1))
    sf.write(str(out), data * env[:, None], sr, subtype="FLOAT")
    return out


def suggest_meta(info: dict) -> dict:
    """Titel/Interpret aus YouTube-Angaben (yt-dlp-JSON) oder Datei-Tags ableiten."""
    title = (info.get("track") or "").strip()
    artists = info.get("artists") or []
    artist = (artists[0] if len(artists) == 1 else
              info.get("artist") or info.get("creator") or "").replace("，", ", ").strip()
    raw = (info.get("title") or "").strip()
    if not title:
        clean = _NOISE_RE.sub("", raw).strip()
        for sep in (" - ", " – ", " — "):
            if sep in clean and not artist:
                artist, title = (x.strip() for x in clean.split(sep, 1))
                break
        title = title or clean
    if not artist:
        up = (info.get("uploader") or info.get("channel") or "").strip()
        artist = re.sub(r"\s*-\s*Topic$", "", up)
    year = info.get("release_year")         # Upload-Jahr wäre bei alten Liedern falsch
    return {
        "title": title, "artist": artist, "album": (info.get("album") or "").strip(),
        "year": str(year or ""), "source_title": raw or None,
        "channel": info.get("channel") or info.get("uploader"),
        "duration": info.get("duration"),
    }


def source_info(source: str) -> dict:
    """Angaben zu einem YouTube-Link (ohne Download) oder einer lokalen Datei."""
    local = Path(source).expanduser()
    if local.is_file():
        out = subprocess.run(["ffprobe", "-v", "error", "-show_entries",
                              "format=duration:format_tags", "-of", "json", str(local)],
                             capture_output=True, text=True)
        fmt = json.loads(out.stdout or "{}").get("format", {})
        tags = {k.lower(): v for k, v in (fmt.get("tags") or {}).items()}
        info = {"track": tags.get("title"), "artist": tags.get("artist"),
                "album": tags.get("album"), "release_year": (tags.get("date") or "")[:4] or None,
                "title": tags.get("title") or local.stem.replace("_", " "),
                "duration": float(fmt["duration"]) if fmt.get("duration") else None}
        return suggest_meta(info)
    out = subprocess.run(
        [sys.executable, "-m", "yt_dlp", "--no-playlist", "--skip-download", "--no-warnings",
         *ytdlp_auth(), "--dump-single-json", source],
        capture_output=True, text=True, timeout=60)
    if out.returncode != 0 or not out.stdout.strip():
        raise RuntimeError("Keine Angaben zum Video gefunden – Link prüfen")
    return suggest_meta(json.loads(out.stdout))
