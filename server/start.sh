#!/bin/bash
# Start ssh-screen v3 (VA-API H.264 + MIT-SHM TurboJPEG + Dual WebSockets).

set -u
DIR=$(cd -- "$(dirname -- "$0")" && pwd)
cd "$DIR" || exit 1

PORT=${SSH_SCREEN_PORT:-8000}
BIND=${SSH_SCREEN_BIND:-0.0.0.0}
FPS=${SSH_SCREEN_FPS:-30}
QUALITY_PRESET=${SSH_SCREEN_QUALITY_PRESET:-balanced}
IDLE_SLEEP=${SSH_SCREEN_IDLE_SLEEP:-300}
TOKEN=${SSH_SCREEN_TOKEN:-}

health() {
    python3 - "$1" <<'PY'
import sys, urllib.request
try:
    with urllib.request.urlopen("http://127.0.0.1:%s/health" % sys.argv[1], timeout=2) as r:
        sys.stdout.write(r.read().decode())
except Exception:
    pass
PY
}

if [ -f ssh-screen.pid ]; then
    kill "$(cat ssh-screen.pid)" 2>/dev/null
    rm -f ssh-screen.pid
    sleep 0.2
fi
pkill -f '[s]creen_server.py' 2>/dev/null
sleep 0.3

setsid nohup env SSH_SCREEN_PORT="$PORT" \
                   SSH_SCREEN_BIND="$BIND" \
                   SSH_SCREEN_FPS="$FPS" \
                   SSH_SCREEN_QUALITY_PRESET="$QUALITY_PRESET" \
                   SSH_SCREEN_IDLE_SLEEP="$IDLE_SLEEP" \
                   SSH_SCREEN_TOKEN="$TOKEN" \
    python3 screen_server.py >> ssh-screen.log 2>&1 < /dev/null &
echo $! > ssh-screen.pid

sleep 1.2
if [ "$(health "$PORT")" = "ok" ]; then
    echo "ssh-screen v3 running on $BIND:$PORT   fps=$FPS   pid=$(cat ssh-screen.pid)"
else
    echo "ssh-screen v3 did not answer on port $PORT.  Log tail:"
    tail -n 30 ssh-screen.log 2>/dev/null
    exit 1
fi
