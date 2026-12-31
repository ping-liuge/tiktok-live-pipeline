#!/usr/bin/env python3
"""segment.py raw.srt words.json|- out.srt -- put half-sentences back together, then cut at natural places."""
import json, os, re, sys
sys.dont_write_bytecode = True
from common import FAKE, FILLER, norm, read_srt, write_srt
import llm, polish

END = re.compile(r"[.?!؟…]$")
JOIN = {"بس", "لان", "لانه", "لاني", "لانك", "عشان", "يعني", "اذا", "لكن", "بعدين", "الين", "لين", "ولا", "علشان", "لو", "يوم"}
MAXW, MAXS = 13, 7.0

def words_of(a, e, text):
    """No real word times: spread them by length."""
    ws = text.split(); total = sum(len(w) + 1 for w in ws) or 1; t = a; out = []
    for w in ws:
        d = (e - a) * (len(w) + 1) / total; out.append((w, t, t + d)); t += d
    return out

def load(raw, wj):
    if wj != "-" and os.path.exists(wj):
        segs = [[(w["word"].strip(), w["start"], w["end"]) for w in s if w["word"].strip()] for s in json.load(open(wj, encoding="utf-8"))]
    else:
        segs = [words_of(a, e, t) for a, e, t in read_srt(raw)]
    return [s for s in segs if s and not FAKE.search(" ".join(w[0] for w in s))]

def text(ws): return " ".join(w[0] for w in ws)

def runs(segs):
    """Join a cue to the next one only where Whisper cut a sentence in the middle."""
    cur = []
    for s in segs:
        if cur:
            prev = cur_last
            inner = bool(re.search(r"[.?!؟]\s", text(prev) + " |")) or bool(re.search(r"[.?!؟](\s|$)", text(s)))
            if s[0][1] - cur[-1][2] < .15 and not END.search(cur[-1][0]) and len(prev) > 4 and inner:
                cur += s; cur_last = s; continue
            yield cur
        cur, cur_last = list(s), s
    if cur: yield cur

def halve(ws):
    if len(ws) <= MAXW and (ws[-1][2] - ws[0][1] <= MAXS or len(ws) < 8): return [ws]
    mid, best = len(ws) / 2, None
    for i in range(4, len(ws) - 3):
        pause = ws[i][1] - ws[i - 1][2]; w = norm(ws[i][0])
        score = abs(i - mid) - min(pause, 1) * 8 - (3 if w in JOIN else 1.5 if w.startswith("و") and len(w) > 3 else 0) - (3 if ws[i - 1][0][-1] in "،," else 0)
        if best is None or score < best[0]: best = (score, i)
    if not best: return [ws]
    return halve(ws[:best[1]]) + halve(ws[best[1]:])

def split(run):
    parts, cur = [], []
    for i, w in enumerate(run):
        if cur and w[1] - cur[-1][2] > .9: parts.append(cur); cur = []
        cur.append(w)
        if END.search(w[0]): parts.append(cur); cur = []
    if cur: parts.append(cur)
    out = []
    for p in parts:                                    # one- or two-word scraps ride along with a neighbour
        if out and (len(p) <= 2 or len(out[-1]) <= 2 or p[-1][2] - p[0][1] < 1.1) and len(p) + len(out[-1]) <= 9 and p[0][1] - out[-1][-1][2] < .4 and p[-1][2] - out[-1][0][1] < 5:
            out[-1] = out[-1] + p
        else: out.append(p)
    return [h for p in out for h in halve(p)]

def build(segs):
    rows = []
    for run in runs(segs):
        for p in split(run):
            t = llm.tidy(text(p)); ks = norm(t).split()
            if not ks or all(FILLER.match(k) for k in ks): continue
            if len(ks) > 8 and len(set(ks)) <= 2: continue
            a, e = p[0][1], p[-1][2]
            e = min(max(e, a + .6), a + max(3, len(ks) * 1.1))
            if rows and norm(rows[-1][2]) == norm(t) and a - rows[-1][1] < 3 \
                    and not (polish.swearing(t) and [norm(x[2]) for x in rows[-3:]].count(norm(t)) < 3):       # same line again and again (a repeated insult is real)
                rows[-1] = (rows[-1][0], min(e, rows[-1][0] + 4), rows[-1][2]); continue
            rows.append((a, e, t))
    out = []
    for i, (a, e, t) in enumerate(rows):                          # keep short lines up long enough to read
        e = max(e, a + max(1.4, len(t.split()) * .38))
        out.append((a, min(e, rows[i + 1][0]) if i + 1 < len(rows) else e, t))
    return out

if __name__ == "__main__":
    raw, wj, dst = sys.argv[1:4]
    segs = load(raw, wj); rows = build(segs); write_srt(dst, rows)
    print(f"整理断句: {len(segs)} 段 -> {len(rows)} 句")
