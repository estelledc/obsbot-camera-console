#!/usr/bin/env bash
set -euo pipefail

DIR="$(cd "$(dirname "$0")" && pwd)"
PID_FILE="$DIR/.server.pid"
LOG_FILE="$DIR/server.log"
HOST="${OBSBOT_LISTEN_HOST:-127.0.0.1}"
PORT="${OBSBOT_PORT:-8766}"
URL="http://${HOST}:${PORT}"

is_running() {
  [[ -f "$PID_FILE" ]] && kill -0 "$(cat "$PID_FILE")" 2>/dev/null
}

case "${1:-start}" in
  ctl)
    shift
    exec python3 "$DIR/obsbotctl.py" "$@"
    ;;
  status)
    if is_running; then
      echo "running (pid $(cat "$PID_FILE")) at $URL"
    else
      echo "stopped"
      exit 1
    fi
    ;;
  stop)
    if is_running; then
      PID="$(cat "$PID_FILE")"
      kill "$PID" 2>/dev/null || true
      for _ in $(seq 1 30); do
        kill -0 "$PID" 2>/dev/null || break
        sleep 0.1
      done
      if kill -0 "$PID" 2>/dev/null; then
        kill -9 "$PID" 2>/dev/null || true
      fi
      rm -f "$PID_FILE"
      echo "stopped"
    else
      rm -f "$PID_FILE"
      echo "already stopped"
    fi
    ;;
  doctor)
    python3 "$DIR/obsbotctl.py" --pretty status
    ;;
  restart)
    "$0" stop || true
    shift || true
    exec "$0" "$@"
    ;;
  start|--daemon|--no-open)
    DAEMON=0
    NO_OPEN=0
    for arg in "$@"; do
      [[ "$arg" == "--daemon" ]] && DAEMON=1
      [[ "$arg" == "--no-open" ]] && NO_OPEN=1
    done
    if is_running; then
      echo "already running (pid $(cat "$PID_FILE")) at $URL"
      exit 0
    fi
    if [[ "$DAEMON" -eq 1 ]]; then
      nohup python3 "$DIR/server.py" >>"$LOG_FILE" 2>&1 &
      echo $! >"$PID_FILE"
      sleep 0.6
      echo "started daemon (pid $(cat "$PID_FILE")) at $URL"
      [[ "$NO_OPEN" -eq 0 ]] && command -v open >/dev/null && open "$URL" || true
    else
      [[ "$NO_OPEN" -eq 0 ]] && command -v open >/dev/null && (sleep 1 && open "$URL") &
      exec python3 "$DIR/server.py"
    fi
    ;;
  *)
    echo "Usage: $0 [start|--daemon|--no-open|status|stop|restart|doctor|ctl <args...>]"
    exit 2
    ;;
esac
