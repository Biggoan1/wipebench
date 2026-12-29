#!/usr/bin/env bash
# WipeBench 3.0 — One-Line Linux Installer
#
# Usage:
#   curl -fsSL https://raw.githubusercontent.com/Biggoan1/wipebench/main/install.sh | sudo bash
#
# Optional environment variables:
#   WIPEBENCH_BRANCH=main                  Git branch to install/update
#   WIPEBENCH_REPO=/srv/wipebench/repo     Git checkout path
#   WIPEBENCH_DIR=/opt/wipebench-station   Installed runtime directory
#   WIPEBENCH_IMAGES=/srv/wipebench/images Master images/drivers/payload root
#   WIPEBENCH_BRAND_DIR=/etc/wipebench-kiosk Organization branding config dir
#   WIPEBENCH_PORT=8080                    Web UI listen port
#   WIPEBENCH_KIOSK_DISPLAY=0              Set to 1 to also install tty1 Sway+Chrome kiosk service
#   WIPEBENCH_SKIP_APT=0                   Set to 1 to skip package manager installs

set -euo pipefail

REPO_URL="${WIPEBENCH_REPO_URL:-https://github.com/Biggoan1/wipebench.git}"
BRANCH="${WIPEBENCH_BRANCH:-main}"
REPO_DIR="${WIPEBENCH_REPO:-/srv/wipebench/repo}"
APP_DIR="${WIPEBENCH_DIR:-/opt/wipebench-station}"
IMG_DIR="${WIPEBENCH_IMAGES:-/srv/wipebench/images}"
WORK_DIR="${WIPEBENCH_WORK:-/srv/wipebench/work}"
BRAND_DIR="${WIPEBENCH_BRAND_DIR:-/etc/wipebench-kiosk}"
PORT="${WIPEBENCH_PORT:-8080}"
KIOSK_DISPLAY="${WIPEBENCH_KIOSK_DISPLAY:-0}"
SKIP_PKGS="${WIPEBENCH_SKIP_APT:-0}"

say()  { printf '\033[1;36m%s\033[0m\n' "$*"; }
ok()   { printf '\033[1;32m[OK]\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m[WARN]\033[0m %s\n' "$*"; }
err()  { printf '\033[1;31m[ERROR]\033[0m %s\n' "$*" >&2; exit 1; }

[ "$(uname -s)" = "Linux" ] || err "This installer is for Linux. On Windows run: irm https://raw.githubusercontent.com/Biggoan1/wipebench/main/install.ps1 | iex"

if [ "$(id -u)" -ne 0 ]; then
  if command -v sudo >/dev/null 2>&1; then
    if [ -f "$0" ]; then
      exec sudo -E bash "$0" "$@"
    else
      err "Run with sudo: curl -fsSL https://raw.githubusercontent.com/Biggoan1/wipebench/${BRANCH}/install.sh | sudo bash"
    fi
  else
    err "Please run as root (sudo not found)."
  fi
fi

say "======================================================================"
say "   WIPEBENCH 3.0 LINUX INSTALLER"
say "======================================================================"

# 1. Install system dependencies
if [ "$SKIP_PKGS" != "1" ]; then
  if command -v apt-get >/dev/null 2>&1; then
    say "[1/5] Installing dependencies via apt-get..."
    export DEBIAN_FRONTEND=noninteractive
    apt-get update -qq
    CORE_PKGS=(
      python3 git curl ca-certificates tar zstd gzip openssl rsync
      parted gdisk dosfstools ntfs-3g e2fsprogs nvme-cli smartmontools
      hdparm usbutils efibootmgr cabextract
    )
    OPT_PKGS=(
      nwipe wimtools p7zip-full innoextract python3-hivex python3-yaml
    )
    apt-get install -y -qq "${CORE_PKGS[@]}"
    for p in "${OPT_PKGS[@]}"; do
      apt-get install -y -qq "$p" 2>/dev/null || warn "Optional apt package unavailable: $p"
    done
    ok "Debian/Ubuntu dependencies installed."
  elif command -v dnf >/dev/null 2>&1; then
    say "[1/5] Installing dependencies via dnf..."
    dnf install -y -q python3 git curl ca-certificates tar zstd gzip openssl rsync \
      parted gdisk dosfstools ntfs-3g e2fsprogs nvme-cli smartmontools \
      hdparm usbutils efibootmgr cabextract wimlib-utils p7zip python3-pyyaml || true
    for p in nwipe innoextract python3-hivex; do
      dnf install -y -q "$p" 2>/dev/null || warn "Optional dnf package unavailable: $p"
    done
    ok "Fedora/RHEL dependencies installed."
  elif command -v pacman >/dev/null 2>&1; then
    say "[1/5] Installing dependencies via pacman..."
    pacman -Sy --noconfirm --needed python git curl ca-certificates tar zstd gzip openssl rsync \
      parted gptfdisk dosfstools ntfs-3g e2fsprogs nvme-cli smartmontools \
      hdparm usbutils efibootmgr cabextract wimlib p7zip python-yaml || true
    for p in nwipe innoextract; do
      pacman -S --noconfirm --needed "$p" 2>/dev/null || warn "Optional pacman package unavailable: $p"
    done
    ok "Arch dependencies installed."
  else
    warn "Unknown package manager; ensure python3, tar, zstd, openssl, parted, gdisk, dosfstools, ntfs-3g, nvme-cli, smartmontools, nwipe, and wimlib are installed."
  fi
