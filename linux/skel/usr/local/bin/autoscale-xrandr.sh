#!/usr/bin/env bash

# Wait a bit so X and XFCE are fully started
sleep 2

# Detect the first connected output
OUTPUT=$(xrandr | awk '/ connected/{print $1; exit}')
[ -z "$OUTPUT" ] && exit 0

# Get current active resolution (first mode with a *)
CUR_RES=$(xrandr | awk '/\*/ {print $1; exit}')
WIDTH=${CUR_RES%x*}

echo "Detected output: $OUTPUT, resolution: $CUR_RES"

# Helper: choose a lower-res mode if available
choose_mode() {
    local out="$1"
    # list modes under that output
    xrandr | awk -v o="$out" '
        $1 == o && $2 == "connected" { inblock=1; next }
        inblock && NF==0 { inblock=0 }
        inblock { print $1 }
    '
}

# Default: do nothing
TARGET_MODE=""

if [ "$WIDTH" -ge 2560 ]; then
    echo "Hi-DPI panel detected (width >= 2560). Looking for a 1920-wide mode..."
    MODES=$(choose_mode "$OUTPUT")
    if echo "$MODES" | grep -q "^1920x1200$"; then
        TARGET_MODE="1920x1200"
    elif echo "$MODES" | grep -q "^1920x1080$"; then
        TARGET_MODE="1920x1080"
    fi
elif [ "$WIDTH" -eq 1920 ]; then
    echo "1080p panel detected. Looking for 1280x720..."
    MODES=$(choose_mode "$OUTPUT")
    if echo "$MODES" | grep -q "^1280x720$"; then
        TARGET_MODE="1280x720"
    fi
fi

if [ -n "$TARGET_MODE" ]; then
    echo "Switching $OUTPUT to $TARGET_MODE for larger UI..."
    # Reset any scaling first
    xrandr --output "$OUTPUT" --scale 1x1 || true
    xrandr --output "$OUTPUT" --mode "$TARGET_MODE" || echo "Failed to set $TARGET_MODE on $OUTPUT"
else
    echo "No suitable lower-res mode found or not needed; leaving as-is."
fi
