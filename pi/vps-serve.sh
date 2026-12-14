#!/bin/sh
# Keep the existing web service unless the synced application changed.
set -eu
BASE="$HOME/deepal-obd"
PORT="${1:-8080}"
PIDFILE="$BASE/serve.pid"
cd "$BASE"
exec 9>"$BASE/serve.lock"
flock 9
password=$(cat "$BASE/web_password")
[ -n "$password" ] || exit 1
version=$(cksum app/deepal_s05/*.py | cksum)
pid=$(cat "$PIDFILE" 2>/dev/null || true)
case "$pid" in ''|*[!0-9]*|0|1) pid="" ;; esac
if [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; then
    # A stale PID file after a reboot may refer to a different program.
    command=$(tr '\000' ' ' < "/proc/$pid/cmdline" 2>/dev/null || true)
    case "$command" in
        *" -m deepal_s05 serve --data-dir $BASE/data "*)
            if [ "$(cat serve.version 2>/dev/null || true)" = "$version" ]; then
                exit 0
            fi
            kill -TERM "$pid"
            sleep 1 ;;
    esac
fi
env OBD_WEB_PASSWORD="$password" PYTHONPATH="$BASE/app" \
    nohup python3 -m deepal_s05 serve --data-dir "$BASE/data" \
    --host 0.0.0.0 --http-port "$PORT" > "$BASE/serve.log" 2>&1 9>&- </dev/null &
pid=$!
sleep 1
kill -0 "$pid"
echo "$pid" > "$PIDFILE"
echo "$version" > serve.version
