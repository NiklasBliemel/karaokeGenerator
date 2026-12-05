# Karaoke Generator

Erzeugt aus einem YouTube-Link (oder einer Video-/Audiodatei) und einer Lyrics-Datei ein **fertiges Karaoke-Video** – abgedunkeltes Originalvideo, Instrumental als Ton, Text färbt sich im Gesangstempo ein. Zusätzlich entsteht eine **wortgenaue SRT-Datei** (ein Eintrag pro Wort, `&` am Zeilenende – einstellbar).

## Funktionsweise

1. **yt-dlp** lädt das Video (oder eine lokale Datei wird verwendet)
2. **BS-RoFormer** (mit NVIDIA-GPU) bzw. **Demucs** (ohne GPU) trennt Gesang und Instrumental
3. **stable-ts / Whisper** legt die Lyrics per *Forced Alignment* an die Gesangsspur an – der Text wird also nicht transkribiert, sondern nur zeitlich eingeordnet
4. Ausgabe als SRT
5. **Karaoke-Video**: ffmpeg dunkelt das Video ab und legt den Karaoke-Text darüber (Stil aus `config/config.json`). Kodiert wird mit der Grafikkarte, wenn möglich (NVIDIA NVENC bzw. Apple VideoToolbox), sonst mit x264.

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

### Ubuntu / Linux

```bash
sudo apt update && sudo apt install -y ffmpeg git curl
curl -LsSf https://astral.sh/uv/install.sh | sh
```

Danach das Terminal **neu öffnen** (damit `uv` gefunden wird). Dann:

```bash
git clone https://github.com/NiklasBliemel/karaokeGenerator.git
cd karaokeGenerator
uv sync
```

Unter Linux bringt PyTorch die CUDA-Bibliotheken direkt mit (Download ca. 3–4 GB). Eine NVIDIA-Grafikkarte wird automatisch genutzt, sofern der Treiber installiert ist (`sudo ubuntu-drivers install`, danach neu starten); ohne GPU läuft alles auf der CPU. Mit GPU braucht ein Lauf ca. 6 GB freien Arbeitsspeicher und 4,5 GB Grafikspeicher, ohne GPU etwas mehr RAM – andere speicherhungrige Programme (z.B. Docker-Container) vorher beenden.

Ausgelegt für PCs mit Intel/AMD-Prozessor (x86_64). Auf ARM-Linux (z.B. Raspberry Pi) müssen einige Pakete selbst kompiliert werden – dafür vorher `sudo apt install build-essential rustc cargo`.

### macOS

```bash
brew install uv ffmpeg
git clone https://github.com/NiklasBliemel/karaokeGenerator.git
cd karaokeGenerator
uv sync
```

## Benutzung

Am einfachsten über die Oberfläche im Browser:

```
uv run karaoke.py ui
```

1. **+ Neuer Song**: YouTube-Link einfügen oder eine Video-/Audiodatei wählen, **Titel und Interpret** prüfen (werden von YouTube bzw. aus dem Dateinamen vorgeschlagen), Lyrics einfügen (oder aus `lyrics/` laden), optional ein **Hintergrundbild** wählen → **Start**.
2. Download, Gesangstrennung und Ausrichtung laufen im Hintergrund mit Fortschrittsanzeige (die Seite darf geschlossen werden). Danach öffnet sich der Editor.
   Mit **„Vor dem Ausrichten Instrumental-Bereiche markieren“** (Standard) öffnet sich der Editor schon nach der Gesangstrennung: In der Wellenform auf Gesangs-Pakete klicken, die nicht gesungen werden (Summen, Begleitstimmen, Instrumenten-Reste) – sie werden blau, also „rein instrumental“. Dann **Lyrics ausrichten**: Die Ausrichtung ignoriert die blauen Stellen (die Gesangsspur ist dort stumm geschaltet). Bis dahin steht der Song in der Liste als „Ausrichtung offen“.
