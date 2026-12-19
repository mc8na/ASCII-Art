#!/usr/bin/env bash
set -e

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT"

if ! command -v python3 >/dev/null 2>&1; then
  echo "Python 3 is required. Install it with your system package manager or python.org, then retry." >&2
  exit 1
fi

if [[ ! -x "$ROOT/ppm-ascii" ]]; then
  echo "The ppm-ascii converter is missing or not executable." >&2
  echo "Build it from the cloned repository with the GCC command documented in README." >&2
  exit 1
fi

missing=""
for module in reportlab fitz fontTools; do
  python3 -c "import $module" >/dev/null 2>&1 || missing="$missing $module"
done
if [[ -n "$missing" ]]; then
  echo "Missing Python dependencies:${missing}" >&2
  echo "Create a virtual environment and run: python3 -m pip install -r requirements.txt" >&2
  exit 1
fi

exec python3 "$ROOT/local_app.py" "$@"
