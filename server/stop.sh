#!/bin/bash
# Stop ssh-screen v3.
set -u
DIR=$(cd -- "$(dirname -- "$0")" && pwd)
cd "$DIR" || exit 1

stopped=0
if [ -f ssh-screen.pid ]; then
    pid=$(cat ssh-screen.pid)
    if kill "$pid" 2>/dev/null; then
        echo "stopped pid $pid"
        stopped=1
    fi
    rm -f ssh-screen.pid
fi
if pkill -f '[s]creen_server.py' 2>/dev/null; then
    stopped=1
fi
if [ "$stopped" -eq 1 ]; then
    echo "stopped"
else
    echo "not running"
fi
