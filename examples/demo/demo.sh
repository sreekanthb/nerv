#!/bin/sh
# nerv demo: reseed the pocket-notes board, then run a relay and the dashboard.
# No agents are started. Ctrl-C stops everything.
#   ./demo.sh            # dashboard on http://127.0.0.1:8766
#   PORT=9000 ./demo.sh
#   ./demo.sh --no-reset # keep the current board (e.g. after sending chats)
set -eu
cd "$(dirname "$0")"
PORT="${PORT:-8766}"

NERV="$(command -v nerv || true)"
[ -n "$NERV" ] || { echo "nerv is not on PATH; install it first (see the main README)." >&2; exit 1; }
# Use the interpreter nerv is installed with, so seed.py can import it.
PYTHON="$(head -n 1 "$NERV" | sed -n 's/^#!//p')"
"$PYTHON" -c 'import nerv' 2>/dev/null || PYTHON=python3

if [ "${1:-}" != "--no-reset" ]; then
  "$PYTHON" seed.py
fi

pids=""
cleanup() { [ -n "$pids" ] && kill $pids 2>/dev/null; wait 2>/dev/null; echo; echo "Demo stopped."; }
trap cleanup EXIT INT TERM

"$NERV" --root . relay >/dev/null 2>&1 & pids="$pids $!"
"$NERV" --root . serve --port "$PORT" & pids="$pids $!"
echo "Dashboard: http://127.0.0.1:$PORT  (Ctrl-C to stop)"
wait
