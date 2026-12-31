#!/usr/bin/env python3
"""listen.py video raw.srt words.json model -- main pass, then a second listen to silent-looking gaps that do have sound."""
import json, os, re, subprocess, sys
sys.dont_write_bytecode = True
import numpy as np
import mlx_whisper
from common import FAKE, FILLER, norm, write_srt

video, raw, wj, MODEL = sys.argv[1:5]
HEAT, SR = (0.0, 0.2, 0.4, 0.6), 16000
GAP, LIMIT = 6.0, 900          # re-listen to gaps over 6 s, at most 15 minutes in total

def go(audio, **kw):
    return mlx_whisper.transcribe(audio, path_or_hf_repo=MODEL, language="ar", temperature=HEAT, word_timestamps=True,
                                  condition_on_previous_text=False, **kw)["segments"]

def pack(segs, shift=0.0):
    out = []
    for s in segs:
        ws = [{"word": w["word"], "start": float(w["start"]) + shift, "end": float(w["end"]) + shift} for w in s.get("words", [])]
        if ws and s["text"].strip(): out.append(ws)
    return out

# 直播录像常有丢包留下的音频空隙: 先按时间轴补静音再听, 否则越往后字幕越提前
SYNC = "aresample=async=1:first_pts=0"

def load(path):
    r = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-i", path, "-vn", "-af", SYNC, "-ac", "1", "-ar", str(SR),
                        "-f", "s16le", "-"], capture_output=True)
    if r.returncode or not r.stdout: return path         # 解码不了就交给 Whisper 自己读
    return np.frombuffer(r.stdout, np.int16).astype(np.float32) / 32768

def sound(a, b):
    r = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-ss", str(a), "-t", str(b - a), "-i", video, "-vn", "-af",
                        SYNC + ",highpass=f=90,lowpass=f=7500,dynaudnorm=f=250:g=11", "-ac", "1", "-ar", str(SR), "-f", "s16le", "-"], capture_output=True)
    return np.frombuffer(r.stdout, np.int16).astype(np.float32) / 32768

def believable(s):
    ks = norm(s["text"]).split()
    return (ks and not FAKE.search(s["text"]) and not all(FILLER.match(k) for k in ks) and s["avg_logprob"] > -0.75
            and s["no_speech_prob"] < .6 and s["compression_ratio"] < 2.2 and (len(ks) < 6 or len(set(ks)) > len(ks) * .45))

segs = pack(go(load(video), verbose=True, hallucination_silence_threshold=2.0))
kept = [s for s in segs if not FAKE.search(" ".join(w["word"] for w in s))]
if not kept: sys.exit("没有听到能识别的说话声")
gaps, spent, extra = [], 0.0, []
for x, y in zip(kept, kept[1:]):
    a, b = x[-1]["end"], y[0]["start"]
    if b - a > GAP: gaps.append((a, b))
if gaps: print(f"有 {len(gaps)} 段空白超过 {GAP:.0f} 秒，再听一遍", flush=True)
for a, b in gaps:
    t = a
    while t < b - 1 and spent < LIMIT:
        end = min(t + 25, b); audio = sound(t, end); t0, t = t, end
        if len(audio) < SR or float(np.sqrt((audio ** 2).mean())) < .01: continue
        spent += end - t0
        extra += pack([s for s in go(audio, verbose=None) if believable(s)], t0)
if gaps: print(f"补回 {len(extra)} 句", flush=True)
kept = sorted(kept + extra, key=lambda s: s[0]["start"])
json.dump(kept, open(wj, "w", encoding="utf-8"), ensure_ascii=False)
write_srt(raw, [(s[0]["start"], s[-1]["end"], "".join(w["word"] if w["word"].startswith(" ") else " " + w["word"] for w in s).strip()) for s in kept])
