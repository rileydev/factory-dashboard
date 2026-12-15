#!/usr/bin/env bash
set -euo pipefail

REPO_DIR="${GC_REPO_DIR:-$(pwd)}"
cd "$REPO_DIR"

if [ ! -x ".venv/bin/pip" ]; then
  rm -rf .venv
  python3 -m venv .venv
  .venv/bin/pip install -q --upgrade pip setuptools
fi

.venv/bin/pip install -q -e ".[dev]"

for tool in ruff pyright pytest; do
  if [ ! -x ".venv/bin/$tool" ]; then
    echo "setup-env.sh: missing required tool .venv/bin/$tool" >&2
    exit 1
  fi
done
