#!/usr/bin/env python3
"""romanise.py 阿语.srt 注音.srt 模型名 —— 给每一句阿语写出完整的拉丁字母注音"""
import os, re, sys
sys.dont_write_bytecode = True
import llm

SRC, DST, MODEL = sys.argv[1:4]
HERE = os.path.dirname(os.path.abspath(__file__))
BATCH = 12
FAKE = ("اشتركوا في القناة", "ترجمة نانسي قنقر")
FIX = re.compile(r"\bما خذ(ين|ينا|نا|ه|ها)?\b")
SYSTEM = ("你给海湾阿拉伯语口语写拉丁字母注音，给不认识阿语字母的人看。"
          "按沙特、阿联酋人的实际读音写，要补全短元音。只用英文字母和撇号'，全部小写。"
          "逐词写，不要翻译，不要漏词，不要解释。每行格式: 编号|注音\n"
          "例: 1|ليه ما تبي تجي الحين -> 1|leh ma tabi taji al-hin\n"
          "例: 2|والله ما ادري وش اسمه -> 2|wallah ma adri wesh ismah")

def norm(t):
    t = re.sub(r"[\u064b-\u0652\u0640]", "", t).translate(str.maketrans("أإآىة", "ااايه"))
    return " " + " ".join(re.sub(r"[^\w\s]", " ", t).split()) + " "

book = []
with open(os.path.join(HERE, "phrases.txt"), encoding="utf-8-sig") as f:
    for l in f:
        p = [x.strip() for x in re.split(r"[|｜]", l)]
        if len(p) == 3 and not l.startswith("#"): book.append((norm(p[0]), p[0], p[1]))
book.sort(key=lambda p: -len(p[0]))

def chat(system, user):
    return llm.chat(MODEL, system, user, 0.1)

def good(ar, rom):
    """拒绝夹带阿语/中文的、明显漏词或多写的"""
    a, r = len(norm(ar).split()), len(rom.split())
    return bool(re.search("[a-z0-9]", rom)) and not re.search(r"[\u0600-\u06ff\u4e00-\u9fff]", rom) and a * .5 <= r <= a * 1.7 + 1

def ask(items):
    joined = "".join(norm(t) for _, _, t in items)
    known = [f"{ar}={rom}" for key, ar, rom in book if key in joined][:25]
    system = SYSTEM + ("\n这些词固定这样写: " + ", ".join(known) if known else "")
    out, src = {}, {i: t for i, _, t in items}
    for a, b in re.findall(r"^\s*(\d+)\s*[|｜]\s*(.+)$", chat(system, "\n".join(f"{i}|{t}" for i, _, t in items)), re.M):
        i, b = int(a), " ".join(b.split("->")[-1].split("|")[-1].replace("’", "'").replace("ʿ", "'").lower().split())
        if i in src and good(src[i], b): out[i] = b
    return out

LET = dict(zip("ابتثجحخدذرزسشصضطظعغفقكلمنهويءئؤ", "a b t th j h kh d dh r z s sh s d t z ' gh f g k l m n h w y ' ' '".split()))
def rough(t):
    """模型写不出来时的保底: 查词表 + 逐字母拼，只是近似"""
    t = norm(t)
    for key, _, rom in book: t = t.replace(key, " " + rom.replace(" ", "_") + " ")
    words = []
    for w in t.split():
        if re.search("[a-z0-9]", w): words.append(w.replace("_", " ")); continue
        s = ""
        for n, c in enumerate(w):
            x = LET.get(c, "")
            if c == "و" and n: x = "u"
            if c == "ي" and n: x = "i"
            if s and x and s[-1] not in "aiu" and x[0] not in "aiu": s += "a"
            s += x
        words.append(s)
    return " ".join(words)

cues = []
for block in re.split(r"\n\s*\n", open(SRC, encoding="utf-8-sig").read().strip()):
    l = block.splitlines()
    if len(l) < 3: continue
    text = FIX.sub(lambda m: "ماخذ" + (m.group(1) or ""), " ".join(l[2:]).strip())
    words = text.split()
    if text not in FAKE:
        cues.append((int(l[0]), l[1], llm.tidy(text)))

done, weak = {}, 0
for k in range(0, len(cues), BATCH):
    part = cues[k:k + BATCH]
    done.update(ask(part))
    for c in part:
        if c[0] not in done: done.update(ask([c]))
        if c[0] not in done: done[c[0]] = rough(c[2]); weak += 1
    print(f"注音 {min(k + BATCH, len(cues))}/{len(cues)}", flush=True)
with open(DST, "w", encoding="utf-8") as f:
    f.writelines(f"{n}\n{when}\n{done[i]}\n\n" for n, (i, when, _) in enumerate(cues, 1))
print(f"注音完成，其中 {weak} 句是粗略拼写")
llm.unload(MODEL)
