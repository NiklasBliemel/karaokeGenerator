# Karaoke Generator

Erzeugt aus einem YouTube-Link und einer Lyrics-Datei eine **wortgenaue SRT-Untertiteldatei** für Karaoke-Videos – ein Untertitel-Eintrag pro Wort, am Ende jeder Zeile wird ein `?` angehängt (Marker für die Weiterverarbeitung im Schnittprogramm).

## Funktionsweise

1. **yt-dlp** lädt das Video als MP4 (H.264 – läuft problemlos in DaVinci Resolve)
2. **BS-RoFormer** (mit NVIDIA-GPU) bzw. **Demucs** (ohne GPU) trennt Gesang und Instrumental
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
| `audio.wav` | Original-Audio (mit Gesang) |
| `instrumental.wav` | Musik ohne Gesang – fürs Karaoke-Video |
| `vocals.wav` | abgetrennter Gesang (wird fürs Timing verwendet) |

### Optionen

| Option | Wirkung |
|---|---|
| `-l de` | Sprache (weglassen = automatisch) |
| `--reuse` | neuesten Ordner wiederverwenden (kein Download/Trennung, SRT in Sekunden neu) |
| `--offset 0.2` | alle Zeiten um 0,2 s verschieben (negativ = früher) |
| `--strip-punct` | Satzzeichen entfernen (`Krieg!?` → `Krieg?`) |
| `-m large-v3` | genaueres, langsameres Whisper-Modell (Standard: `medium`) |
| `--marker "¶"` | anderer Zeilenende-Marker statt `?` |
| `--device cpu` | GPU nicht nutzen (Standard: automatisch) |
| `--separator roformer` / `demucs` | Trennverfahren erzwingen (Standard: GPU → roformer, sonst demucs) |
| `--no-separate` | Gesangstrennung überspringen |

Alle Optionen: `uv run karaoke_srt.py --help`

### Gesangstrennung

| Verfahren | Qualität | Dauer pro Song |
|---|---|---|
| `roformer` (BS-RoFormer) | sehr gut, Musik bleibt weitgehend erhalten | GPU: ca. 30–60 s · Mac/CPU: ca. 10 min |
| `demucs` (htdemucs) | gut, etwas mehr Artefakte | CPU: ca. 1–2 min |

Beim ersten RoFormer-Lauf wird das Modell (ca. 640 MB) in `models/` geladen.

### NVIDIA-GPU

Unter Windows installiert `uv sync` automatisch PyTorch mit CUDA-Unterstützung. Das Programm erkennt eine NVIDIA-Grafikkarte selbst und nutzt sie (Ausgabe: `Gerät: GPU (…)`); ohne GPU läuft es auf der CPU. Erzwingen lässt sich das mit `--device cpu` bzw. `--device cuda`.

Voraussetzung ist ein aktueller NVIDIA-Treiber (über GeForce Experience bzw. die NVIDIA App aktualisieren).
