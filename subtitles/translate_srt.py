#!/usr/bin/env python3
"""translate_srt.py 阿语.srt 中文.srt 模型名 [视频在讲什么]
1) 每一段先弄清在聊什么  2) 带前后文翻译  3) 核对每句有没有串行，串了就单独重翻"""
import difflib, os, re, sys
sys.dont_write_bytecode = True
import llm
import polish
from common import FAKE, norm, read_srt, write_srt

SRC, DST, MODEL = sys.argv[1:4]
HINT = " ".join(sys.argv[4:]).strip()
HERE = os.path.dirname(os.path.abspath(__file__))
BATCH, BEFORE, AFTER, SCENE = 10, 6, 3, 90
RULES = """你是专业字幕翻译，把沙特、阿联酋年轻人的直播口语翻成中文。
1. 先看懂整段在说什么，再翻。译文要像中国人平时聊天，单独看一句也能懂，不要逐词硬译。
2. 原文是机器听写的，有错字。可以按读音和上下文推测；有点把握但不确定，就在句尾加（？）；完全不通，只写（听不清）。不要编造。
   除了（？）和（听不清），不许写任何括号、注释、解释或备选译法。
3. 严格一行对一行，不合并、不挪到别的行。短句就短译。
4. 注意谁对谁做，不要把肯定和否定翻反。人名不要当成普通词或国名；给了固定写法就照写，没给就音译。
5. 脏话、粗话原样翻：原文多脏、多冲，中文就多脏、多冲，用中国人真会骂的话。不美化、不换成礼貌说法、不说教。
   脏话必须写全字：写“傻逼”不写“傻X”，写“他妈的”不写“TMD”，写“操你妈”不写“操你*”，也不用省略号代替。
   反过来，原文没骂人，也不要自己加脏话。朋友之间开玩笑的骂，照样翻成脏话。
6. 不要用“搞”“弄”“整”这类意思含糊的动词，中文里容易被读成性暗示。原文是什么具体动作就写什么（做、学、找、拿、买、要、讨钱）。
   原文没有性的意思，译文就不能有性暗示；只有原文真有 نيك、زب 这类词，才按第5条翻。
   原文没提到的地点、人物、动作一律不加，比如原文没说“在家里”，就不能写“在家里”。
每行输出三项: 编号|这一行原文的第一个词|中文
例: 7|باتشر|明天我去找你"""

# 译文用了含糊的“搞”、原文却没有性的意思 -> 再单独翻一次
VAGUE = re.compile(r"搞(?!笑|定|错|清|懂|不懂|不清|明白|不明白|砸|乱|坏|鬼|什么|啥|得|不好|半天)")
SEX_EXACT = {"كس", "كسم", "كسمك", "زب", "زبي", "زبك", "زبه", "عير", "عيري", "عيرك"}   # short words: whole word only (باكستان has كس inside)
SEX_START = ("نيك", "انيك", "ينيك", "بنيك", "تنيك", "ناكك", "ناكه", "منيوك", "منايك", "منيك", "طيز", "مكوت", "مكوه",
             "قحب", "شرموط", "خنيث", "مخنث", "لوطي", "ديوث")
def sexual(ar):
    for w in norm(ar).split():
        for p in ("", "و", "ف", "ب", "ل", "ال", "يا", "وال"):
            if w.startswith(p) and (w[len(p):] in SEX_EXACT or w[len(p):].startswith(SEX_START)): return True
    return False
def vague(ar, zh): return bool(VAGUE.search(zh)) and not sexual(ar)

table = []
with open(os.path.join(HERE, "dialect.txt"), encoding="utf-8-sig") as f:
    for l in f:
        if "|" in l and not l.startswith("#"):
            a, z = l.split("|", 1)
            table += [(norm(x), z.strip()) for x in a.split("/") if x.strip()]

def glossary(text):
    t, got = " " + norm(text) + " ", {}
    for a, z in table:
        if any(f" {p}{a} " in t for p in ("", "و", "ف", "ب", "ال")): got.setdefault(z, a)
    return "\n本段方言词: " + "; ".join(f"{a}={z}" for z, a in list(got.items())[:30]) if got else ""

