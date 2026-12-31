#!/usr/bin/env python3
"""Do the saved subtitles really belong to this video?
tail.py check video sub ffprobe   -> prints: ok | other | tail SECONDS
tail.py join part.srt whole.srt SECONDS
tail.py words part.json whole.json SECONDS"""
import json, os, subprocess, sys
sys.dont_write_bytecode = True
from common import read_srt, write_srt

cmd, a, b, c = sys.argv[1:5]
if cmd == "check":
    r = subprocess.run([c, "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", a], capture_output=True, text=True).stdout
    try: length = float(r.strip())
    except ValueError: print("ok"); sys.exit()
    rows = read_srt(b + ".srt")
    start, end = max(x[0] for x in rows), max(x[1] for x in rows)
    if start > length + 5: print("other")                  # subtitles go on after the video is over
    elif length - end > 25:
        lvl = subprocess.run(["ffmpeg", "-nostdin", "-hide_banner", "-ss", str(end), "-i", a, "-vn", "-af", "volumedetect", "-f", "null", "-"], capture_output=True, text=True).stderr
        loud = [float(l.split("mean_volume:")[1].split()[0]) for l in lvl.splitlines() if "mean_volume:" in l]
        print(f"tail {end:.2f}" if loud and loud[0] > -45 else "ok")
    else: print("ok")
elif cmd == "join":
    if os.path.exists(b):
        t = float(c); old = read_srt(b)
        write_srt(b, old + [(x + t, y + t, z) for x, y, z in read_srt(a)])
elif cmd == "words":
    if os.path.exists(b):
        t = float(c); old = json.load(open(b, encoding="utf-8"))
        old += [[{**w, "start": w["start"] + t, "end": w["end"] + t} for w in s] for s in json.load(open(a, encoding="utf-8"))]
        json.dump(old, open(b, "w", encoding="utf-8"), ensure_ascii=False)
