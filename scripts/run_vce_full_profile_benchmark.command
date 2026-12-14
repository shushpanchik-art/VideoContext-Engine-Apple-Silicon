#!/bin/bash
set -Eeuo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)"
PROJECT="${VCE_PROJECT_DIR:-$ROOT}"
PYTHON="${VCE_BENCH_PYTHON:-$PROJECT/.venv/bin/python}"
if [[ ! -x "$PYTHON" ]]; then
  PYTHON="$(command -v python3 || true)"
fi
if [[ -z "$PYTHON" || ! -x "$PYTHON" ]]; then
  echo "ERROR: не найден Python 3.10+." >&2
  exit 2
fi

exec "$PYTHON" "$ROOT/scripts/vce_full_profile_benchmark.py" \
  --project "$PROJECT" --video "${VCE_VIDEO_PATH:-$HOME/Downloads/video.mp4}" "$@"
