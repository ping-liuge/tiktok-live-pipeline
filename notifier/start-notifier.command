#!/bin/bash
cd "$(dirname "$0")" || exit 1
# token 和 Telegram 编号放在同一个文件夹的 .env 里（隐藏文件；Finder 里按 Command+Shift+. 能看到）
set -a; . ./.env; set +a
exec ./tt-venv/bin/python tiktok_live_notifier.py
