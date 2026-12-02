#!/bin/bash
# Baut "Karaoke Generator.app" für macOS.
#
#   bash mac/make_app.sh [--remote SSH-HOST] [--remote-dir ORDNER] [ICON.png] [ZIELORDNER]
#
# --remote      SSH-Host (wie in ~/.ssh/config), z.B. niiklas. Ist der Rechner beim
#               Start erreichbar, läuft das Programm dort (z.B. mit GPU) und wird über
#               einen SSH-Tunnel geöffnet; sonst lokal auf dem Mac.
# --remote-dir  Projektordner auf dem Host, relativ zu dessen Home (Standard: karaokeGenerator)
# ICON          Standard config/app_icon.png (bleibt lokal, wird nicht geteilt)
# ZIELORDNER    Standard ~/Applications
#
# Solange das Programm läuft, steht die App im Dock: Klick aufs Symbol öffnet den
# Browser erneut, „Beenden“ im Dock (oder der Knopf in der Oberfläche) beendet das
# Programm – im PC-Modus auch auf dem PC – und schließt den Tunnel.
set -euo pipefail

REPO="$(cd "$(dirname "$0")/.." && pwd)"
REMOTE="" REMOTE_DIR="karaokeGenerator" POS=()
while [ $# -gt 0 ]; do
  case "$1" in
    --remote) REMOTE="$2"; shift 2 ;;
    --remote-dir) REMOTE_DIR="$2"; shift 2 ;;
    -h|--help) sed -n 2,17p "$0"; exit 0 ;;
    *) POS+=("$1"); shift ;;
  esac
done
ICON="${POS[0]:-$REPO/config/app_icon.png}"
DEST="${POS[1]:-$HOME/Applications}"
APP="$DEST/Karaoke Generator.app"

UV="$(command -v uv || true)"
[ -n "$UV" ] || { echo "uv nicht gefunden – erst installieren (siehe README)"; exit 1; }
FFMPEG_DIR="$(dirname "$(command -v ffmpeg || echo /opt/homebrew/bin/ffmpeg)")"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

# --------------------------------------------------------------------------- #
# Hilfsskript: start / alive / stop / url
# Programme aus dem Finder bekommen nicht den PATH des Terminals → feste Pfade.
# --------------------------------------------------------------------------- #
cat > "$TMP/launcher.sh" <<EOF
#!/bin/bash
REPO="$REPO"
UV="$UV"
REMOTE="$REMOTE"
REMOTE_DIR="$REMOTE_DIR"
export PATH="$(dirname "$UV"):$FFMPEG_DIR:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
EOF
cat >> "$TMP/launcher.sh" <<'EOF'
PORT=8000                  # Programm auf diesem Mac
TUNNEL_PORT=8001           # Tunnel zum Programm auf dem PC (dort Port 8000)
LOG="$HOME/Library/Logs/KaraokeGenerator.log"
RUN="${TMPDIR:-/tmp}"
PIDF="$RUN/karaoke-generator.pid"
MODEF="$RUN/karaoke-generator.mode"
HERE="$(cd "$(dirname "$0")" && pwd)"

# Eine SSH-Verbindung für alles (Passphrase nur einmal); Abfrage als Dialog
export SSH_ASKPASS="$HERE/askpass.sh" SSH_ASKPASS_REQUIRE=force DISPLAY="${DISPLAY:-:0}"
SSH=(ssh -T -o RequestTTY=no -o ControlPath="$HOME/.ssh/kg-%C" -o ConnectTimeout=5
     -o ServerAliveInterval=15 -o ServerAliveCountMax=3)

log() { echo "$(date '+%F %T') $*" >>"$LOG"; }
notify() { osascript -e "display notification \"$1\" with title \"Karaoke Generator\"" >/dev/null 2>&1; }
mode() { cat "$MODEF" 2>/dev/null || echo local; }
url() { if [ "$(mode)" = remote ]; then echo "http://127.0.0.1:$TUNNEL_PORT/"; else echo "http://127.0.0.1:$PORT/"; fi; }
ready() { curl -fs -m "${2:-1}" "${1}api/projects" >/dev/null 2>&1; }

pc_reachable() {                 # nur TCP-Test, damit ein ausgeschalteter PC schnell auffällt
  [ -n "$REMOTE" ] || return 1
  local h p
  h="$(ssh -G "$REMOTE" 2>/dev/null | awk '/^hostname /{print $2}')"
  p="$(ssh -G "$REMOTE" 2>/dev/null | awk '/^port /{print $2}')"
  nc -z -G 2 "$h" "${p:-22}" >/dev/null 2>&1
}
# Auf dem PC: läuft „unser“ Programm (PID-Datei) bzw. antwortet etwas auf Port 8000?
remote_running() {
  "${SSH[@]}" "$REMOTE" bash -s <<'R'
f="$HOME/.cache/karaoke-ui.pid"
[ -f "$f" ] && kill -0 "$(cat "$f")" 2>/dev/null && exit 0
python3 -c 'import urllib.request as u; u.urlopen("http://127.0.0.1:8000/api/projects", timeout=5)' 2>/dev/null
R
}

