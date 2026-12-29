#!/usr/bin/env bash
# live_kiosk.sh — WipeBench 2.0 / Kiosk LIVE MODE (runs straight from WipeBench USB)
# Launched from GRUB entries:
#   - WipeBench 2.0 - Auto-Wipe & Reimage (wipebench.v2auto)
#   - WipeBench 2.0 - Wipe Only           (wipebench.v2wipeonly / wipebench.wipeonly)
#   - WipeBench Kiosk - Live Mode         (wipebench.kiosk)
set -u

LOG="/tmp/live-kiosk.log"
exec > >(tee -a "$LOG") 2>&1
log() { echo "[$(date '+%H:%M:%S')] $*"; }

export PATH="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin:${PATH:-}"
export DISPLAY="${DISPLAY:-:0}"
if [ -z "${XAUTHORITY:-}" ] && [ -f /root/.Xauthority ]; then
  export XAUTHORITY="/root/.Xauthority"
fi

log "=== live_kiosk.sh starting (cmdline: $(cat /proc/cmdline 2>/dev/null || true)) ==="

# Wait briefly for X11 to be ready after LightDM/XFCE autologin
for _ in $(seq 1 20); do
  if xdpyinfo >/dev/null 2>&1; then break; fi
  sleep 0.25
done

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
ROOT_SRC="$(findmnt -n -o SOURCE / 2>/dev/null || true)"
USB_DISK=""
if [ -n "$ROOT_SRC" ]; then
  PK="$(lsblk -no PKNAME "$ROOT_SRC" 2>/dev/null | head -n1 || true)"
  [ -n "$PK" ] && USB_DISK="/dev/$PK"
fi
log "Boot root=$ROOT_SRC usb_disk=${USB_DISK:-none}"

part_for() {
  local disk="$1" num="$2"
  if [[ "$disk" =~ [0-9]$ ]]; then echo "${disk}p${num}"; else echo "${disk}${num}"; fi
}

mkdir -p /mnt/wb-efi /mnt/wb-ntfs /srv/wipebench/images /srv/wipebench/work /var/lib/dockwipe/certificates

