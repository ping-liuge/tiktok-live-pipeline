#!/bin/bash
# 只需运行一次: 在视频文件夹里生成拖放 App
set -e
HERE="$(cd "$(dirname "$0")" && pwd)"
LIB="$HOME/Library/Application Support/SubtitleTool"
APP="$(dirname "$HERE")/阿语字幕.app"
mkdir -p "$LIB"
cp -R "$HERE/"*.sh "$HERE/"*.py "$HERE/"*.txt "$HERE/fonts" "$LIB/"
printf %s "$HERE" > "$LIB/source.txt"
[ -d "$APP" ] && rm -rf "$APP"
osacompile -o "$APP" "$HERE/app.applescript"
if ! "$(brew --prefix ffmpeg-full 2>/dev/null)/bin/ffmpeg" -version >/dev/null 2>&1; then
  echo "正在安装带字幕组件的 ffmpeg..."; brew install ffmpeg-full
fi
open -R "$APP"
echo "装好了: 把视频拖到「阿语字幕」图标上就行"
