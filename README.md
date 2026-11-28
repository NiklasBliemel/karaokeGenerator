# Karaoke Generator

Erzeugt aus einem YouTube-Link und einer Lyrics-Datei eine **wortgenaue SRT-Untertiteldatei** für Karaoke-Videos – ein Untertitel-Eintrag pro Wort, am Ende jeder Zeile wird ein `?` angehängt (Marker für die Weiterverarbeitung im Schnittprogramm).

## Funktionsweise

1. **yt-dlp** lädt das Video als MP4 (H.264 – läuft problemlos in DaVinci Resolve)
2. **Demucs** trennt den Gesang vom Instrumental
3. **stable-ts / Whisper** legt die Lyrics per *Forced Alignment* an die Gesangsspur an – der Text wird also nicht transkribiert, sondern nur zeitlich eingeordnet
4. Ausgabe als SRT

Alles läuft lokal und kostenlos.

## Installation

Benötigt werden **uv** (Python-Paketmanager), **ffmpeg** und **git**.

### Windows (PowerShell)

```powershell
winget install astral-sh.uv
winget install Gyan.FFmpeg
winget install Git.Git
```

Danach das Terminal **neu öffnen**, damit die Programme gefunden werden. Dann:

```powershell
git clone https://github.com/NiklasBliemel/karaokeGenerator.git
cd karaokeGenerator
uv sync
```

`uv sync` installiert automatisch die passende Python-Version und alle Bibliotheken (ca. 1–2 GB, einmalig).

### macOS

```bash
brew install uv ffmpeg
git clone https://github.com/NiklasBliemel/karaokeGenerator.git
cd karaokeGenerator
uv sync
```

## Benutzung

1. Lyrics als `.txt` (UTF-8) in den Ordner `lyrics/` legen (bleibt lokal, wird nicht mit GitHub geteilt) – **eine Zeile pro Vers**. Leerzeilen und Abschnittsmarker wie `[Refrain]` werden ignoriert. Wiederholte Refrains müssen auch im Text wiederholt stehen.
2. Im Projektordner ausführen (Link immer in Anführungszeichen):

```
uv run karaoke_srt.py "https://youtu.be/VIDEO_ID" songname -l de
```

`songname` ist der Dateiname aus `lyrics/` (mit oder ohne `.txt`); ein vollständiger Pfad geht auch.

Ergebnis in `work/songname/` (bei erneutem Lauf `songname_v2`, `_v3`, …):

| Datei | Inhalt |
|---|---|
| `songname.mp4` | Originalvideo |
| `songname.srt` | wortgenaue Untertitel |
| `audio.wav` / `vocals.wav` | Audio und abgetrennter Gesang |

### Optionen

| Option | Wirkung |
|---|---|
| `-l de` | Sprache (weglassen = automatisch) |
| `--reuse` | neuesten Ordner wiederverwenden (kein Download/Trennung, SRT in Sekunden neu) |
| `--offset 0.2` | alle Zeiten um 0,2 s verschieben (negativ = früher) |
| `--strip-punct` | Satzzeichen entfernen (`Krieg!?` → `Krieg?`) |
| `-m large-v3` | genaueres, langsameres Whisper-Modell (Standard: `medium`) |
| `--marker "¶"` | anderer Zeilenende-Marker statt `?` |
| `--device cuda` | NVIDIA-GPU nutzen (siehe unten) |
| `--no-separate` | Gesangstrennung überspringen |

Alle Optionen: `uv run karaoke_srt.py --help`

### NVIDIA-GPU unter Windows (optional)

Standardmäßig läuft alles auf der CPU (ein Song dauert dann einige Minuten). Mit einer NVIDIA-Grafikkarte geht es deutlich schneller, wenn die CUDA-Version von PyTorch installiert wird:

```powershell
uv pip install torch torchaudio --index-url https://download.pytorch.org/whl/cu128 --reinstall
uv run --no-sync karaoke_srt.py "https://youtu.be/VIDEO_ID" songname -l de --device cuda
```

(`--no-sync` verhindert, dass uv wieder die CPU-Version installiert.)
