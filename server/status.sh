#!/bin/bash
# Show what the local server is doing (health, pid, frames, fps, CPU, memory).
set -u
DIR=$(cd -- "$(dirname -- "$0")" && pwd)
cd "$DIR" || exit 1
PORT=${SSH_SCREEN_PORT:-8000}

report() {
    python3 - "$1" "$2" <<'PY'
import sys
import urllib.request
try:
    with urllib.request.urlopen("http://127.0.0.1:%s%s" % (sys.argv[1], sys.argv[2]),
                                timeout=2) as r:
        sys.stdout.write(r.read().decode())
except Exception:
    sys.stdout.write("(no answer)")
PY
}

echo -n "health : "
report "$PORT" /health
echo
echo -n "stats  : "
report "$PORT" /stats
echo

if [ -f ssh-screen.pid ]; then
    pid=$(cat ssh-screen.pid)
    ps -o pid,etime,pcpu,rss,args -p "$pid" 2>/dev/null | tail -n +1
fi
