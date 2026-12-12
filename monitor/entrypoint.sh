#!/bin/bash
set -e

DATA_DIR="${DATA_DIR:-/data}"
echo "[entrypoint] DATA_DIR=$DATA_DIR"

# Seed mercari_config.json from bundled copy on first boot
if [ ! -f "$DATA_DIR/mercari_config.json" ]; then
    echo "[entrypoint] Seeding mercari_config.json to volume..."
    cp /app/mercari_config.json "$DATA_DIR/mercari_config.json"
fi

# Seed proxies.txt from base64 env var on first boot (kept for compatibility)
if [ ! -f "$DATA_DIR/proxies.txt" ]; then
    if [ -n "$PROXIES_B64" ]; then
        echo "[entrypoint] Seeding proxies.txt from PROXIES_B64..."
        echo "$PROXIES_B64" | base64 -d > "$DATA_DIR/proxies.txt"
    fi
fi

echo "[entrypoint] Starting Discord bot..."
python -u /app/mercari_bot.py &
BOT_PID=$!

echo "[entrypoint] Starting monitor..."
python -u /app/mercari_monitor.py &
MONITOR_PID=$!

# Exit container if either process dies
wait -n $BOT_PID $MONITOR_PID
EXIT_CODE=$?
echo "[entrypoint] A process exited (code $EXIT_CODE), stopping container..."
kill $BOT_PID $MONITOR_PID 2>/dev/null || true
exit $EXIT_CODE
