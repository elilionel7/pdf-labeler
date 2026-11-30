#!/bin/zsh
# Start the review web app: sets up its own .venv on first run, then opens
# the browser. Leaves the desktop app and its .venv alone.
set -e
cd "$(dirname "$0")"
if [ ! -x .venv/bin/python ]; then
  # LangGraph needs Python 3.10+; macOS's own python3 can be older.
  for py in python3.13 python3.12 python3.11 python3.10 python3; do
    if command -v $py >/dev/null && $py -c 'import sys; sys.exit(sys.version_info < (3, 10))'; then
      PY=$py; break
    fi
  done
  if [ -z "$PY" ]; then
    echo "Needs Python 3.10 or newer. Install it with:  brew install python@3.12"
    exit 1
  fi
  $PY -m venv .venv
  .venv/bin/pip install -q -r requirements.txt
fi
(sleep 2 && open "http://127.0.0.1:8765") &
exec .venv/bin/python web.py
