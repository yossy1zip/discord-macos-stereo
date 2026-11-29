#!/bin/bash
# Double-click launcher for macOS Finder
set -euo pipefail
cd "$(dirname "$0")"

if command -v python3 >/dev/null 2>&1; then
    exec python3 discord_stereo_hub.py gui
else
    echo "python3 が見つかりませんでした。Homebrew または python.org から Python 3 をインストールしてください。"
    read -n 1 -s -r -p "何かキーを押して閉じる..."
    exit 1
fi
