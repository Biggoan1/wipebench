#!/usr/bin/env bash
# live_kiosk.sh — WipeBench Kiosk LIVE MODE (runs straight from WipeBench USB)
# Launched from GRUB entry: "WipeBench - Live Kiosk Station (Run from USB, no install)"
# (kernel cmdline flag: wipebench.kiosk)
set -euo pipefail

export PATH="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin:${PATH:-}"
export DISPLAY="${DISPLAY:-:0}"
export XAUTHORITY="${XAUTHORITY:-/root/.Xauthority}"

# Bring up any wired Ethernet NICs via DHCP in background (Debian ifupdown doesn't expand `en*` wildcards)
(
  for p in /sys/class/net/en* /sys/class/net/eth*; do
    [ -e "$p" ] || continue
    iface="$(basename "$p")"
    ip link set "$iface" up 2>/dev/null || true
    if ! ip -4 -o addr show dev "$iface" 2>/dev/null | grep -q 'inet '; then
      if [ -x /usr/sbin/dhclient ]; then
        /usr/sbin/dhclient -nw "$iface" >/dev/null 2>&1 || true
      elif [ -x /usr/sbin/dhcpcd ]; then
        /usr/sbin/dhcpcd -b "$iface" >/dev/null 2>&1 || true
      fi
    fi
  done
) &

# Identify the booted WipeBench USB stick
ROOT_SRC="$(findmnt -n -o SOURCE / || true)"
USB_DISK=""
if [ -n "$ROOT_SRC" ]; then
  PK="$(lsblk -no PKNAME "$ROOT_SRC" 2>/dev/null | head -n1 || true)"
  [ -n "$PK" ] && USB_DISK="/dev/$PK"
fi

part_for() {
  local disk="$1" num="$2"
  if [[ "$disk" =~ [0-9]$ ]]; then echo "${disk}p${num}"; else echo "${disk}${num}"; fi
}

mkdir -p /mnt/wb-winpe /mnt/wb-ntfs /srv/wipebench/images /srv/wipebench/work /var/lib/dockwipe/certificates

if [ -n "$USB_DISK" ]; then
  USB_P1="$(part_for "$USB_DISK" 1)"
  USB_P3="$(part_for "$USB_DISK" 3)"
  mountpoint -q /mnt/wb-winpe || mount -o ro "$USB_P1" /mnt/wb-winpe 2>/dev/null || true
  if ! mountpoint -q /mnt/wb-ntfs; then
    mount -t ntfs-3g -o rw "$USB_P3" /mnt/wb-ntfs 2>/dev/null || mount -o rw "$USB_P3" /mnt/wb-ntfs 2>/dev/null || true
  fi
  if mountpoint -q /mnt/wb-winpe; then
    ln -sfn /mnt/wb-winpe /srv/wipebench/images/winpe
  fi
  if mountpoint -q /mnt/wb-ntfs; then
    ln -sfn /mnt/wb-ntfs /srv/wipebench/images/payload
    [ -f /mnt/wb-ntfs/Kiosk/wipebench-image.json ] && cp -f /mnt/wb-ntfs/Kiosk/wipebench-image.json /srv/wipebench/images/wipebench-image.json
    # Persist wipe logs & certificates right on the WipeBench USB stick
    mkdir -p /mnt/wb-ntfs/Evidence/dockwipe/certificates
    if [ ! -L /var/lib/dockwipe ]; then
      rm -rf /var/lib/dockwipe
      ln -sfn /mnt/wb-ntfs/Evidence/dockwipe /var/lib/dockwipe
    fi
  fi
fi

# Start WipeBench Kiosk web backend on :8080 if not already running
if ! curl -sf http://127.0.0.1:8080/api/system >/dev/null 2>&1; then
  nohup python3 /opt/wipebench-station/station-web.py >/var/log/wipebench-station.log 2>&1 &
  for _ in $(seq 1 30); do
    curl -sf http://127.0.0.1:8080/api/system >/dev/null 2>&1 && break
    sleep 0.5
  done
fi

# Auto-detect native screen width for crisp HiDPI scaling on CF-33, Precision 5470, 4K, etc.
W=0
if command -v xdpyinfo >/dev/null 2>&1; then
  DIM="$(xdpyinfo 2>/dev/null | awk '/dimensions:/ {print $2; exit}')"
  W="${DIM%%x*}"
fi
if ! [[ "$W" =~ ^[0-9]+$ ]] || [ "$W" -eq 0 ]; then
  for m in /sys/class/drm/card*-*/modes; do
    [ -r "$m" ] || continue
    st="$(dirname "$m")/status"
    if [ -r "$st" ] && [ "$(cat "$st" 2>/dev/null)" = "connected" ]; then
      first="$(head -n 1 "$m" 2>/dev/null || true)"
      cand="${first%%x*}"
      if [[ "$cand" =~ ^[0-9]+$ ]] && [ "$cand" -gt "$W" ]; then W="$cand"; fi
    fi
  done
fi

if [ "$W" -ge 3400 ]; then
  SCALE="2.5"
elif [ "$W" -ge 2000 ]; then
  SCALE="2.0"
elif [ "$W" -ge 1800 ]; then
  SCALE="1.25"
else
  SCALE="1.0"
fi

# Disable screen blanking / DPMS and launch full-screen kiosk browser
xset s off -dpms s noblank 2>/dev/null || true
BROWSER="$(command -v chromium || command -v chromium-browser || command -v google-chrome-stable || true)"
if [ -z "$BROWSER" ]; then
  echo "ERROR: No Chromium/Chrome browser found for Live Kiosk."
  read -r -p "Press Enter to drop to shell..." _
  exit 1
fi

exec "$BROWSER" \
  --no-sandbox \
  --kiosk \
  --start-fullscreen \
  --no-first-run \
  --noerrdialogs \
  --disable-infobars \
  --disable-session-crashed-bubble \
  --disable-features=TranslateUI \
  --overscroll-history-navigation=0 \
  --force-device-scale-factor="$SCALE" \
  --user-data-dir=/tmp/wb-live-chrome \
  http://127.0.0.1:8080
