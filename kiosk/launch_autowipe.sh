#!/usr/bin/env bash
# launch_autowipe.sh — Wait for display autoscale, then open WipeBench Auto-Wipe
# terminal in the upper-left corner so it is never cut off after resolution changes.
set -u

# 1. Run xrandr autoscale FIRST so screen dimensions settle before opening the UI/terminal
if [ -x /usr/local/bin/autoscale-xrandr.sh ]; then
  /usr/local/bin/autoscale-xrandr.sh --now >/tmp/autoscale-xrandr.log 2>&1 || true
  sleep 0.5
fi

# 2. WipeBench 2.0 / Live Kiosk modes launch directly into live_kiosk.sh (no fragile terminal wrapper)
if grep -qE "wipebench\.(kiosk|v2auto|v2wipeonly|wipeonly)" /proc/cmdline 2>/dev/null; then
  exec /opt/wipebench/live_kiosk.sh
fi

# 3. Legacy terminal modes (manual, installkiosk): pick terminal size for post-resize screen
CUR_RES="$(xrandr 2>/dev/null | awk '/\*/ {print $1; exit}')"
WIDTH="${CUR_RES%x*}"
HEIGHT="${CUR_RES#*x}"
[[ "${WIDTH:-}" =~ ^[0-9]+$ ]] || WIDTH=1280
[[ "${HEIGHT:-}" =~ ^[0-9]+$ ]] || HEIGHT=720

if [ "$WIDTH" -le 1366 ] || [ "$HEIGHT" -le 800 ]; then
  COLS=86
  ROWS=24
elif [ "$WIDTH" -le 1680 ] || [ "$HEIGHT" -le 1000 ]; then
  COLS=96
  ROWS=28
else
  COLS=104
  ROWS=32
fi

# Anchor to upper-left (+8px from left edge, +36px below top XFCE panel)
exec xfce4-terminal \
  --title="WipeBench Auto-Wipe" \
  --geometry="${COLS}x${ROWS}+8+36" \
  -e /opt/wipebench/auto_wipe.sh