def scene(part):
    text = "\n".join(t for _, _, t in part)[:3500]
    out = llm.chat(MODEL, "下面是海湾阿拉伯语直播的机器听写稿，有错字。用一句不超过50字的中文说明这一段是什么场景、在聊什么、关键的东西是什么。"
                   "看不出来就只写“闲聊”。只输出这一句。" + (f"\n已知整个视频的背景: {HINT}" if HINT else ""), text, 0.2, 150)
    return " ".join(out.split())[:90] or "闲聊"

def ask(ids, about, strict=False):
    lo, hi = ids[0], ids[-1]
    lines = [cues[i][2] for i in ids]
    system = RULES + (f"\n整个视频: {HINT}" if HINT else "") + f"\n这一段大概在聊: {about}（仅供参考，以原文为准）" + (("\n这句里有脏话，必须原样翻出来: " + "; ".join(f"{w[0][0]}={w[1]}" for w in polish.swearing(cues[lo][2]))) if strict and polish.swearing(cues[lo][2]) else "") + ("\n这句不要用“搞”字，原文是什么动作就写什么，不要有性暗示。" if strict and not sexual(cues[lo][2]) else "") + polish.names_hint("\n".join(lines)) + glossary("\n".join(lines))
    user = ""
    prev = [i for i in range(max(0, lo - BEFORE), lo) if i in done]
    if prev: user += "【前文，不要输出】\n" + "\n".join(f"{cues[i][2]} => {done[i]}" for i in prev) + "\n"
    nxt = range(hi + 1, min(len(cues), hi + 1 + AFTER))
    if nxt: user += "【后文，不要输出】\n" + "\n".join(cues[i][2] for i in nxt) + "\n"
    user += "【翻译下面这些】\n" + "\n".join(f"{i + 1}|{cues[i][2]}" for i in ids)
    good = {}
    for l in llm.chat(MODEL, system, user, 0.2).splitlines():
        p = [x.strip() for x in re.split(r"[|｜]", l)]
        if len(p) < 2 or not p[0].isdigit() or int(p[0]) - 1 not in ids: continue
        i, zh = int(p[0]) - 1, p[-1]
        if not zh or re.search(r"[\u0600-\u06ff]", zh): continue
        if len(p) >= 3:                                  # 抄回来的第一个词对不上 = 串行了
            a, b = norm(p[1]).split()[:1], norm(cues[i][2]).split()[:1]
            if a and b and difflib.SequenceMatcher(None, a[0], b[0]).ratio() < .5: continue
        if not strict and polish.softened(cues[i][2], zh): continue      # swearing was toned down: ask again, firmly
        if not strict and vague(cues[i][2], zh): continue                  # vague 搞: ask again, plainly
        good[i] = polish.clean(cues[i][2], zh)
    return good

cues = [(a, e, llm.tidy(t)) for a, e, t in read_srt(SRC) if not FAKE.search(t)]
if not cues: sys.exit("听写稿里没有能翻译的内容")
if HINT: print("视频背景（你填的）:", HINT, flush=True)
done, redo = {}, 0
for s in range(0, len(cues), SCENE):
    about = scene(cues[s:s + SCENE])
    print(f"[{int(cues[s][0]) // 60}分起] {about}", flush=True)
    for k in range(s, min(s + SCENE, len(cues)), BATCH):
        ids = list(range(k, min(k + BATCH, s + SCENE, len(cues))))
        got = ask(ids, about)
        for i in ids:                                    # 相邻两句原文不同、译文却一样，也算串行
            if i in got and got.get(i - 1, done.get(i - 1)) == got[i] and len(got[i]) > 2 and "听不清" not in got[i] \
                    and difflib.SequenceMatcher(None, norm(cues[i][2]), norm(cues[i - 1][2])).ratio() < .7:
                del got[i]
        done.update(got)
        for i in ids:
            if i not in done:
                redo += 1; done.update(ask([i], about, True))
        print(f"{ids[-1] + 1}/{len(cues)}", flush=True)
write_srt(DST, [(a, e, "\n".join(polish.wrap(done.get(i, "（听不清）")))) for i, (a, e, _) in enumerate(cues)])
print(f"完成: {len(cues)} 句，单独重翻 {redo} 句，没翻出来 {sum(i not in done for i in range(len(cues)))} 句")
