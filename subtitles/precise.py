#!/usr/bin/env python3
"""precise.py video -- three independent Arabic listening passes, saved side by side for checking."""
import os, subprocess, sys, time
sys.dont_write_bytecode = True
import numpy as np
import mlx_whisper

video = os.path.abspath(sys.argv[1])
base = os.path.splitext(os.path.basename(video))[0]
out_dir = os.path.join(os.path.dirname(video), "字幕文件"); os.makedirs(out_dir, exist_ok=True)
out = os.path.join(out_dir, base + "_precise.txt")
BIG, TURBO = "mlx-community/whisper-large-v3-mlx", "mlx-community/whisper-large-v3-turbo"
HEAT = (0.0, 0.2, 0.4, 0.6, 0.8, 1.0)       # only climbs when a result looks bad
SR = 16000

def ffmpeg():
    p = subprocess.run(["brew", "--prefix", "ffmpeg-full"], capture_output=True, text=True).stdout.strip() if any(
        os.access(os.path.join(d, "brew"), os.X_OK) for d in os.environ["PATH"].split(":")) else ""
    for c in (p + "/bin/ffmpeg", "/opt/homebrew/opt/ffmpeg-full/bin/ffmpeg", "ffmpeg"):
        try:
            if subprocess.run([c, "-version"], capture_output=True).returncode == 0: return c
        except OSError: pass
    sys.exit("No working ffmpeg. Run: brew install ffmpeg-full")

def load(filters):
    r = subprocess.run([FF, "-nostdin", "-v", "error", "-i", video, "-vn", "-af", filters, "-ac", "1", "-ar", str(SR), "-f", "s16le", "-"],
                       capture_output=True)
    if r.returncode or not r.stdout: sys.exit("Could not read the audio: " + r.stderr.decode()[-300:])
    return np.frombuffer(r.stdout, np.int16).astype(np.float32) / 32768

def listen(audio, model, prompt=None):
    return mlx_whisper.transcribe(audio, path_or_hf_repo=model, language="ar", temperature=HEAT, verbose=None,
                                  condition_on_previous_text=False, initial_prompt=prompt)["segments"]

def rows(segs, shift=0.0):
    return [(s["start"] + shift, s["end"] + shift, s["text"].strip(), s["avg_logprob"], s["no_speech_prob"]) for s in segs if s["text"].strip()]

def chunks(audio, size=20, step=17):
    """Short overlapping windows, each reminded of the dialect: a genuinely different listen."""
    hint = "هلا والله، شحالكم؟ وش اخباركم؟ الحين، ما ادري ليش، وايد زين. يلا خلاص."
    res, total = [], len(audio) / SR
    t = 0
    while t < total:
        res += rows(listen(audio[int(t * SR):int((t + size) * SR)], BIG, hint), t)
        print(f"  {min(t + size, total):.0f}/{total:.0f}s", flush=True); t += step
    return res

FF = ffmpeg()
raw, clean = load("anull"), load("highpass=f=90,lowpass=f=7500,dynaudnorm=f=250:g=11")
passes = []
for name, job in (("A large-v3, original sound", lambda: rows(listen(raw, BIG))),
                  ("B large-v3, cleaned sound, short windows", lambda: chunks(clean)),
                  ("C turbo, cleaned sound", lambda: rows(listen(clean, TURBO)))):
    print("Pass", name, flush=True); t0 = time.time()
    passes.append((name, job())); print(f"  done in {time.time() - t0:.0f}s", flush=True)
    with open(out, "w", encoding="utf-8") as f:
        for n, r in passes:
            f.write(f"=== {n}\n" + "".join(f"{a:7.1f}-{b:7.1f} | {lp:.2f} {ns:.2f} | {t}\n" for a, b, t, lp, ns in r) + "\n")
print("Saved:", out)
