"""Final clean-up of the Chinese line: consistent names, no notes from Gemma, tidy row breaks."""
import os, re
from common import norm

HERE = os.path.dirname(os.path.abspath(__file__))
WIDTH = 14
NAMES = []
try:
    with open(os.path.join(HERE, "names.txt"), encoding="utf-8-sig") as f:
        for l in f:
            p = [x.strip() for x in l.strip().split("|")]
            if len(p) < 2 or l.startswith("#"): continue
            keys = [norm(k) for k in p[0].lstrip("~").split("/") if k.strip()]
            wrong = sorted((w.strip() for w in (p[2] if len(p) > 2 else "").split("/") if w.strip()), key=len, reverse=True)
            NAMES.append((keys, p[1], wrong, p[0].startswith("~")))
except FileNotFoundError: pass
# in these cases it is a country, a university or a royal family, not the person
COUNTRY = {"Saud": r"السعودي|سعودي|الملك سعود|ال سعود|جامعه|[اتينب]دخل سعود", "Turki": r"تركيا|التركي", "Sultan": r"السودان|سوداني"}
REAL = {"Turki": r"土耳其人?(?=[，。？！,?!\s]|$)"}       # "Turkish coffee" stays Turkish

def named(ar):
    t = f" {norm(ar)} "
    return [n for n in NAMES if not (n[1] in COUNTRY and re.search(COUNTRY[n[1]], t)) and any(f" {p}{k} " in t for k in n[0] for p in ("", "و", "ف", "ب", "ل", "يا"))]

def names_hint(ar):
    got = [f"{n[0][0]}={n[1]}" for n in named(ar) if not n[3]]
    return "\n本段人名，必须照这个写法: " + "; ".join(got) if got else ""

SWEARS = []
try:
    with open(os.path.join(HERE, "swears.txt"), encoding="utf-8-sig") as f:
        for l in f:
            if l.startswith("#") or l.count("|") < 2: continue
            p = [x.strip() for x in l.strip().split("|")]
            soft = [tuple(x.strip() for x in (w.split(">") + [p[1]])[:2]) for w in (p[3] if len(p) > 3 else "").split("/") if w.strip()]
            SWEARS.append(([norm(k) for k in p[0].lstrip("!").split("/")], p[1], [x.strip() for x in p[2].split("/") if x.strip()],
                           sorted(soft, key=lambda w: -len(w[0])), p[0].startswith("!")))
except FileNotFoundError: pass
UNCENSOR = [(r"(?:傻|煞|沙)\s?(?:[XxBb×✕*＊]+(?![A-Za-z])|叉|笔|比(?![较如]))", "傻逼"), (r"(?<![A-Za-z])[Ss][Bb](?![A-Za-z])", "傻逼"),
            (r"([牛装])\s?[XxBb×✕*＊](?![A-Za-z])", r"\1逼"), (r"(?:操|草|艹|肏)[你尼](?:[XxMm×*＊]+|[妈马玛]|吗(?!\s*[？?])|[·. ]*妈)|草泥马|(?<![A-Za-z])[Cc][Nn][Mm](?![A-Za-z])", "操你妈"),
            (r"(?<![A-Za-z])[Tt][Mm][Dd](?![A-Za-z])|他[XxMm×*＊]+的|(?<!模)特么的?", "他妈的"), (r"卧槽|我[艹草]|窝草", "我操"), (r"尼玛", "你妈的"),
            (r"狗娘的", "狗娘养的"), (r"狗[Xx×*＊]+(?![A-Za-z])", "狗逼"), (r"鸡[XxBb×*＊]+(?![A-Za-z])", "鸡巴"), (r"婊[Xx×*＊]+", "婊子")]

def swearing(ar):
    t = f" {norm(ar)} "
    got = [w for w in SWEARS if any(f" {p}{k} " in t for k in w[0] for p in ("", "و", "ف", "ب"))]
    return got[:1] + [w for w in got[1:] if not ("كلب" in got[0][0][0] and "كلب" in w[0][0])] if got else got

def softened(ar, zh):
    """The Arabic swears but the Chinese doesn't."""
    zh = uncensor(zh)
    return [w for w in swearing(ar) if not any(k in zh for k in w[2])]

