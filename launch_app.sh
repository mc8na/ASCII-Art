#!/usr/bin/env bash
set -e

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT"

PYTHON="python3"
if [[ -x "$ROOT/.venv/bin/python" ]]; then
  PYTHON="$ROOT/.venv/bin/python"
elif ! command -v python3 >/dev/null 2>&1; then
  echo "Python 3 is required. Install it with your system package manager or python.org, then retry." >&2
  exit 1
fi

missing=""
for module in reportlab fitz fontTools; do
  "$PYTHON" -c "import $module" >/dev/null 2>&1 || missing="$missing $module"
done
if [[ -n "$missing" ]]; then
  echo "Missing Python dependencies:${missing}" >&2
  echo "Create a virtual environment and run: python3 -m pip install -r requirements.txt" >&2
  exit 1
fi

exec "$PYTHON" "$ROOT/local_app.py" "$@"