3. Wortzeiten prüfen und nachbessern (siehe [Editor](#editor-wortzeiten-prüfen-und-nachbessern)) → **Video rendern** → Download.

**Exportieren:** Auf der Startseite einen oder mehrere Songs anhaken → **Exportieren …** → Lautstärke des Gesangs wählen (0 % = reines Karaoke, z.B. 30 % = Gesang leise zur Orientierung, 100 % = wie das Original) → der Download startet, sobald alles fertig ist; mehrere Songs kommen als ZIP. Fehlende oder veraltete Videos werden dabei automatisch gerendert, danach wird nur noch der Ton neu gemischt (geht schnell). Bereiche „rein instrumental“ enthalten die Gesangsspur immer. Die Exportdateien liegen in `work/_exports/` und werden nach einem Tag beim nächsten Export aufgeräumt.

**Löschen** (rechts in der Song-Zeile) verschiebt den Song-Ordner in den Papierkorb (macOS) bzw. nach `work/_papierkorb/` (Windows/Linux, dort von Hand leeren). Solange für den Song noch ein Job läuft, geht das nicht.

**Beenden** (oben rechts auf der Startseite) beendet das Programm.

**Als App auf dem Mac:** einmalig

```
bash mac/make_app.sh
```

ausführen. Das legt `Karaoke Generator.app` in `~/Applications` an (Start per Doppelklick, Spotlight oder Launchpad). Ein eigenes Icon als `config/app_icon.png` ablegen (bleibt lokal), sonst bekommt die App das Standard-Icon. Solange das Programm läuft, steht die App im Dock: Klick aufs Symbol öffnet den Browser erneut, „Beenden“ im Dock oder der Knopf in der Oberfläche beendet es. Protokoll: `~/Library/Logs/KaraokeGenerator.log`. Wird der Projektordner verschoben, das Skript erneut ausführen.

**App mit PC (Grafikkarte):** Mit

```
bash mac/make_app.sh --remote niiklas
```

(SSH-Host aus `~/.ssh/config`; Projektordner dort `~/karaokeGenerator`, sonst `--remote-dir`) prüft die App beim Start, ob der PC erreichbar ist. Wenn ja, startet sie das Programm auf dem PC und öffnet es über einen SSH-Tunnel (`http://127.0.0.1:8001`) – Trennung, Ausrichtung und Rendern laufen dann dort. Ist der PC aus, läuft alles wie gewohnt auf dem Mac (Hinweis oben rechts). Beim Beenden (Dock oder Knopf) wird das Programm auch auf dem PC beendet und der Tunnel geschlossen.

- Die Passphrase des SSH-Schlüssels wird einmal pro Start in einem Dialog abgefragt. Wer das nicht möchte: in `~/.ssh/config` unter `Host *` die Zeilen `UseKeychain yes` und `AddKeysToAgent yes` eintragen und einmal `ssh-add --apple-use-keychain ~/.ssh/<schlüssel>` ausführen.
- Auf dem PC muss der Code aktuell sein (`git pull && uv sync`), Schrift und `config.json` müssen dort ebenfalls liegen.
- Songs, die auf dem PC entstehen oder bearbeitet werden, liegen in dessen `work/` – mit `karaoke-sync` abgleichen und denselben Song nicht gleichzeitig auf beiden Rechnern bearbeiten.
- Protokoll auf dem PC: `~/.cache/karaoke-ui.log`.

Hochgeladene Dateien landen als `source.*` im Song-Ordner (der Browser kann auf einem anderen Rechner laufen), die Lyrics zusätzlich als `lyrics/<Name>.txt`. Die Sprache wird automatisch erkannt; unter „Erweitert“ lassen sich Sprache und Whisper-Modell festlegen.

### Im Terminal

1. Lyrics als `.txt` (UTF-8) in den Ordner `lyrics/` legen (bleibt lokal, wird nicht mit GitHub geteilt) – **eine Zeile pro Vers**, **Strophen durch eine Leerzeile getrennt** (Abschnittsmarker wie `[Refrain]` trennen ebenfalls). Die Strophen helfen beim Timing – lange Gesangspausen werden zwischen Strophen erwartet, Wörter, die über eine Strophengrenze gerutscht sind, werden zurückgeholt – und bestimmen die Darstellung im Video. Wiederholte Refrains müssen auch im Text wiederholt stehen.

   Text von Genius & Co. kann direkt eingefügt werden:
   - Marker in eckigen Klammern (`[Strophe 2]`, `[Refrain]`) werden nicht gesungen. In runden Klammern gilt das nur für typische Abschnittswörter (`(Refrain)`, `(2x)`). Zeilen wie `(Unser Edelweißpiratenlager)` sind Hintergrundgesang und werden mit ausgerichtet.
   - **Hintergrundgesang** in runden Klammern hinter (oder in) der Zeile, zu der er gesungen wird – z.B. `Wir sind die Moorsoldaten (Moorsoldaten)` – wird bei der Ausrichtung ignoriert und im Video klein, in Klammern und ohne Einfärbung unter der Zeile angezeigt. Zeilen, die ganz in Klammern stehen, werden normal gesungen. Im Editor: Doppelklick auf den Klammertext oder **( ) Hintergrund**.
   - `[Instrumental]`, `[Solo]`, `[Zwischenspiel]`, `[Interlude]` oder `[Break]` sind ein Hinweis für die Ausrichtung: Dort kommt eine längere Pause ohne Gesang. Liegen Wörter in oder über dieser Pause, wird die passende Pause in der Gesangsspur gesucht und der Text dazwischen abschnittsweise neu ausgerichtet.
   - Kyrillische Doppelgänger-Buchstaben (ein Kopierschutz von Genius), unsichtbare Zeichen und Reste wie „…Embed“ werden automatisch bereinigt.
2. Im Projektordner ausführen (Link bzw. Pfad immer in Anführungszeichen).

Das Programm arbeitet in zwei Schritten – dazwischen lassen sich die Wortzeiten im Editor prüfen und korrigieren:

```
uv run karaoke.py prepare "https://youtu.be/VIDEO_ID" songname -l de
uv run karaoke.py render songname
```

| Befehl | Wirkung |
|---|---|
| `prepare QUELLE LYRICS` | Video laden, Gesang trennen, Wörter ausrichten → `work/songname/project.json` + SRT |
| `prepare … --no-align` | nur Video laden und Gesang trennen – danach im Editor Gesangs-Pakete als „rein instrumental“ markieren |
| `align SONG` | Lyrics (neu) ausrichten; Bereiche „rein instrumental“ werden ignoriert (überschreibt die Wortzeiten) |
| `render SONG` | Karaoke-Video aus `project.json` rendern (Quelle wird bei Bedarf neu geladen) |
| `run QUELLE LYRICS` | beides nacheinander – entspricht dem früheren `karaoke_srt.py`, das weiterhin funktioniert |

Statt eines YouTube-Links geht auch eine Datei – ein Video (`.mp4`, `.mov`, `.mkv`, …) oder nur Audio (`.mp3`, `.wav`, …; dann mit schwarzem Hintergrund):

```
uv run karaoke.py prepare "C:\Videos\song.mp4" songname -l de
```

`songname` ist der Dateiname aus `lyrics/` (mit oder ohne `.txt`); ein vollständiger Pfad geht auch.

Ergebnis in `work/songname/` (bei erneutem `prepare` ohne `--reuse`: `songname_v2`, `_v3`, …):

| Datei | Inhalt |
|---|---|
| `project.json` | Projektdatei: Quelle, Lyrics und alle Wortzeiten – die Grundlage für Editor und `render` |
| `metadata.json` | Titel, Interpret, Album, Jahr, Sprache, Dauer, Quelle, Anzahl Zeilen/Wörter, Ausrichtung (Modell, Trennverfahren), Zeitpunkt des letzten Renderns |
| `songname.srt` | wortgenaue Untertitel (aus `project.json` erzeugt) |
| `karaoke_video.mp4` | fertiges Karaoke-Video (H.264, ca. 15–30 MB pro Song) |
| `instrumental.wav` | Musik ohne Gesang |
| `vocals.wav` | abgetrennter Gesang |
| `background.jpg` (`.png`, `.webp`) | optional: Standbild, das beim Rendern statt des Videos gezeigt wird |

Download und Original-Audio sind nur Zwischenschritte und werden am Ende gelöscht. Ältere Song-Ordner ohne `project.json` werden beim ersten `render` automatisch übernommen.

### Editor: Wortzeiten prüfen und nachbessern

Die automatische Ausrichtung ist eine gute erste Fassung, aber nie perfekt. Im Editor (im Browser) lässt sie sich mit dem Lied abgleichen und korrigieren:

```
uv run karaoke.py ui
```

Der Browser öffnet sich mit der Song-Liste (`http://127.0.0.1:8000`); jeder Song lässt sich dort öffnen, auch ältere. Im Editor:

- **Zeitleiste**: Wellenform der Gesangsspur (grau = Stille) und darüber jedes Wort als Block. Block ziehen = verschieben, Rand ziehen = Anfang/Ende ändern, mit Umschalt die ganze Zeile verschieben. Nachbarwörter werden dabei mitgeschoben statt überlappt.
- **Vorschau**: die Karaoke-Zeilen wie im Video (Farben, Schrift, Einblenden, Countdown).
- **Ton**: Gesang + Musik, nur Gesang oder nur Musik; Tempo 100 / 75 / 50 %.
- **Warnungen**: auffällige Wörter (sehr kurz, in Stille, lange Lücke) sind markiert; „Nächste Warnung“ (`N`) springt direkt hin.
- **Antipp-Modus** (`T`): spielt ab dem gewählten Wort und setzt bei jedem Druck auf die Leertaste den Anfang des nächsten Worts – oft der schnellste Weg, eine ganze Zeile neu zu timen.
- **Tasten**: Leertaste Abspielen, ←/→ Wort wählen, `A`/`S` Anfang −/+ 50 ms, `D`/`F` Ende −/+ 50 ms (mit Umschalt 10 ms), `L` Zeile abspielen, Strg/⌘+Z rückgängig. Alle Tasten stehen unten im Editor.
- **Titel und Interpret**: Klick auf den Titel oben links (auch für ältere Songs; „Vorschlag aus der Quelle“ holt die Angaben von YouTube). Sie landen in `metadata.json`, beim Rendern in der Videodatei und im Download-Namen („Interpret - Titel.mp4“).
- **Wörter und Zeilen hinzufügen/löschen** (Knöpfe unter der Zeitleiste): **＋ Wort** (`W`) fügt hinter dem gewählten Wort ein, **＋ Zeile** (`Z`) hinter der gewählten Zeile – in die Pause danach bzw. ab der Abspielposition, falls die dort liegt; danach die Wörter in der Zeitleiste zurechtziehen. **↵ Umbruch** (`U`) teilt die Zeile hinter dem gewählten Wort bzw. führt sie mit der nächsten zusammen, **¶ Strophe** beginnt ab der Zeile eine neue Strophe bzw. verbindet sie mit der vorigen. **✕ Wort** (`Entf`) und **✕ Zeile** (`Umschalt`+`Entf`) löschen. Im Wortfeld bzw. per Doppelklick im Text: mehrere Wörter mit Leerzeichen teilen sich die Zeit des Worts, leerer Text löscht es. Alles mit Rückgängig.
- **Neu ausrichten** (oben): richtet die Lyrics neu an die Gesangsspur aus und ignoriert dabei die Bereiche „rein instrumental“ – z.B. nachdem nachträglich Pakete markiert wurden. Ersetzt alle Wortzeiten; die bisherige Fassung wird als `project.vor-neuausrichtung.json` im Song-Ordner gesichert (zum Zurückholen in `project.json` umbenennen).
- **Gesangs-Pakete**: Ein Klick auf ein Paket in der Wellenform (zusammenhängender Gesang) markiert es als „rein instrumental“ (blau), ein zweiter Klick hebt das wieder auf. Klick daneben oder Ziehen springt wie bisher.
- **Bereiche „rein instrumental“** (`I` oder **＋ Instrumental**, dann in der Zeitleiste ziehen): Stellen, an denen die Gesangsspur nur Summen, Begleitstimmen o.ä. enthält, die nicht mitgesungen werden. Beim Rendern wird die Gesangsspur dort in die Musik gemischt. Blaue Ränder in der Wellenform verschieben, ✕ löscht; „Ton: nur Musik (wie im Video)“ spielt es so ab, wie es im Video klingt. Gespeichert in `project.json`.
- **Hintergrund**: Knopf oben rechts – ein Standbild (JPG, PNG, WebP) statt des Videos der Quelle setzen oder wieder entfernen. Es wird bildfüllend auf 1920×1080 zugeschnitten und wie das Video über `video_brightness` abgedunkelt; die Vorschau im Editor zeigt es schon an. Danach neu rendern.
- Änderungen werden automatisch gespeichert (`project.json` und SRT). **Video rendern** erzeugt das Video und bietet es danach zum Download an.

**Vom Mac aus auf dem PC arbeiten:** Auf dem Rechner mit Grafikkarte `uv run karaoke.py ui --lan` starten, dann im Browser des Macs die angezeigte Adresse öffnen (z.B. `http://192.168.178.41:8000`). Neue Songs (auch Dateien vom Mac, die hochgeladen werden), Trennung, Ausrichtung und Rendern laufen dann auf dem PC; das fertige Video landet per Download direkt auf dem Mac. Ohne Passwort – nur im eigenen Heimnetz verwenden.

### Optionen

`prepare` / `run`:

| Option | Wirkung |
|---|---|
| `--title "…"` / `--artist "…"` | Titel und Interpret (Standard: von YouTube bzw. aus den Datei-Tags) |
| `--background BILD` | Standbild als Hintergrund statt des Videos (wird als `background.*` im Song-Ordner gemerkt; geht auch bei `render`, `--background none` entfernt es) |
| `-l de` | Sprache (weglassen = automatisch erkennen) |
| `--reuse` | neuesten Ordner wiederverwenden: Trennung wird übersprungen. Der Link bzw. die Datei kann dabei weggelassen werden (die Quelle steht in `project.json`) |
| `-m large-v3` | genaueres, langsameres Whisper-Modell (Standard: `medium`) |
| `--separator roformer` / `demucs` | Trennverfahren erzwingen (Standard: GPU → roformer, sonst demucs) |
| `--no-separate` | Gesangstrennung überspringen |
| `--workdir ordner` | anderer Basisordner statt `work/` |

`render` / `run`:

| Option | Wirkung |
|---|---|
| `--offset 0.2` | alle Zeiten um 0,2 s verschieben (negativ = früher) |
| `--strip-punct` | Satzzeichen in der SRT entfernen (`Krieg!&` → `Krieg&`) |
| `--marker "¶"` | anderer Zeilenende-Marker für diesen Lauf (Standard: `end_of_line` aus `config/config.json`) |
| `--config datei.json` | andere Konfigurationsdatei verwenden |

Alle: `--device cpu` (GPU nicht nutzen, Standard: automatisch). Hilfe: `uv run karaoke.py --help`, `uv run karaoke.py prepare --help`

### Karaoke-Video gestalten

`config/config.json` legt das Aussehen und den Zeilenende-Marker fest.

**Schrift:** Standard ist **Anton** (kostenlos: [fonts.google.com/specimen/Anton](https://fonts.google.com/specimen/Anton)). Eine Schrift wird gefunden, wenn sie auf dem Rechner installiert ist oder ihre `.ttf`/`.otf`-Datei in `config/` liegt. Schriftdateien in `config/` bleiben lokal und werden nicht mit GitHub geteilt. Fehlt die Schrift, wird Arial Black verwendet, unter Linux DejaVu Sans Bold (Hinweis in der Ausgabe).

Anton unter Linux für den eigenen Benutzer installieren:

```bash
mkdir -p ~/.local/share/fonts
curl -L -o ~/.local/share/fonts/Anton-Regular.ttf https://github.com/google/fonts/raw/main/ofl/anton/Anton-Regular.ttf
```

```json
{
    "colors": {
        "text_main": "FFF2F4",     // Text vor dem Singen
        "text_accent": "6D0921",   // Kontur
        "coloring": "FF2828",      // Füllfarbe beim Singen
        "FX1": "9B62FF",           // Countdown-Punkte
        "FX2": "3D1382"            // Kontur der Countdown-Punkte
    },
    "font": "Anton",                // Schriftname: installierte Schrift oder Datei in config/
    "size": "default",             // Schriftgröße in px bei 1080p, "default" = 72
    "position": { "x": "50", "y1": "30", "y2": "20" },  // % von links / von unten
    "max_line_num": 2,              // gleichzeitig sichtbare Zeilen
    "video_brightness": 0.5,        // Helligkeit des Videos: 1 = unverändert, 0 = schwarz
    "audio": "instrumental",        // Tonspur: "instrumental" oder "original"
    "end_of_line": "&"              // Marker am Zeilenende in der SRT-Datei
}
```

**YouTube verlangt „Sign in to confirm you're not a bot“:** Nach vielen Downloads sperrt YouTube den Anschluss eine Zeit lang. Mit `"youtube_cookies": "chrome"` (oder `"safari"`, `"firefox"`, `"edge"`, …) in `config/config.json` nutzt yt-dlp die YouTube-Anmeldung dieses Browsers (dort bei YouTube angemeldet sein). Auf dem Mac fragt beim ersten Mal der Schlüsselbund nach „Chrome Safe Storage“ → *Immer erlauben*. Safari braucht zusätzlich „Festplattenvollzugriff“ für das Terminal bzw. die App. Alternativ ein Pfad zu einer exportierten `cookies.txt`.

- Zeilen wechseln zwischen oberem (`y1`) und unterem (`y2`) Platz und erscheinen 2 s bevor sie gesungen werden.
- Jede Strophe beginnt oben; ihre erste Zeile erscheint erst, wenn die vorherige Strophe verschwunden ist.
- Die Wörter färben sich fließend im Gesangstempo ein.
- Vor Pausen ab 5 s zeigen drei Punkte den Einsatz an (3-2-1).
- Zu lange Zeilen werden automatisch verkleinert.

Nur den Stil ändern, ohne neu zu trennen: gleichen Befehl mit `--reuse` (dauert ca. 1 Minute).

### Gesangstrennung

| Verfahren | Qualität | Dauer pro Song |
|---|---|---|
| `roformer` (BS-RoFormer) | sehr gut, Musik bleibt weitgehend erhalten | GPU: ca. 1–2 min (RTX 2070 Super: 1:50 für 2:10 Musik) · Mac/CPU: ca. 10 min |
| `demucs` (htdemucs) | gut, etwas mehr Artefakte | CPU: ca. 1–2 min |

Beim ersten RoFormer-Lauf wird das Modell (ca. 640 MB) in `models/` geladen.

### NVIDIA-GPU

Unter Windows installiert `uv sync` automatisch PyTorch mit CUDA-Unterstützung. Das Programm erkennt eine NVIDIA-Grafikkarte selbst und nutzt sie (Ausgabe: `Gerät: GPU (…)`); ohne GPU läuft es auf der CPU. Erzwingen lässt sich das mit `--device cpu` bzw. `--device cuda`.

Voraussetzung ist ein aktueller NVIDIA-Treiber (über GeForce Experience bzw. die NVIDIA App aktualisieren).