else
  say "[1/5] Skipping package installation (WIPEBENCH_SKIP_APT=1)."
fi

command -v python3 >/dev/null 2>&1 || err "python3 is required."

# 2. Fetch or update WipeBench repository
say "[2/5] Fetching WipeBench (${BRANCH}) into ${REPO_DIR}..."
mkdir -p "$(dirname "$REPO_DIR")"
if command -v git >/dev/null 2>&1 && [ -d "${REPO_DIR}/.git" ]; then
  git -C "$REPO_DIR" fetch origin "$BRANCH"
  git -C "$REPO_DIR" checkout "$BRANCH"
  git -C "$REPO_DIR" pull --ff-only origin "$BRANCH"
elif command -v git >/dev/null 2>&1 && [ ! -e "$REPO_DIR" ]; then
  git clone --branch "$BRANCH" "$REPO_URL" "$REPO_DIR"
else
  TMP_TAR="$(mktemp /tmp/wipebench-XXXXXX.tar.gz)"
  TMP_EXT="$(mktemp -d /tmp/wipebench-ext-XXXXXX)"
  trap 'rm -rf "$TMP_TAR" "$TMP_EXT"' EXIT
  curl -fsSL "https://github.com/Biggoan1/wipebench/archive/refs/heads/${BRANCH}.tar.gz" -o "$TMP_TAR"
  tar -xzf "$TMP_TAR" -C "$TMP_EXT"
  INNER="$(find "$TMP_EXT" -mindepth 1 -maxdepth 1 -type d | head -n 1)"
  [ -n "$INNER" ] || err "Downloaded archive was empty."
  mkdir -p "$REPO_DIR"
  rsync -a --delete "$INNER/" "$REPO_DIR/"
  rm -rf "$TMP_TAR" "$TMP_EXT"
  trap - EXIT
fi
ok "Source ready at ${REPO_DIR}"

# 3. Install runtime files into /opt/wipebench-station & prepare directories
say "[3/5] Installing Kiosk runtime into ${APP_DIR}..."
mkdir -p "$APP_DIR/config" "$APP_DIR/tools" "$APP_DIR/linux"
mkdir -p "$IMG_DIR/payload/sources" "$IMG_DIR/payload/Drivers" "$WORK_DIR" "$BRAND_DIR" /var/log/wipebench

