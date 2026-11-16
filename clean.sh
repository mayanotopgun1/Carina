#!/usr/bin/env bash
set -euo pipefail

PROJECT_ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
RUNS_DIR="$PROJECT_ROOT/Carina_A/runs"

if [[ ! -d "$RUNS_DIR" ]]; then
    exit 0
fi

# Keep Carina_A/runs itself and remove every run directory or file beneath it.
find "$RUNS_DIR" -mindepth 1 -maxdepth 1 -exec rm -rf -- {} +
echo "已清理: $RUNS_DIR"