start_remote() {
  "${SSH[@]}" -O check "$REMOTE" >/dev/null 2>&1 ||
    "${SSH[@]}" -o ControlMaster=yes -o ControlPersist=yes -fN "$REMOTE" 2>>"$LOG" || return 1
  # Programm auf dem PC starten (falls nicht schon läuft) – überlebt das Trennen der SSH-Verbindung
  "${SSH[@]}" "$REMOTE" bash -l -s -- "$REMOTE_DIR" >>"$LOG" 2>&1 <<'R' || return 1
python3 -c 'import urllib.request as u; u.urlopen("http://127.0.0.1:8000/api/projects", timeout=3)' 2>/dev/null && exit 0
cd "$1" || { echo "Ordner ~/$1 fehlt auf dem PC"; exit 1; }
export PATH="$HOME/.local/bin:$HOME/.cargo/bin:$PATH"
command -v uv >/dev/null || { echo "uv auf dem PC nicht gefunden"; exit 1; }
mkdir -p "$HOME/.cache"
setsid nohup uv run karaoke.py ui --no-browser >"$HOME/.cache/karaoke-ui.log" 2>&1 </dev/null &
echo $! >"$HOME/.cache/karaoke-ui.pid"
R
  "${SSH[@]}" -O forward -L "$TUNNEL_PORT:127.0.0.1:8000" "$REMOTE" 2>>"$LOG" || true
  echo remote >"$MODEF"
  for _ in $(seq 1 600); do                      # erster Start (uv sync) kann dauern
    ready "$(url)" && return 0
    remote_running || break
    sleep 0.5
  done
  log "Programm auf dem PC startet nicht – Details dort in ~/.cache/karaoke-ui.log:"
  "${SSH[@]}" "$REMOTE" 'tail -5 "$HOME/.cache/karaoke-ui.log"' >>"$LOG" 2>&1
  stop_remote
  return 1
}

stop_remote() {
  curl -fs -m 3 -X POST "http://127.0.0.1:$TUNNEL_PORT/api/shutdown" >/dev/null 2>&1
  "${SSH[@]}" "$REMOTE" bash -s >/dev/null 2>&1 <<'R'
f="$HOME/.cache/karaoke-ui.pid"
[ -f "$f" ] || exit 0
pid="$(cat "$f")"
for i in $(seq 1 20); do kill -0 "$pid" 2>/dev/null || break; sleep 0.25; done
kill "$pid" 2>/dev/null
rm -f "$f"
R
  "${SSH[@]}" -O exit "$REMOTE" >/dev/null 2>&1
  rm -f "$MODEF"
}

start_local() {
  echo local >"$MODEF"
  ready "$(url)" && return 0                     # läuft schon
  cd "$REPO" 2>/dev/null || { echo "Projektordner nicht gefunden: $REPO"; return 1; }
  [ -x "$UV" ] || UV="$(command -v uv)"
  PYTHONUNBUFFERED=1 nohup "$UV" run karaoke.py ui --port "$PORT" --no-browser \
    >>"$LOG" 2>&1 </dev/null &
  echo $! >"$PIDF"
  for _ in $(seq 1 600); do
    ready "$(url)" && return 0
    kill -0 "$(cat "$PIDF")" 2>/dev/null || { echo "Start fehlgeschlagen – Details: $LOG"; return 1; }
    sleep 0.5
  done
  echo "Die Oberfläche antwortet nicht – Details: $LOG"; return 1
}

stop_local() {
  curl -fs -m 2 -X POST "http://127.0.0.1:$PORT/api/shutdown" >/dev/null 2>&1
  if [ -f "$PIDF" ]; then
    PID="$(cat "$PIDF")"
    for _ in $(seq 1 20); do kill -0 "$PID" 2>/dev/null || break; sleep 0.25; done
    kill "$PID" 2>/dev/null
    rm -f "$PIDF"
  fi
  rm -f "$MODEF"
}

case "$1" in
  start)
    if [ -f "$MODEF" ] && ready "$(url)" 2; then exit 0; fi   # läuft schon (erneut geöffnet)
    if pc_reachable; then
      log "Starte auf dem PC ($REMOTE)"
      if start_remote; then notify "Läuft auf dem PC ($REMOTE)"; exit 0; fi
      notify "PC-Start fehlgeschlagen – starte auf dem Mac"
    elif [ -n "$REMOTE" ]; then
      notify "PC nicht erreichbar – läuft auf dem Mac"
    fi
    log "Starte auf dem Mac"
    start_local ;;
  alive)                                         # nach „Beenden“ in der Oberfläche → nein
    if [ "$(mode)" = remote ]; then
      "${SSH[@]}" -O check "$REMOTE" >/dev/null 2>&1 && remote_running
    elif [ -f "$PIDF" ]; then kill -0 "$(cat "$PIDF")" 2>/dev/null
    else ready "$(url)" 5; fi ;;
  stop)
    if [ "$(mode)" = remote ]; then stop_remote; else stop_local; fi
    exit 0 ;;
  url) url ;;
esac
EOF

# Passphrase-Abfrage für den SSH-Schlüssel als macOS-Dialog
cat > "$TMP/askpass.sh" <<'EOF'
#!/bin/bash
prompt="${1//\"/\'}"
osascript -e "text returned of (display dialog \"$prompt\" with title \"Karaoke Generator – Verbindung zum PC\" default answer \"\" with hidden answer)" 2>/dev/null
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
		quit -- über den Knopf in der Oberfläche beendet (oder Verbindung zum PC weg)
	end try
	return 5
end idle

on quit
	try
		do shell script launcher() & " stop"
	end try
	continue quit
end quit
EOF

echo "Baue $APP${REMOTE:+ (PC-Modus über $REMOTE)}"
rm -rf "$APP"
mkdir -p "$DEST"
osacompile -s -o "$APP" "$TMP/app.applescript"
install -m 755 "$TMP/launcher.sh" "$APP/Contents/Resources/launcher.sh"
install -m 755 "$TMP/askpass.sh" "$APP/Contents/Resources/askpass.sh"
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
touch "$APP"                                    # Finder/Dock zeigen das neue Icon
echo "Fertig. Starten per Doppelklick, Spotlight oder Launchpad: Karaoke Generator"
