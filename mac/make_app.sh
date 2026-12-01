#!/bin/bash
# Baut "Karaoke Generator.app" für macOS.
#
#   bash mac/make_app.sh [ICON.png] [ZIELORDNER]
#
# ICON: Standard config/app_icon.png (bleibt lokal, wird nicht geteilt)
# ZIELORDNER: Standard ~/Applications
#
# Die App startet die Oberfläche (uv run karaoke.py ui) und öffnet sie im Browser.
# Solange sie läuft, steht sie im Dock: Klick aufs Symbol öffnet den Browser erneut,
# „Beenden“ im Dock (oder der Knopf in der Oberfläche) beendet das Programm.
set -euo pipefail

REPO="$(cd "$(dirname "$0")/.." && pwd)"
ICON="${1:-$REPO/config/app_icon.png}"
DEST="${2:-$HOME/Applications}"
APP="$DEST/Karaoke Generator.app"
PORT=8000

UV="$(command -v uv || true)"
[ -n "$UV" ] || { echo "uv nicht gefunden – erst installieren (siehe README)"; exit 1; }
FFMPEG_DIR="$(dirname "$(command -v ffmpeg || echo /opt/homebrew/bin/ffmpeg)")"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

# --------------------------------------------------------------------------- #
# Hilfsskript: start / alive / stop
# Programme aus dem Finder bekommen nicht den PATH des Terminals → feste Pfade.
# --------------------------------------------------------------------------- #
cat > "$TMP/launcher.sh" <<EOF
#!/bin/bash
REPO="$REPO"
UV="$UV"
PORT=$PORT
export PATH="$(dirname "$UV"):$FFMPEG_DIR:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
EOF
cat >> "$TMP/launcher.sh" <<'EOF'
URL="http://127.0.0.1:$PORT/"
LOG="$HOME/Library/Logs/KaraokeGenerator.log"
PIDF="${TMPDIR:-/tmp}/karaoke-generator.pid"
ready() { curl -fs -m "${1:-1}" "${URL}api/projects" >/dev/null 2>&1; }

case "$1" in
  start)
    ready && exit 0                               # läuft schon
    cd "$REPO" 2>/dev/null || { echo "Projektordner nicht gefunden: $REPO"; exit 1; }
    [ -x "$UV" ] || UV="$(command -v uv)"
    PYTHONUNBUFFERED=1 nohup "$UV" run karaoke.py ui --port "$PORT" --no-browser \
      >"$LOG" 2>&1 </dev/null &
    echo $! >"$PIDF"
    for _ in $(seq 1 600); do                     # erster Start (uv sync) kann dauern
      ready && exit 0
      kill -0 "$(cat "$PIDF")" 2>/dev/null || { echo "Start fehlgeschlagen – Details: $LOG"; exit 1; }
      sleep 0.5
    done
    echo "Die Oberfläche antwortet nicht – Details: $LOG"; exit 1 ;;
  alive)                                          # nach Druck auf „Beenden“ → nein
    if [ -f "$PIDF" ]; then kill -0 "$(cat "$PIDF")" 2>/dev/null; else ready 5; fi ;;
  stop)
    curl -fs -m 2 -X POST "${URL}api/shutdown" >/dev/null 2>&1
    if [ -f "$PIDF" ]; then
      PID="$(cat "$PIDF")"
      for _ in $(seq 1 20); do kill -0 "$PID" 2>/dev/null || break; sleep 0.25; done
      kill "$PID" 2>/dev/null
      rm -f "$PIDF"
    fi
    exit 0 ;;
  url) echo "$URL" ;;
esac
EOF

# --------------------------------------------------------------------------- #
# App: AppleScript, das geöffnet bleibt (run / reopen / idle / quit)
# --------------------------------------------------------------------------- #
cat > "$TMP/app.applescript" <<'EOF'
on launcher()
	return quoted form of (POSIX path of (path to me) & "Contents/Resources/launcher.sh")
end launcher

on startAndOpen()
	try
		do shell script launcher() & " start"
	on error msg
		display alert "Karaoke Generator" message msg as critical
		return false
	end try
	do shell script "open " & quoted form of (do shell script launcher() & " url")
	return true
end startAndOpen

on run
	if not startAndOpen() then quit
end run

on reopen
	startAndOpen()
end reopen

on idle
	try
		do shell script launcher() & " alive"
	on error
		quit -- über den Knopf in der Oberfläche beendet
	end try
	return 3
end idle

on quit
	try
		do shell script launcher() & " stop"
	end try
	continue quit
end quit
EOF

echo "Baue $APP"
rm -rf "$APP"
mkdir -p "$DEST"
osacompile -s -o "$APP" "$TMP/app.applescript"
install -m 755 "$TMP/launcher.sh" "$APP/Contents/Resources/launcher.sh"
PL="$APP/Contents/Info.plist"
plutil -replace CFBundleIdentifier -string "local.karaoke-generator" "$PL"
plutil -replace CFBundleName -string "Karaoke Generator" "$PL"

# Icon: runde Grafik freistellen, mit dem für macOS üblichen Rand, als .icns
if [ -f "$ICON" ]; then
  (cd "$REPO" && "$UV" run --quiet python - "$ICON" "$TMP/icon_1024.png" <<'PY'
import sys
from PIL import Image, ImageDraw
src = Image.open(sys.argv[1]).convert("RGBA")
size, inner = 1024, 840                       # Motiv ca. 82 % der Fläche
src = src.resize((inner, inner), Image.LANCZOS)
mask = Image.new("L", (inner * 4, inner * 4), 0)
ImageDraw.Draw(mask).ellipse((6, 6, inner * 4 - 6, inner * 4 - 6), fill=255)
src.putalpha(mask.resize((inner, inner), Image.LANCZOS))
out = Image.new("RGBA", (size, size), (0, 0, 0, 0))
out.paste(src, ((size - inner) // 2, (size - inner) // 2), src)
out.save(sys.argv[2])
PY
  )
  SET="$TMP/AppIcon.iconset"; mkdir "$SET"
  for s in 16 32 128 256 512; do
    sips -z $s $s "$TMP/icon_1024.png" --out "$SET/icon_${s}x${s}.png" >/dev/null
    sips -z $((s * 2)) $((s * 2)) "$TMP/icon_1024.png" --out "$SET/icon_${s}x${s}@2x.png" >/dev/null
  done
  iconutil -c icns "$SET" -o "$APP/Contents/Resources/applet.icns"
  # neuere macOS-Versionen nehmen sonst das Standard-Icon aus Assets.car
  rm -f "$APP/Contents/Resources/Assets.car"
  plutil -remove CFBundleIconName "$PL" 2>/dev/null || true
else
  echo "Kein Icon unter $ICON – App mit Standard-Icon"
fi

codesign --force --deep -s - "$APP" 2>/dev/null   # nach den Änderungen neu signieren (lokal)
touch "$APP"                                   # Finder/Dock zeigen das neue Icon
echo "Fertig. Starten per Doppelklick, Spotlight oder Launchpad: Karaoke Generator"
