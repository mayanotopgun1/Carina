#!/usr/bin/env bash
set -euo pipefail
CARINA_B_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
if [[ -d "$CARINA_B_DIR/runs" ]]; then
    find "$CARINA_B_DIR/runs" -mindepth 1 -maxdepth 1 ! -name '.current_case.json' -exec rm -rf -- {} +
fi
echo "已清理 Carina_B/runs，保留当前 case 选择"