if [ -n "$USB_DISK" ]; then
  USB_P1="$(part_for "$USB_DISK" 1)"
  USB_P3="$(part_for "$USB_DISK" 3)"
  if ! mountpoint -q /mnt/wb-efi; then
    mount -o ro "$USB_P1" /mnt/wb-efi 2>/dev/null || true
  fi
  if ! mountpoint -q /mnt/wb-ntfs; then
    if ! mount -t ntfs-3g -o rw "$USB_P3" /mnt/wb-ntfs 2>/dev/null; then
      log "ntfs-3g rw mount of $USB_P3 failed — clearing dirty flag with ntfsfix -d and retrying..."
      if command -v ntfsfix >/dev/null 2>&1; then
        ntfsfix -d "$USB_P3" >/dev/null 2>&1 || true
      fi
      mount -t ntfs-3g -o rw "$USB_P3" /mnt/wb-ntfs 2>/dev/null \
        || mount -o rw "$USB_P3" /mnt/wb-ntfs 2>/dev/null \
        || mount -t ntfs-3g -o ro "$USB_P3" /mnt/wb-ntfs 2>/dev/null \
        || mount -o ro "$USB_P3" /mnt/wb-ntfs 2>/dev/null \
        || true
    fi
  fi
  if mountpoint -q /mnt/wb-efi; then
    ln -sfn /mnt/wb-efi /srv/wipebench/images/efi
  fi
  if mountpoint -q /mnt/wb-ntfs; then
    ln -sfn /mnt/wb-ntfs /srv/wipebench/images/payload
    if [ -f /mnt/wb-ntfs/Kiosk/wipebench-image.json ]; then
      cp -f /mnt/wb-ntfs/Kiosk/wipebench-image.json /srv/wipebench/images/wipebench-image.json 2>/dev/null || true
    fi
    # Load optional organization branding from P3/Branding/ (works for both Linux- and Windows-built sticks!)
    if [ -d /mnt/wb-ntfs/Branding ] && { [ -f /mnt/wb-ntfs/Branding/brand.json ] || [ -f /mnt/wb-ntfs/Branding/logo.png ]; }; then
      mkdir -p /etc/wipebench-kiosk
      cp -f /mnt/wb-ntfs/Branding/* /etc/wipebench-kiosk/ 2>/dev/null || true
      log "Loaded organization branding from P3/Branding/"
    fi
    # Auto-connect Wi-Fi if Boot Stick Wi-Fi config was staged on P3/Wifi/stick-wifi.json
    if [ -f /mnt/wb-ntfs/Wifi/stick-wifi.json ]; then
      log "Found P3/Wifi/stick-wifi.json — starting background Wi-Fi auto-connect..."
      python3 /opt/wipebench-station/netmanager.py --apply-stick-wifi /mnt/wb-ntfs/Wifi/stick-wifi.json >>"$LOG" 2>&1 &
    fi
    # Persist wipe logs & certificates right on the WipeBench USB stick when mounted RW
    if mkdir -p /mnt/wb-ntfs/Evidence/dockwipe/certificates 2>/dev/null; then
      if [ ! -L /var/lib/dockwipe ]; then
        rm -rf /var/lib/dockwipe
        ln -sfn /mnt/wb-ntfs/Evidence/dockwipe /var/lib/dockwipe
      fi
    else
      log "WARN: /mnt/wb-ntfs is read-only; keeping wipe logs in /var/lib/dockwipe"
    fi
  else
    log "WARN: could not mount P3 ($USB_P3) at /mnt/wb-ntfs"
  fi
fi

# Start WipeBench Kiosk web backend on :8080 if not already running
if ! curl -sf http://127.0.0.1:8080/api/system >/dev/null 2>&1; then
  log "Starting station-web.py on :8080..."
  nohup python3 /opt/wipebench-station/station-web.py >/var/log/wipebench-station.log 2>&1 &
  API_OK=0
  for _ in $(seq 1 40); do
    if curl -sf http://127.0.0.1:8080/api/system >/dev/null 2>&1; then
      API_OK=1
      break
    fi
    sleep 0.5
  done
  if [ "$API_OK" -ne 1 ]; then
    log "ERROR: station-web.py did not respond on :8080!"
    tail -n 30 /var/log/wipebench-station.log 2>/dev/null || true
  else
    log "station-web.py is live on :8080"
  fi
fi

# Auto-detect native screen width for crisp HiDPI scaling on CF-33, Precision 5470, 4K, etc.
W=0
if command -v xdpyinfo >/dev/null 2>&1; then
  DIM="$(xdpyinfo 2>/dev/null | awk '/dimensions:/ {print $2; exit}' || true)"
  W="${DIM%%x*}"
fi
if ! [[ "${W:-}" =~ ^[0-9]+$ ]] || [ "${W:-0}" -eq 0 ]; then
  W=0
  for m in /sys/class/drm/card*-*/modes; do
    [ -r "$m" ] || continue
    st="$(dirname "$m")/status"
    if [ -r "$st" ] && [ "$(cat "$st" 2>/dev/null || true)" = "connected" ]; then
      first="$(head -n 1 "$m" 2>/dev/null || true)"
      cand="${first%%x*}"
      if [[ "${cand:-}" =~ ^[0-9]+$ ]] && [ "$cand" -gt "$W" ]; then W="$cand"; fi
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
log "Display width=${W}px -> Chromium scale=$SCALE"

# Disable screen blanking / DPMS and launch full-screen kiosk browser
xset s off -dpms s noblank 2>/dev/null || true
BROWSER="$(command -v chromium || command -v chromium-browser || command -v google-chrome-stable || true)"
if [ -z "$BROWSER" ]; then
  log "ERROR: No Chromium/Chrome browser found for Live Kiosk."
  exec xfce4-terminal --title="WipeBench Kiosk Error" -e "bash -c 'cat $LOG; read -r -p \"Press Enter...\" _'"
fi

mkdir -p /tmp/wb-live-chrome/Default
cat > /tmp/wb-live-chrome/Default/Preferences <<'EOF'
{"credentials_enable_service":false,"credentials_enable_autosignin":false,"profile":{"password_manager_enabled":false},"autofill":{"enabled":false,"profile_enabled":false,"credit_card_enabled":false}}
EOF

log "Launching $BROWSER in kiosk mode..."
exec "$BROWSER" \
  --no-sandbox \
  --kiosk \
  --start-fullscreen \
  --no-first-run \
  --noerrdialogs \
  --disable-infobars \
  --disable-session-crashed-bubble \
  --disable-features=TranslateUI,PasswordManagerOnboarding \
  --password-store=basic \
  --overscroll-history-navigation=0 \
  --force-device-scale-factor="$SCALE" \
  --user-data-dir=/tmp/wb-live-chrome \
  http://127.0.0.1:8080
