"""Shared helpers: reading/writing SRT, normalising Arabic, spotting Whisper's made-up lines."""
import re
FAKE = re.compile(r"اشتركوا في القناة|نانسي قنقر|شكرا على المشاهدة|لا تنسوا الاشتراك|ترجمة وتدقيق|^\W*موسيقى\W*$")
FILLER = re.compile(r"^(?:[اآأ]+ه+|ه+م*|م{2,}|ا+و+ه*)$")

def norm(t):
    t = re.sub(r"[\u064b-\u0652\u0640]", "", t).translate(str.maketrans("أإآىة", "ااايه"))
    return " ".join(re.sub(r"[^\w\s]", " ", t).split())

def sec(t):
    h, m, s = t.replace(",", ".").split(":")
    return int(h) * 3600 + int(m) * 60 + float(s)

def stamp(x):
    ms = max(0, round(x * 1000))
    return f"{ms // 3600000:02}:{ms // 60000 % 60:02}:{ms // 1000 % 60:02},{ms % 1000:03}"

def read_srt(path):
    res = []
    for b in re.split(r"\n\s*\n", open(path, encoding="utf-8-sig").read().strip()):
        l = b.splitlines()
        if len(l) > 2 and " --> " in l[1]:
            a, e = l[1].split(" --> ")
            res.append((sec(a), sec(e), " ".join(l[2:]).strip()))
    return res

def write_srt(path, rows):
    with open(path, "w", encoding="utf-8") as f:
        for n, (a, e, t) in enumerate(rows, 1):
            f.write(f"{n}\n{stamp(a)} --> {stamp(e)}\n{t}\n\n")