def uncensor(zh):
    for a, b in UNCENSOR: zh = re.sub(a, b, zh)
    return zh

def swear_fix(ar, zh):
    for w in softened(ar, zh):
        for soft, hard in w[3]:
            if soft in zh: zh = zh.replace(soft, hard, 1); break
        else:
            if w[4]: zh = w[1] if zh == "（听不清）" else re.sub(r"[。！!，,？?\s]*$", "", zh) + "，" + w[1]
    return zh

def clean(ar, zh):
    """Drop every bracketed note except （？） and （听不清）; then fix names."""
    def keep(m):
        s = m.group(1).strip()
        if s in ("？", "?"): return "（？）"
        if s == "听不清": return "（听不清）"
        return "（？）" if s[:1] in "？?" else ""
    out = re.sub(r"[（(]([^（）()]*)(?:[）)]|$)", keep, zh)
    out = re.sub(r"(（？）){2,}", "（？）", out)
    for _, good, wrong, _ in named(ar):
        if good in REAL: out = re.sub(REAL[good], good, out); wrong = [w for w in wrong if not w.startswith("土耳其")]
        for w in wrong:
            tail = "(?!阿拉伯)" if w == "沙特" else ""
            out = re.sub(rf"阿布·{re.escape(w)}(?!·)", f"Abu {good}", out)
            out = re.sub(rf"(?<!·){re.escape(w)}(?!·){tail}", good, out)       # full names with dots stay as they are
    if "الملك سعود" in norm(ar): out = re.sub(r"国王(?:沙特|萨乌德|Saud)大学", "沙特国王大学", out)
    out = re.sub(r"（？?$", "（？）" if out.endswith("（？") else "", out)
    out = swear_fix(ar, uncensor(re.sub(r"\s+", " ", out).strip()))
    return out if re.search(r"[\w？]", out) else "（听不清）"

def wrap(t, width=WIDTH):
    rows = []
    t = t.replace("（听不清）", "\ue000\ue001\ue001\ue001\ue001")   # never break the row inside this mark
    while len(t) > width:
        goal = -(-len(t) // -(-len(t) // width))
        spots = [j for j in range(4, width + 1) if t[j] not in "，。！？、）”…" and t[j - 1] not in "（“"
                 and not (t[j - 1].isascii() and t[j].isascii() and t[j - 1] != " " != t[j])]
        spots = [j for j in spots if t[j] != "\ue001"]
        cut = min(spots or [width], key=lambda j: abs(j - goal) - (5 if t[j - 1] in "，。？！ " else 0))
        rows.append(t[:cut].strip()); t = t[cut:].strip()
    return [r.replace("\ue000\ue001\ue001\ue001\ue001", "（听不清）") for r in (rows + [t] if t else rows)]

def flat(t):
    """Undo old row breaks: no space between Chinese characters, keep it between Latin words."""
    return re.sub(r"(?<![A-Za-z0-9]) | (?![A-Za-z0-9])", "", " ".join(t.split()))

def pace(items, zh_rows=2, pron_max=66, short=2.0, longest=6.0):
    """items: [start, end, zh, pron]. Join neighbours that flash by, so both rows can be read."""
    out = []
    for i, (a, e, zh, pr) in enumerate(items):
        nxt = items[i + 1][0] if i + 1 < len(items) else e + 9
        e = min(max(e, a + 1.5), nxt) if nxt > a else e
        if out:
            p = out[-1]
            if a - p[1] < .4 and (p[1] - p[0] < short or e - a < short) and e - p[0] <= longest:
                rows = list(p[2])
                if zh == rows[-1]: pass
                elif len(rows) >= zh_rows and len(rows[-1]) + len(zh) + 1 <= WIDTH: rows[-1] += " " + zh
                else: rows += wrap(zh)                     # separate remarks get their own row
                pron = p[3] if pr and pr == p[3] else "  ·  ".join(x for x in (p[3], pr) if x)
                if len(rows) <= zh_rows and len(pron) <= pron_max:
                    out[-1] = [p[0], e, rows, pron]; continue
        out.append([a, e, wrap(zh), pr])
    return out
