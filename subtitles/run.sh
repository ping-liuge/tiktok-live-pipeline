#!/bin/bash
# 用法: run.sh 视频1 [视频2 ...]   阿语听写 -> 中文翻译 -> 压入字幕
MODEL="${SUB_MODEL:-gemma4:12b}"
ASR="mlx-community/whisper-large-v3-mlx"
HERE="$(cd "$(dirname "$0")" && pwd)"
# 优先运行视频文件夹里的那份，以后改了脚本不用重新安装
if [ -f "$HERE/source.txt" ]; then
  src="$(cat "$HERE/source.txt")"
  [ "$src" != "$HERE" ] && [ -r "$src/run.sh" ] && exec bash "$src/run.sh" "$@"
fi
export PATH="$PATH:/opt/homebrew/bin:/usr/local/bin:$HOME/.local/bin"
for d in /Library/Frameworks/Python.framework/Versions/*/bin; do [ -d "$d" ] && PATH="$PATH:$d"; done

HINT=""; REDO=""
while :; do case "$1" in
  --hint) HINT="$2"; shift 2;;
  --redo) REDO=1; shift;;
  *) break;;
esac; done

say_() { printf '\n==== %s ====\n' "$1"; }
has_sub() { "$1" -hide_banner -filters 2>/dev/null | grep " subtitles " >/dev/null; }
note() { command -v osascript >/dev/null && osascript -e "display notification \"$1\" with title \"阿语字幕\"" >/dev/null 2>&1; }

command -v caffeinate >/dev/null && caffeinate -i -w $$ &

FF=""
for c in "$(brew --prefix ffmpeg-full 2>/dev/null)/bin/ffmpeg" "$(command -v ffmpeg)"; do
  [ -x "$c" ] && has_sub "$c" && { FF="$c"; break; }
done
command -v mlx_whisper >/dev/null || { echo "找不到 mlx_whisper，请先运行: pip3 install mlx-whisper"; exit 1; }
# mlx_whisper 会自己调用 ffmpeg，让它也用能正常工作的那个
[ -n "$FF" ] && export PATH="$(dirname "$FF"):$PATH"
ffmpeg -version >/dev/null 2>&1 || { echo "ffmpeg 无法运行，请先运行: brew install ffmpeg-full"; exit 1; }

up() { curl -s -m 3 http://localhost:11434 >/dev/null; }
if ! up; then
  echo "正在打开 Ollama..."; open /Applications/Ollama.app 2>/dev/null
  for i in $(seq 30); do up && break; sleep 1; done
fi
up || { echo "Ollama 没有启动，请手动打开后再试"; exit 1; }

one() {
  local v="$1" dir base out sub x tmp enc fps data ar new fit from t psrc
  [ -f "$v" ] || { echo "找不到文件: $v"; return 1; }
  dir="$(cd "$(dirname "$v")" && pwd)"; base="$(basename "$v")"; v="$dir/$base"; base="${base%.*}"
  out="$dir/$base"; sub="$dir/字幕文件/$base"
  data="$dir/字幕文件/数据/$base.json"
  mkdir -p "$dir/字幕文件" || { echo "没法在这里建文件夹: $dir"; return 1; }
  # 以前放在视频旁边的字幕，顺手收进来
  for x in .srt _zh.srt; do [ -f "$out$x" ] && [ ! -e "$sub$x" ] && mv "$out$x" "$sub$x"; done
  say_ "$base"
  tmp="$(mktemp -d "${TMPDIR:-/tmp}/sub.XXXXXX")"

  # 同名不等于同一个视频: 核对长度，字幕比视频长就是别的录像的，比视频短就只补听后面
  fit=""; from=""; t="$tmp/part"
  [ -s "$sub.srt" ] && [ ! -e "$dir/字幕文件/数据/$base.补听过" ] && fit="$(python3 "$HERE/tail.py" check "$v" "$sub" "$(dirname "${FF:-$(command -v ffmpeg)}")/ffprobe")"
  if [ "$fit" = "other" ]; then
    echo "      同名的旧字幕属于另一个更长的录像，改名保留，这个视频重新听"
    x="_旧_$(date +%m%d_%H%M%S)"
    mv "$sub.srt" "$sub$x.srt"; [ -f "$data" ] && mv "$data" "${data%.json}$x.json"
    for psrc in 句子 zh 注音; do [ -f "${sub}_$psrc.srt" ] && mv "${sub}_$psrc.srt" "${sub}_$psrc$x.srt"; done
  fi

  if [ -s "$sub.srt" ]; then echo "[1/3] 已有阿语字幕，直接使用"
    if [ "${fit% *}" = "tail" ]; then
      from="${fit#* }"; echo "      后面从第 ${from%.*} 秒起还没听写过，只补听这一段"
      mkdir -p "$dir/字幕文件/数据"
      ffmpeg -nostdin -v error -y -ss "$from" -i "$v" -vn -ac 1 -ar 16000 "$t.wav" \
        && python3 "$HERE/listen.py" "$t.wav" "$t.srt" "$t.json" "$ASR" && [ -s "$t.srt" ] || { from=""; echo "      后面没听到能识别的说话声"; }
    fi
  else
    echo "[1/3] 听写阿语（最慢的一步）"
    python3 "$HERE/listen.py" "$v" "$tmp/ar.srt" "$tmp/words.json" "$ASR"
    [ -s "$tmp/ar.srt" ] || { echo "听写失败，或视频里没有听到说话"; return 1; }
    cp "$tmp/ar.srt" "$sub.srt"; mkdir -p "$dir/字幕文件/数据"; cp "$tmp/words.json" "$data"
  fi

  # 断句: 新视频或重新翻译时做; 旧视频只重压就沿用原来的
  new=""; ar="$sub.srt"; [ -s "${sub}_句子.srt" ] && ar="${sub}_句子.srt"
  if [ ! -s "${sub}_zh.srt" ] || [ -n "$REDO" ]; then
    if [ -n "$from" ]; then
      python3 "$HERE/tail.py" join "$t.srt" "$sub.srt" "$from" && python3 "$HERE/tail.py" words "$t.json" "$data" "$from"
      : > "$dir/字幕文件/数据/$base.补听过"
    fi
    [ -s "$data" ] || data="-"
    python3 "$HERE/segment.py" "$sub.srt" "$data" "$tmp/seg.srt" && [ -s "$tmp/seg.srt" ] || { echo "断句失败"; return 1; }
    new=1
  fi
  if [ -s "${sub}_zh.srt" ] && [ -z "$REDO" ]; then echo "[2/3] 已有中文字幕，直接使用（想重翻，请在弹窗里选“重新翻译”）"
    if [ -n "$from" ]; then
      echo "      翻译补听的那一段"
      psrc="$t.srt"
      [ -s "${sub}_句子.srt" ] && python3 "$HERE/segment.py" "$t.srt" "$t.json" "$t.seg.srt" && psrc="$t.seg.srt"
      python3 "$HERE/translate_srt.py" "$psrc" "$t.zh.srt" "$MODEL" "$HINT" && [ -s "$t.zh.srt" ] || { echo "补听的那一段没翻完，原因见上面最后一行"; return 1; }
      if [ -s "${sub}_注音.srt" ]; then python3 "$HERE/romanise.py" "$psrc" "$t.pron.srt" "$MODEL"; fi
      python3 "$HERE/tail.py" join "$t.srt" "$sub.srt" "$from" && python3 "$HERE/tail.py" words "$t.json" "$data" "$from"
      python3 "$HERE/tail.py" join "$t.seg.srt" "${sub}_句子.srt" "$from" 2>/dev/null
      python3 "$HERE/tail.py" join "$t.zh.srt" "${sub}_zh.srt" "$from"
      [ -s "$t.pron.srt" ] && python3 "$HERE/tail.py" join "$t.pron.srt" "${sub}_注音.srt" "$from"
    fi
    [ "${fit% *}" = "tail" ] && : > "$dir/字幕文件/数据/$base.补听过"
  else
    echo "[2/3] 翻译成中文"
    python3 "$HERE/translate_srt.py" "$tmp/seg.srt" "$tmp/zh.srt" "$MODEL" "$HINT" && [ -s "$tmp/zh.srt" ] \
      || { echo "翻译没有完成，原因见上面最后一行"; return 1; }
    [ -s "${sub}_zh.srt" ] && mv "${sub}_zh.srt" "${sub}_zh_旧_$(date +%m%d_%H%M%S).srt"
    [ -s "${sub}_注音.srt" ] && mv "${sub}_注音.srt" "${sub}_注音_旧_$(date +%m%d_%H%M%S).srt"
    cp "$tmp/zh.srt" "${sub}_zh.srt"; cp "$tmp/seg.srt" "${sub}_句子.srt"; ar="${sub}_句子.srt"
  fi

  if grep -Eq '^注音 *= *(关|常用词)' "$HERE/settings.txt"; then :
  elif [ -s "${sub}_注音.srt" ]; then echo "      已有注音，直接使用"
  else
    echo "      给每句阿语写注音"
    python3 "$HERE/romanise.py" "$ar" "$tmp/pron.srt" "$MODEL" && [ -s "$tmp/pron.srt" ] \
      && cp "$tmp/pron.srt" "${sub}_注音.srt" || echo "      注音没写成，这次先只标常用词"
  fi

  if [ -z "$FF" ]; then
    echo "[3/3] 跳过压制: ffmpeg 缺字幕组件，请运行 brew install ffmpeg-full 后再拖一次"
    return 1
  fi
  echo "[3/3] 压入字幕"
  python3 "$HERE/make_ass.py" "$v" "$ar" "${sub}_zh.srt" "$tmp/sub.ass" "$(dirname "$FF")/ffprobe" "${sub}_注音.srt" \
    || { echo "字幕排版失败"; return 1; }
  cp -R "$HERE/fonts" "$tmp/fonts"
  # 画质优先: 按画面内容分配码率 (crf 17, 肉眼基本看不出损失)，文件大小跟着原片走
  enc="-c:v libx264 -preset medium -crf 17 -maxrate 8M -bufsize 16M"
  "$FF" -hide_banner -encoders 2>/dev/null | grep libx264 >/dev/null || enc="-c:v h264_videotoolbox -b:v 6000k"
  # 帧率跟原片一样 (25 帧硬变成 30 帧会一顿一顿的)；读不出来或高于 30 就用 30
  fps="$("$(dirname "$FF")/ffprobe" -v error -select_streams v:0 -show_entries stream=r_frame_rate -of csv=p=0 "$v" 2>/dev/null | head -1 \
    | awk -F/ '{ r = ($2 > 0) ? $1 / $2 : 0; if (r >= 10 && r <= 30.01) print $1 "/" $2; else print 30 }')"
  ( cd "$tmp" && "$FF" -nostdin -hide_banner -loglevel error -stats -y -i "$v" \
      -vf "ass=sub.ass:fontsdir=fonts" \
      -r "${fps:-30}" $enc -pix_fmt yuv420p -c:a aac -b:a 128k -movflags +faststart out.mp4 ) \
    && mv "$tmp/out.mp4" "${out}_注音.mp4" || { echo "压制失败"; return 1; }
  rm -rf "$tmp"
  echo "成品: ${out}_注音.mp4"
  command -v osascript >/dev/null && open -R "${out}_注音.mp4"
  return 0
}

bad=0
for f in "$@"; do one "$f" || bad=$((bad+1)); done
if [ $bad -eq 0 ]; then say_ "全部完成，可以关掉这个窗口"; note "全部完成"
else say_ "有 $bad 个视频没做完，请看上面的提示"; note "有视频没做完"; fi
exit $bad
