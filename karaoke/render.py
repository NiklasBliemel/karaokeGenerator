"""
karaoke/render.py – rendert aus den Wortzeiten das fertige Karaoke-Video
(karaoke_video.mp4): abgedunkeltes Originalvideo (oder Hintergrundbild
background.* im Song-Ordner) + Karaoke-Text + Instrumental.

Gestaltung kommt aus config/config.json:
  colors.text_main    Textfarbe vor dem Singen
  colors.text_accent  Kontur
  colors.coloring     Textfarbe beim/nach dem Singen (fließende Füllung)
  colors.FX1 / FX2    Zusatzelemente (Countdown-Punkte: Füllung / Kontur)
  font                Dateiname (ohne Endung) in config/ oder Systemschrift
  size                Schriftgröße in px bei 1080p (wird mit der Auflösung skaliert)
                      oder "default"
  position.x / y1 / y2  Prozent: x von links, y von unten (y1 = obere, y2 = untere Zeile)
  max_line_num   Anzahl gleichzeitig sichtbarer Zeilen (aktuell 2)
  video_brightness      Helligkeit des Hintergrundvideos (1 = original, 0 = schwarz)
  audio                 "instrumental" (Standard) oder "original"

Ablauf: Zeilen wechseln zwischen oberem (y1) und unterem (y2) Platz. Jede Zeile
erscheint LEAD s bevor sie gesungen wird und färbt sich Wort für Wort fließend ein.
Vor Pausen ≥ COUNTDOWN_GAP s zeigt ein 3-2-1-Punkte-Countdown den Einsatz an.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFont

DEFAULT_SIZE_1080 = 72      # px bei 1080p – gut lesbar, passt für typische Zeilen
LEAD = 2.0                  # s: Zeile erscheint so lange vor dem ersten Wort
HOLD = 0.5                  # s: Zeile bleibt nach dem letzten Wort stehen
FADE = 0.25                 # s: Ein-/Ausblenden
COUNTDOWN_GAP = 5.0         # s: ab dieser Pause gibt es einen Countdown
COUNTDOWN_DOTS = 3          # Punkte (= Sekunden) vor dem Einsatz
MAX_WIDTH = 0.9             # Zeile darf max. 90 % der Bildbreite einnehmen
WORD_GAP = 0.18             # zusätzlicher Wortabstand (× Schriftgröße)
STROKE = 0.08               # Konturstärke (× Schriftgröße)
BACKING_SIZE = 0.55         # Hintergrundgesang unter der Zeile (× Schriftgröße)
DEFAULT_BRIGHTNESS = 0.5    # Helligkeit des Hintergrundvideos (1 = original, 0 = schwarz)


# --------------------------------------------------------------------------- #
# Stil
# --------------------------------------------------------------------------- #
def _rgb(hexstr: str) -> tuple[int, int, int]:
    h = hexstr.strip().lstrip("#")
    return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))  # type: ignore[return-value]


@dataclass
class Style:
    main: tuple
    accent: tuple
    coloring: tuple
    fx1: tuple
    fx2: tuple
    font_path: str | None
    font_name: str
    size_1080: float
    x: float
    y1: float
    y2: float
    slots: int
    brightness: float = DEFAULT_BRIGHTNESS
    audio: str = "instrumental"

    @classmethod
    def load(cls, path: Path) -> "Style":
        cfg = json.loads(path.read_text(encoding="utf-8-sig"))
        c = cfg.get("colors", {})
        pos = cfg.get("position", {})
        size = cfg.get("size", "default")
        font_name = cfg.get("font", "")
        font_path = find_font(font_name, path.parent)
        if not font_path:
            fallback = next((f for f in map(lambda n: find_font(n, path.parent), FALLBACK_FONTS)
                             if f), None)
            print(f"  Hinweis: Schrift '{font_name}' nicht gefunden (weder installiert noch "
                  f"in {path.parent}) – nutze {Path(fallback).name if fallback else 'Standardschrift'}.")
            font_path = fallback
        return cls(
            main=_rgb(c.get("text_main", "FFFFFF")),
            accent=_rgb(c.get("text_accent", "000000")),
            coloring=_rgb(c.get("coloring", "FF2828")),
            fx1=_rgb(c.get("FX1", "FFFFFF")),
            fx2=_rgb(c.get("FX2", "000000")),
            font_path=font_path,
            font_name=font_name,
            size_1080=DEFAULT_SIZE_1080 if str(size).lower() == "default" else float(size),
            x=float(pos.get("x", 50)) / 100,
            y1=float(pos.get("y1", 30)) / 100,
            y2=float(pos.get("y2", 20)) / 100,
            slots=int(cfg.get("max_line_num", 2)),
            brightness=float(cfg.get("video_brightness", DEFAULT_BRIGHTNESS)),
            audio=str(cfg.get("audio", "instrumental")).lower(),
        )

    def font(self, px: int) -> ImageFont.FreeTypeFont:
        if self.font_path:
            return ImageFont.truetype(self.font_path, px)
        return ImageFont.load_default(px)


FONT_EXTS = (".ttf", ".otf", ".ttc")
FALLBACK_FONTS = ("Arial Black", "Arial Bold", "Helvetica",          # Windows / macOS
                  # Linux (Ubuntu Bold ist dort inzwischen eine variable Schrift,
                  # die ohne Achsen-Einstellung nur Regular liefert)
                  "DejaVu Sans Bold", "Liberation Sans Bold",
                  "Arial", "DejaVu Sans")


def _font_dirs(config_dir: Path) -> list[Path]:
    """config/ zuerst, dann Benutzer- und Systemschriften (Windows/macOS/Linux)."""
    home = Path.home()
    dirs = [config_dir,
            # Windows (pro Benutzer installierte Schriften liegen in LOCALAPPDATA)
            Path(os.environ.get("LOCALAPPDATA", home / "AppData/Local")) / "Microsoft/Windows/Fonts",
            Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts",
            # macOS
            home / "Library/Fonts", Path("/Library/Fonts"), Path("/System/Library/Fonts"),
            # Linux
            home / ".local/share/fonts", home / ".fonts", Path("/usr/share/fonts")]
    return [d for d in dirs if d.is_dir()]


def find_font(name: str, config_dir: Path) -> str | None:
    """Sucht eine Schrift per Datei- oder Familienname, z.B. "Anton" findet
    Anton-Regular.ttf. Bevorzugt den Regular-Schnitt."""
    if not name:
        return None
    key = re.sub(r"[\s_-]", "", name).lower()
    files = [f for d in _font_dirs(config_dir) for f in d.rglob("*")
             if f.suffix.lower() in FONT_EXTS]

    def norm(s: str) -> str:
        return re.sub(r"[\s_-]", "", s).lower()

    # 1. Dateiname: exakt, dann "<name>-Regular", dann beginnt mit <name>
    for test in (lambda s: s == key, lambda s: s == key + "regular",
                 lambda s: s.startswith(key)):
        for f in files:
            if test(norm(f.stem)):
                return str(f)
    # 2. Familienname aus der Schriftdatei
    for f in files:
        try:
            family, sub = ImageFont.truetype(str(f), 10).getname()
        except OSError:
            continue
        if norm(family or "") == key and norm(sub or "") in ("regular", ""):
            return str(f)
    return None


# --------------------------------------------------------------------------- #
# Zeilen vorbereiten
# --------------------------------------------------------------------------- #
@dataclass
class Line:
    words: list            # [(text, start, end)]
    base: np.ndarray = None       # RGBA, ungesungen
    sung: np.ndarray = None       # RGBA, eingefärbt
    spans: list = field(default_factory=list)  # [(x0, x1, start, end)] in Bild-px
    left: int = 0          # Position im Frame
    top: int = 0
    appear: float = 0.0
    vanish: float = 0.0
    countdown: bool = False
    stanza: int = 0
    backing: str = ""      # Hintergrundgesang: klein, in Klammern, nicht eingefärbt
    main_h: int = 0        # Höhe der eigentlichen Zeile (ohne Hintergrundgesang)

    @property
    def start(self) -> float:
        return self.words[0][1]

    @property
    def end(self) -> float:
        return self.words[-1][2]


def group_lines(words) -> list[Line]:
    """Word-Objekte (mit .line_end) → Zeilen."""
    lines, cur = [], []
    for w in words:
        cur.append((w.text, w.start, w.end))
        if w.line_end:
            lines.append(Line(cur, stanza=getattr(w, "stanza", 0),
                              backing=getattr(w, "backing", "") or ""))
            cur = []
    if cur:
        lines.append(Line(cur, stanza=getattr(words[-1], "stanza", 0)))
    return lines


def render_line(line: Line, style: Style, W: int, H: int) -> None:
    scale = H / 1080
    px = max(8, round(style.size_1080 * scale))
    texts = [t for t, _, _ in line.words]

    def layout(font, px):
        """x-Position jedes Worts; Wortabstand = Leerzeichen + WORD_GAP·Größe."""
        gap = font.getlength(" ") + px * WORD_GAP
        xs, x = [], 0.0
        for t in texts:
            xs.append(x)
            x += font.getlength(t) + gap
        return xs, x - gap

    font = style.font(px)
    xs, width = layout(font, px)
    # Zu lange Zeilen verkleinern, bis sie in MAX_WIDTH passen
    while px > 8 and width + px * 0.2 > W * MAX_WIDTH:
        px = int(px * 0.95)
        font = style.font(px)
        xs, width = layout(font, px)
    stroke = max(1, round(px * STROKE))
    pad = stroke + 4
    asc, desc = font.getmetrics()
    main_w = int(width) + 2 * pad
    main_h = asc + desc + 2 * pad
    # Hintergrundgesang: kleiner, mittig unter der Zeile, in beiden Bildern in
    # der Grundfarbe – die fließende Füllung färbt ihn also nie ein
    bfont = bw = bh = bstroke = None
    if line.backing:
        bpx = max(8, round(px * BACKING_SIZE))
        bfont = style.font(bpx)
        btext = f"({line.backing})"
        while bpx > 8 and bfont.getlength(btext) > W * MAX_WIDTH:
            bpx = int(bpx * 0.95)
            bfont = style.font(bpx)
        bstroke = max(1, round(bpx * STROKE))
        basc, bdesc = bfont.getmetrics()
        bw = int(bfont.getlength(btext)) + 2 * (bstroke + 4)
        bh = basc + bdesc + 2 * (bstroke + 2)
    w = max(main_w, bw or 0)
    h = main_h + (bh or 0)
    ox = (w - main_w) // 2                  # Hauptzeile mittig, falls der Zusatz breiter ist

    imgs = []
    for fill in (style.main, style.coloring):
        img = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        draw = ImageDraw.Draw(img)
        for t, x in zip(texts, xs):
            draw.text((ox + pad + x, pad), t, font=font, fill=fill + (255,),
                      stroke_width=stroke, stroke_fill=style.accent + (255,))
        if bfont:
            draw.text(((w - bw) // 2 + bstroke + 4, main_h - pad // 2), btext, font=bfont,
                      fill=style.main + (255,), stroke_width=bstroke,
                      stroke_fill=style.accent + (255,))
        imgs.append(np.asarray(img).copy())
    line.base, line.sung = imgs
    line.main_h = main_h

    # Pixelbereich jedes Worts (inkl. Kontur) für die fließende Füllung
    for (t, s, e), x in zip(line.words, xs):
        line.spans.append((ox + pad + x - stroke, ox + pad + x + font.getlength(t) + stroke, s, e))


def schedule(lines: list[Line], style: Style, W: int, H: int) -> None:
    """Platz, Ein-/Ausblendzeit und Countdown je Zeile.

    Innerhalb einer Strophe wechseln die Zeilen zwischen oben (y1) und unten
    (y2). Jede Strophe beginnt oben, und ihre erste Zeile erscheint erst, wenn
    alle Zeilen der vorherigen Strophe verschwunden sind – Strophen mischen sich
    nicht auf dem Bildschirm."""
    ys = [style.y1, style.y2]
    n = max(1, min(style.slots, len(ys)))
    # Hintergrundgesang hängt unter der Zeile: obere Zeile so weit anheben,
    # dass er nicht in die untere ragt
    extra = max((ln.base.shape[0] - ln.main_h for ln in lines), default=0)
    if extra and n > 1:
        ys[0] += extra / H
    # Position innerhalb der Strophe und erste Zeile der jeweils nächsten Strophe
    starts = [i for i in range(len(lines)) if i == 0 or lines[i].stanza != lines[i - 1].stanza]
    pos = [i - max(s for s in starts if s <= i) for i in range(len(lines))]
    next_stanza = [next((s for s in starts if s > i), None) for i in range(len(lines))]

    for i, ln in enumerate(lines):
        h, w = ln.base.shape[:2]
        ln.left = round(W * style.x - w / 2)
        ln.top = round(H * (1 - ys[pos[i] % n]) - (ln.main_h or h) / 2)
        # Ausblenden: wenn die Nachfolgezeile auf demselben Platz (gleiche
        # Strophe) bzw. die neue Strophe vorbereitet wird
        same = i + n < len(lines) and lines[i + n].stanza == ln.stanza
        repl = lines[i + n] if same else (lines[next_stanza[i]] if next_stanza[i] is not None else None)
        ln.vanish = ln.end + HOLD
        if repl:
            ln.vanish = max(ln.end, min(ln.vanish, repl.start - LEAD))
    for i, ln in enumerate(lines):
        ln.appear = max(0.0, ln.start - LEAD)
        if pos[i] == 0:      # neue Strophe: Bildschirm muss frei sein
            if i > 0:
                ln.appear = max(ln.appear, max(l.vanish for l in lines[max(0, i - n):i]))
        else:
            first_i = i - pos[i]
            ln.appear = max(ln.appear, lines[first_i].appear)
            if pos[i] >= n:
                ln.appear = max(ln.appear, lines[i - n].vanish)
        prev_end = lines[i - 1].end if i > 0 else 0.0
        ln.countdown = ln.start - prev_end >= COUNTDOWN_GAP


# --------------------------------------------------------------------------- #
# Frames
# --------------------------------------------------------------------------- #
def _blit(canvas: np.ndarray, img: np.ndarray, left: int, top: int, alpha: float) -> None:
    H, W = canvas.shape[:2]
    h, w = img.shape[:2]
    x0, y0 = max(0, left), max(0, top)
    x1, y1 = min(W, left + w), min(H, top + h)
    if x0 >= x1 or y0 >= y1:
        return
    src = img[y0 - top:y1 - top, x0 - left:x1 - left]
    if alpha < 1:
        src = src.copy()
        src[..., 3] = (src[..., 3] * alpha).astype(np.uint8)
    dst = canvas[y0:y1, x0:x1]
    mask = src[..., 3] >= dst[..., 3]
    dst[mask] = src[mask]


def _fill_x(line: Line, t: float) -> float:
    fx = 0.0
    for x0, x1, s, e in line.spans:
        if t < s:
            break
        fx = x1 if t >= e or e <= s else x0 + (x1 - x0) * (t - s) / (e - s)
    return fx


def _dots(style: Style, H: int) -> np.ndarray:
    r = max(4, round(style.size_1080 * H / 1080 * 0.14))
    b = max(1, round(r * 0.35))
    d = 2 * (r + b)
    gap = round(r * 1.2)
    img = Image.new("RGBA", (COUNTDOWN_DOTS * d + (COUNTDOWN_DOTS - 1) * gap, d), (0, 0, 0, 0))
    dr = ImageDraw.Draw(img)
    for k in range(COUNTDOWN_DOTS):
        x = k * (d + gap)
        dr.ellipse((x + b // 2, b // 2, x + d - b // 2, d - b // 2),
                   fill=style.fx1 + (255,), outline=style.fx2 + (255,), width=b)
    return np.asarray(img).copy(), d + gap


def render_frame(canvas: np.ndarray, t: float, lines: list[Line],
                 dots: tuple, style: Style) -> None:
    canvas[:] = 0
    dots_img, step = dots
    for ln in lines:
        # FX: Countdown-Punkte über dem Zeilenanfang, einer verschwindet pro Sekunde
        if ln.countdown and ln.start - COUNTDOWN_DOTS <= t < ln.start:
            n = min(COUNTDOWN_DOTS, int(np.ceil(ln.start - t)))
            sub = dots_img[:, : n * step - (step - dots_img.shape[0])]
            _blit(canvas, sub, ln.left + 4, ln.top - dots_img.shape[0] - 4, 1.0)
        if not (ln.appear <= t < ln.vanish):
            continue
        a = min(1.0, (t - ln.appear) / FADE, (ln.vanish - t) / FADE)
        img = ln.base
        fx = int(round(_fill_x(ln, t)))
        if fx > 0:
            img = ln.base.copy()
            img[:, :fx] = ln.sung[:, :fx]
        _blit(canvas, img, ln.left, ln.top, max(0.0, a))


def probe(path: Path) -> dict:
    """Breite, Höhe, Framerate, Dauer und ob überhaupt ein Bild vorhanden ist
    (bei Audiodateien wird ein schwarzes 1080p-Bild verwendet)."""
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries",
         "stream=codec_type,width,height,r_frame_rate:stream_disposition=attached_pic"
         ":format=duration", "-of", "json", str(path)],
        capture_output=True, text=True, check=True).stdout
    info = json.loads(out)
    video = next((s for s in info.get("streams", []) if s.get("codec_type") == "video"
                  and not s.get("disposition", {}).get("attached_pic")), None)
    res = {"duration": float(info["format"]["duration"]), "has_video": bool(video),
           "w": 1920, "h": 1080, "rate": "25"}
    if video:
        res.update(w=int(video["width"]), h=int(video["height"]), rate=video["r_frame_rate"])
    return res


def pick_encoder(use_gpu: bool) -> list[str]:
    """Schnellster funktionierender H.264-Encoder: NVIDIA (NVENC), Apple
    (VideoToolbox), sonst x264 auf der CPU. Jeder Kandidat wird kurz getestet."""
    available = subprocess.run(["ffmpeg", "-hide_banner", "-encoders"],
                               capture_output=True, text=True).stdout
    candidates = []
    if use_gpu and "h264_nvenc" in available:
        candidates.append(["-c:v", "h264_nvenc", "-preset", "p5", "-rc", "vbr",
                           "-cq", "23", "-b:v", "0"])
    if sys.platform == "darwin" and "h264_videotoolbox" in available:
        candidates.append(["-c:v", "h264_videotoolbox", "-q:v", "55"])
    candidates.append(["-c:v", "libx264", "-preset", "veryfast", "-crf", "20"])
    for enc in candidates:
        test = subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i",
                               "color=s=640x360:d=0.2", *enc, "-f", "null", "-"],
                              capture_output=True)
        if test.returncode == 0:
            return enc
    return candidates[-1]


def wants_original_audio(style_path: Path) -> bool:
    """config.json: "audio": "original" → Tonspur aus der Quelle statt Instrumental."""
    try:
        cfg = json.loads(style_path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return False
    return str(cfg.get("audio", "instrumental")).lower() == "original"


def render_video(words, out: Path, style_path: Path, media: Path | None,
                 audio: Path | None, use_gpu: bool = False, progress=None,
                 metadata: dict | None = None, background: Path | None = None) -> None:
    """Rendert karaoke_video.mp4: abgedunkeltes Originalvideo + Karaoke-Text.
    Python zeichnet nur den schmalen Textstreifen; ffmpeg dunkelt ab, legt den
    Streifen drüber und kodiert – das Originalvideo wird nie in Python geladen.
    background: optional, Standbild statt des Videos (1080p, bildfüllend
    zugeschnitten); media darf dann fehlen, wenn audio (Instrumental) da ist.
    progress: optional, wird mit dem Fortschritt 0…1 aufgerufen.
    metadata: optional, z.B. title/artist – wird in die MP4-Datei geschrieben."""
    style = Style.load(style_path)
    print(f"  Schrift: {Path(style.font_path).name if style.font_path else 'Standard'}")
    if media is None and (audio is None or background is None):
        raise ValueError("render_video: ohne Quelle braucht es Hintergrundbild und Instrumental")
    info = probe(media if media is not None else audio)
    if background is not None:          # Standbild: immer 1080p, 25 fps
        info.update(w=1920, h=1080, rate="25")
    W, H, rate, duration = info["w"], info["h"], info["rate"], info["duration"]
    num, _, den = rate.partition("/")
    fps = float(num) / float(den or 1)

    lines = group_lines(words)
    for ln in lines:
        render_line(ln, style, W, H)
    schedule(lines, style, W, H)
    dots = _dots(style, H)

    # Nur der Bereich, in dem Text/Punkte vorkommen, wird gezeichnet und übertragen
    band_top = max(0, min(ln.top - dots[0].shape[0] - 8 for ln in lines) // 2 * 2)
    band_bot = min(H, -(-max(ln.top + ln.base.shape[0] for ln in lines) // 2) * 2)
    for ln in lines:
        ln.top -= band_top
    band_h = band_bot - band_top

    b = min(1.0, max(0.0, style.brightness))
    darken = (f"lutyuv=y='16+(val-16)*{b}':u='128+(val-128)*{b}':v='128+(val-128)*{b}'"
              if b < 1 else "null")
    fit = ""
    if background is not None:
        src = ["-loop", "1", "-framerate", rate, "-t", f"{duration:.3f}", "-i", str(background)]
        fit = (f"scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},"
               "setsar=1,")
    elif info["has_video"]:
        src = ["-i", str(media)]
    else:
        src = ["-f", "lavfi", "-i", f"color=c=black:s={W}x{H}:r={rate}:d={duration}"]
    # Tonspur: Instrumental (Standard) oder Originalton laut config.json
    if audio is not None and (style.audio != "original" or media is None):
        audio_in, audio_map = ["-i", str(audio)], ["-map", "2:a"]
    elif info["has_video"] and background is None:
        audio_in, audio_map = [], ["-map", "0:a?"]
    else:  # Standbild bzw. reine Audiodatei: Ton kommt aus der Quelldatei
        audio_in, audio_map = ["-i", str(media)], ["-map", "2:a"]

    enc = pick_encoder(use_gpu)
    n_frames = int(np.ceil(duration * fps))
    print(f"Rendere Karaoke-Video ({W}x{H}, {fps:g} fps, Helligkeit {b:g}, "
          + (f"Hintergrund {background.name}, " if background is not None else "") +
          f"Encoder {enc[1]}) …")
    cmd = ["ffmpeg", "-y", "-loglevel", "error", *src,
           "-f", "rawvideo", "-pix_fmt", "rgba", "-s", f"{W}x{band_h}", "-r", rate, "-i", "-",
           *audio_in,
           "-filter_complex",
           f"[0:v]{fit}setpts=PTS-STARTPTS,{darken}[bg];[1:v]setpts=PTS-STARTPTS[txt];"
           f"[bg][txt]overlay=0:{band_top}:eof_action=pass:format=auto,format=yuv420p[v]",
           "-map", "[v]", *audio_map, *enc, "-c:a", "aac", "-b:a", "192k",
           *[a for k, v in (metadata or {}).items() if v for a in ("-metadata", f"{k}={v}")],
           "-movflags", "+faststart", str(out)]
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE)
    canvas = np.zeros((band_h, W, 4), dtype=np.uint8)
    try:
        for f in range(n_frames):
            render_frame(canvas, f / fps, lines, dots, style)
            proc.stdin.write(canvas.tobytes())
            if f % int(fps * 20) == 0:
                print(f"  {f / fps:6.0f} s / {duration:.0f} s", flush=True)
            if progress and f % int(fps) == 0:
                progress(f / max(1, n_frames))
    except BrokenPipeError:
        pass
    finally:
        try:
            proc.stdin.close()
        except BrokenPipeError:
            pass
        if proc.wait() != 0:
            raise RuntimeError("ffmpeg konnte das Karaoke-Video nicht schreiben")
