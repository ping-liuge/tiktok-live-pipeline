"""Shared: talk to Ollama without ever hanging, and tidy runaway repeats."""
import json, re, sys, urllib.error, urllib.request

URL = "http://localhost:11434/api/chat"
WAIT, STRIKES = 240, 3          # seconds per request; consecutive timeouts before giving up
_misses = 0

def tidy(t):
    """اووووو... -> اوو ; the same 1-4 words repeated 4+ times -> twice"""
    t = re.sub(r"(\D)\1{3,}", r"\1\1", t)
    for n in (1, 2, 3, 4):
        t = re.sub(r"(?<!\S)((?:\S+\s+){%d})\1{3,}" % n, r"\1\1", t + " ").strip()
    return t

def chat(model, system, user, temperature, limit=1200):
    """Returns '' on a timeout, so the caller can retry smaller or skip."""
    global _misses
    body = {"model": model, "stream": False, "think": False,
            "options": {"temperature": temperature, "num_ctx": 4096, "num_predict": limit},
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]}
    req = urllib.request.Request(URL, json.dumps(body).encode(), {"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=WAIT) as r:
            text = json.load(r)["message"]["content"]
        _misses = 0
        return re.sub(r"<think>.*?</think>", "", text, flags=re.S).strip()
    except urllib.error.HTTPError as e:
        if e.code == 404: sys.exit(f"Model not found. Run: ollama pull {model}")
        sys.exit(f"Ollama error {e.code}: {e.read()[:200].decode(errors='ignore')}")
    except (TimeoutError, urllib.error.URLError, ConnectionError) as e:
        if not isinstance(e, TimeoutError) and not isinstance(getattr(e, "reason", None), TimeoutError):
            sys.exit(f"Lost contact with Ollama ({e}). Reopen Ollama, then drag the video in again.")
        _misses += 1
        print(f"  Gemma took over {WAIT}s on one batch, moving on ({_misses}/{STRIKES})", flush=True)
        if _misses >= STRIKES:
            sys.exit("Gemma timed out 3 times in a row, probably short of memory. "
                     "Close virtual machines or restart the Mac, then drag the video in again.")
        return ""

def unload(model):
    """Free ~8 GB before the next video's listening step."""
    try:
        body = json.dumps({"model": model, "keep_alive": 0}).encode()
        urllib.request.urlopen(urllib.request.Request(URL.replace("/chat", "/generate"), body,
                               {"Content-Type": "application/json"}), timeout=20).read()
    except Exception: pass
