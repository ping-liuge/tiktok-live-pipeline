#!/usr/bin/env python3
"""make_ass.py 视频 阿语.srt 中文.srt 输出.ass ffprobe路径 [注音.srt] —— 排版: 上行注音，下行中文"""
import json, os, re, subprocess, sys
sys.dont_write_bytecode = True
import polish

video, ar_srt, zh_srt, out, ffprobe = sys.argv[1:6]
pron_srt = sys.argv[6] if len(sys.argv) > 6 else ""
HERE = os.path.dirname(os.path.abspath(__file__))

def conf(name):
    with open(os.path.join(HERE, name), encoding="utf-8-sig") as f:
        return [l.strip() for l in f if l.strip() and not l.lstrip().startswith("#")]

S = {k.strip(): v.strip() for k, v in (re.split("[=＝]", l, maxsplit=1) for l in conf("settings.txt") if re.search("[=＝]", l))}
def num(key, default):
    try: return float(S.get(key, default))
    except ValueError: return float(default)

def norm(t):
    t = re.sub(r"[\u064b-\u0652\u0640]", "", t)
    t = t.translate(str.maketrans("أإآىة", "ااايه"))
    return " " + " ".join(re.sub(r"[^\w\s]", " ", t).split()) + " "

phrases = []
for l in conf("phrases.txt"):
    p = [x.strip() for x in re.split(r"[|｜]", l)]
    if len(p) == 3: phrases.append((norm(p[0]).strip(), p[1], p[2]))
phrases.sort(key=lambda p: -len(p[0]))          # 长的优先，避免只认出半句

def sec(t):
    h, m, s = t.replace(",", ".").split(":")
    return int(h) * 3600 + int(m) * 60 + float(s)
def srt(path):
    res = []
    for b in re.split(r"\n\s*\n", open(path, encoding="utf-8-sig").read().strip()):
        l = b.splitlines()
        if len(l) > 2 and " --> " in l[1]:
            a, e = l[1].split(" --> ")
            res.append((sec(a), sec(e), l[2:]))
    return res

st = json.loads(subprocess.check_output([ffprobe, "-v", "error", "-select_streams", "v:0", "-show_streams", "-of", "json", video]))["streams"][0]
W, H = st["width"], st["height"]
rot = st.get("tags", {}).get("rotate", 0)
for d in st.get("side_data_list", []): rot = d.get("rotation", rot)
if abs(int(float(rot))) % 180 == 90: W, H = H, W

fs = min(W * 0.085, H * 0.075) * num("字号", 1)
col = re.sub("[^0-9A-Fa-f]", "", S.get("注音颜色", "FFE08A"))
col = col if len(col) == 6 else "FFE08A"
bgr = col[4:] + col[2:4] + col[:2]
mode = S.get("注音", "整句")
per, cap = int(num("每句最多注音", 2)), int(num("同一个词最多出现", 8))
arabic, used = {round(a, 2): " ".join(t) for a, _, t in srt(ar_srt)}, {}
full = {round(a, 2): " ".join(t) for a, _, t in srt(pron_srt)} if mode not in ("关", "常用词") and os.path.exists(pron_srt) else {}

def hits(text):
    t, found = norm(text), []
    for key, rom, zh in phrases:
        for k in (f" {key} ", f" و{key} "):
            if k in t:
                found.append((t.index(k), rom, zh)); t = t.replace(k, " " + "·" * (len(k) - 2) + " "); break
    found = [f for f in found if used.get(f[1], 0) < cap]
    found = sorted(found, key=lambda f: used.get(f[1], 0))[:per]     # 少见的优先
    for f in found: used[f[1]] = used.get(f[1], 0) + 1
    return [f"{r} {z}" for _, r, z in sorted(found)]

def ts(x):
    c = round(x * 100)
    return f"{c // 360000}:{c // 6000 % 60:02}:{c // 100 % 60:02}.{c % 100:02}"

items = []
for a, e, lines in srt(zh_srt):
    key = round(a, 2)
    if full: h = re.sub(r"[{}\\\\]", "", full.get(key, ""))
    else: h = "    ".join(hits(arabic.get(key, ""))) if mode != "关" else ""
    zh = polish.clean(arabic.get(key, ""), polish.flat(" ".join(lines))).replace("{", "(").replace("}", ")")
    items.append([a, e, zh, h])
shown = polish.pace(items)
rows = []
for a, e, zh, h in shown:
    text = r"\N".join(zh)
    if h: text = f"{{\\fs{fs * .66:.0f}\\c&H{bgr}&}}{h}{{\\fs{fs:.0f}\\c&HFFFFFF&}}\\N{text}"
    rows.append(f"Dialogue: 0,{ts(a)},{ts(e)},D,,0,0,0,,{{\\blur{fs * .012:.1f}}}{text}")

with open(out, "w", encoding="utf-8") as f:
    f.write(f"""[Script Info]
ScriptType: v4.00+
PlayResX: {W}
PlayResY: {H}
WrapStyle: 0
ScaledBorderAndShadow: yes
[V4+ Styles]
Format: Name,Fontname,Fontsize,PrimaryColour,SecondaryColour,OutlineColour,BackColour,Bold,Italic,Underline,StrikeOut,ScaleX,ScaleY,Spacing,Angle,BorderStyle,Outline,Shadow,Alignment,MarginL,MarginR,MarginV,Encoding
Style: D,Noto Sans CJK SC,{fs:.0f},&H00FFFFFF,&H00FFFFFF,&H00101010,&H80000000,-1,0,0,0,100,100,0,0,1,{fs * .05 * num("描边", 1):.1f},{fs * .015:.1f},2,{W * .04:.0f},{W * .04:.0f},{H * .105 * num("离底部", 1):.0f},1
[Events]
Format: Layer,Start,End,Style,Name,MarginL,MarginR,MarginV,Effect,Text
""" + "\n".join(rows) + "\n")
tagged = sum(bgr + "&}" in r for r in rows)
print(f"字幕 {len(items)} 句，合并成 {len(rows)} 屏，其中 {tagged} 屏带注音")