install -m 644 "$REPO_DIR"/kiosk/*.py "$APP_DIR/"
[ -f "$REPO_DIR/LICENSE" ] && install -m 644 "$REPO_DIR/LICENSE" "$APP_DIR/LICENSE"
[ -f "$REPO_DIR/kiosk/grub.cfg" ] && install -m 644 "$REPO_DIR/kiosk/grub.cfg" "$APP_DIR/grub.cfg"
[ -f "$REPO_DIR/config/vendors.json" ] && install -m 644 "$REPO_DIR/config/vendors.json" "$APP_DIR/config/vendors.json"
[ -f "$REPO_DIR/config/match-rules.json" ] && install -m 644 "$REPO_DIR/config/match-rules.json" "$APP_DIR/config/match-rules.json"

for shf in "$REPO_DIR"/kiosk/*.sh; do
  [ -f "$shf" ] && install -m 755 "$shf" "$APP_DIR/$(basename "$shf")"
done
[ -f "$REPO_DIR/kiosk/wipebench-kiosk" ] && install -m 755 "$REPO_DIR/kiosk/wipebench-kiosk" "$APP_DIR/wipebench-kiosk"
[ -f "$REPO_DIR/tools/build-linux-image.sh" ] && install -m 755 "$REPO_DIR/tools/build-linux-image.sh" "$APP_DIR/tools/build-linux-image.sh"
[ -d "$REPO_DIR/linux" ] && rsync -a "$REPO_DIR/linux/" "$APP_DIR/linux/"

# Disable Chrome/Chromium password-save and autofill prompts on kiosk stations
for pdir in /etc/opt/chrome/policies/managed /etc/chromium/policies/managed; do
  mkdir -p "$pdir"
  cat > "$pdir/wipebench-kiosk.json" <<'POL'
{
  "PasswordManagerEnabled": false,
  "AutofillAddressEnabled": false,
  "AutofillCreditCardEnabled": false
}
POL
done
ok "Runtime files installed."

# 4. Install & enable systemd service
say "[4/5] Configuring systemd service (wipebench-station.service)..."
if command -v systemctl >/dev/null 2>&1 && [ -d /run/systemd/system ]; then
  cat > /etc/systemd/system/wipebench-station.service <<EOF
[Unit]
Description=WipeBench 3.0 Kiosk Web & Touch Console (:${PORT})
After=network-online.target local-fs.target
Wants=network-online.target

[Service]
Type=simple
ExecStart=/usr/bin/python3 ${APP_DIR}/station-web.py --host 0.0.0.0 --port ${PORT}
Restart=always
RestartSec=2
Environment=PYTHONUNBUFFERED=1
Environment=WIPEBENCH_IMAGES=${IMG_DIR}
Environment=WIPEBENCH_REPO=${REPO_DIR}
Environment=WIPEBENCH_WORK=${WORK_DIR}
Environment=WIPEBENCH_BRAND_DIR=${BRAND_DIR}

[Install]
WantedBy=multi-user.target
EOF

  if [ "$KIOSK_DISPLAY" = "1" ] && [ -f "$APP_DIR/wipebench-kiosk" ]; then
    install -m 755 "$APP_DIR/wipebench-kiosk" /usr/local/bin/wipebench-kiosk
    if [ -f "$REPO_DIR/kiosk/systemd/wipebench-kiosk.service" ]; then
      install -m 644 "$REPO_DIR/kiosk/systemd/wipebench-kiosk.service" /etc/systemd/system/wipebench-kiosk.service
      systemctl enable wipebench-kiosk.service 2>/dev/null || true
    fi
  fi

  systemctl daemon-reload
  systemctl enable wipebench-station.service >/dev/null 2>&1
  systemctl restart wipebench-station.service

  # 5. Verify live health
  say "[5/5] Verifying WipeBench Kiosk on http://127.0.0.1:${PORT} ..."
  READY=0
  VER_STR=""
  for _ in $(seq 1 20); do
    if OUT="$(curl -sf "http://127.0.0.1:${PORT}/api/system" 2>/dev/null)"; then
      VER_STR="$(printf '%s' "$OUT" | python3 -c 'import sys,json; print(json.load(sys.stdin).get("version_str",""))' 2>/dev/null || true)"
      READY=1
      break
    fi
    sleep 0.5
  done

  if [ "$READY" -eq 1 ]; then
    HOST_IP="$(hostname -I 2>/dev/null | awk '{print $1}')"
    ok "WipeBench Kiosk ${VER_STR} is running!"
    echo ""
    echo "  Local URL : http://127.0.0.1:${PORT}"
    [ -n "$HOST_IP" ] && echo "  LAN URL   : http://${HOST_IP}:${PORT}"
    echo "  Images    : ${IMG_DIR}"
    echo "  Service   : sudo systemctl status wipebench-station"
    echo ""
    echo "Next steps in the web UI (Tab 2: Build Stick):"
    echo "  1. Click 'Download Latest' in Linux OS Image (fetches verified GitHub Release)"
    echo "  2. Click 'Download Latest' in Windows 11 Image (fetches official Microsoft ESD)"
    echo "  3. Plug in a USB NVMe/SSD and click BUILD NEW STICK"
  else
    warn "Service started but did not answer /api/system within 10s. Check: sudo journalctl -u wipebench-station -n 40"
  fi
else
  warn "systemd not active (container/WSL). Run manually with:"
  echo "  sudo WIPEBENCH_IMAGES=${IMG_DIR} WIPEBENCH_BRAND_DIR=${BRAND_DIR} python3 ${APP_DIR}/station-web.py --host 0.0.0.0 --port ${PORT}"
fi
