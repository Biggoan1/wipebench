#!/usr/bin/env bash
# seal-custom-payload.sh — Encrypt a local custom payload folder (e.g. CustomJohn/)
# into /srv/wipebench/images/payload/CustomPayload.tar.gz.enc (AES-256-CBC + PBKDF2 200k).
# WipeBench Kiosk will prompt for the passphrase before building/upgrading a stick with
# "Include Custom Payload" checked and stream-decrypt straight onto the USB stick.
set -euo pipefail

SRC_DIR="${1:-/srv/wipebench/images/payload/CustomJohn}"
OUT_FILE="${2:-/srv/wipebench/images/payload/CustomPayload.tar.gz.enc}"
DELETE_PLAIN=0
for arg in "$@"; do
  [ "$arg" = "--delete-plaintext" ] && DELETE_PLAIN=1
done

if [ ! -d "$SRC_DIR" ]; then
  echo "ERROR: Source folder not found: $SRC_DIR" >&2
  echo "Usage: sudo $0 [/path/to/CustomFolder] [/path/to/CustomPayload.tar.gz.enc] [--delete-plaintext]" >&2
  exit 1
fi

PARENT="$(dirname "$SRC_DIR")"
BASE="$(basename "$SRC_DIR")"

if [ -z "${WB_CUSTOM_PASS:-}" ]; then
  read -r -s -p "Enter passphrase for encrypted custom payload: " PW1; echo ""
  read -r -s -p "Confirm passphrase: " PW2; echo ""
  if [ -z "$PW1" ] || [ "$PW1" != "$PW2" ]; then
    echo "ERROR: Passphrases do not match or are empty." >&2
    exit 1
  fi
  export WB_CUSTOM_PASS="$PW1"
fi

TMP_OUT="${OUT_FILE}.tmp"
trap 'rm -f "$TMP_OUT"' EXIT

echo "Encrypting $SRC_DIR -> $OUT_FILE (AES-256-CBC, PBKDF2 200,000 iterations)..."
tar -C "$PARENT" -czf - "$BASE" \
  | openssl enc -aes-256-cbc -pbkdf2 -iter 200000 -salt -pass env:WB_CUSTOM_PASS -out "$TMP_OUT"

echo "Verifying archive header..."
FIRST="$(openssl enc -d -aes-256-cbc -pbkdf2 -iter 200000 -pass env:WB_CUSTOM_PASS -in "$TMP_OUT" | tar -tzf - 2>/dev/null | head -n 1 || true)"
if [ -z "$FIRST" ]; then
  echo "ERROR: Verification failed!" >&2
  exit 1
fi
echo "Verified first entry: $FIRST"

chmod 600 "$TMP_OUT"
mv -f "$TMP_OUT" "$OUT_FILE"
trap - EXIT
ls -lh "$OUT_FILE"

if [ "$DELETE_PLAIN" -eq 1 ]; then
  echo "Removing plaintext folder $SRC_DIR..."
  rm -rf "$SRC_DIR"
  echo "Plaintext removed. Only the encrypted archive remains on disk."
else
  echo ""
  echo "Done! Test it in WipeBench Kiosk, then remove the plaintext folder when ready:"
  echo "  sudo rm -rf '$SRC_DIR'"
fi
