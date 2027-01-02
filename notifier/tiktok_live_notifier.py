"""
TikTok Live Notifier + Telegram 名单管理 + 自动录制
- 每 60 秒检查 targets.json 里的主播, 开播时推送到 Telegram
- 在 Telegram 里给 bot 发指令即可增删主播, 不用改代码, 不用重启:
    /add 用户名    /del 用户名    /list
- 对开启了录制的主播, 开播时自动录制到 recordings 文件夹 (断流自动续录, 结束后合并成一个 mp4):
    /rec 用户名    /norec 用户名
- 录完自动交给「阿语字幕」生成中文字幕版 (*_注音.mp4), 一次处理一个:
    /sub 查看字幕进度   /nosub 用户名 不加字幕   /sub 用户名 恢复
- 做好的视频由 bot 自动传到你群里的某个话题 (把 bot 拉进群, 在那个话题里发 /uploadhere@bot名),
  传完删除电脑上的视频 (想留着某个主播的: /keep 用户名)
- 录制时盯着「有没有新画面」, 一分钟没有就重连并换一条线路 (原画 FLV / 其他画质 FLV / HLS)
- 录好的原始文件先用 flv_stitcher (来自 Michele0303/tiktok-live-recorder, MIT) 理顺再转换;
  转出来比实际录到的画面短, 就保留原始文件并提醒你
"""
from __future__ import annotations

import asyncio
import collections
import contextlib
import json
import logging
import os
import re
import shutil
import signal
import sys
import time
from datetime import datetime
from pathlib import Path

import httpx
from TikTokLive import TikTokLiveClient
from TikTokLive.client.web.routes.fetch_room_id_api import FetchRoomIdAPIRoute

try:                                             # 同文件夹里的 flv_stitcher.py (MIT, 见文件开头)
    from flv_stitcher import _is_media, plan_flv_stitch, write_flv_stitch
except ImportError:                              # 缺了它也能录, 只是不做拼接
    plan_flv_stitch = write_flv_stitch = None

    def _is_media(tag_type, body):
        return tag_type in (8, 9) and len(body) > 2

try:
    from flv_timeline import retime
except ImportError:
    retime = None

POLL_INTERVAL = int(os.getenv("TT_POLL_INTERVAL", "60"))     # 每轮间隔(秒)
OFFLINE_CONFIRM = int(os.getenv("TT_OFFLINE_CONFIRM", "3"))  # 连续几次未开播才算下播
TG_BOT_TOKEN = os.getenv("TG_BOT_TOKEN", "")
TG_CHAT_ID = os.getenv("TG_CHAT_ID", "")
TG_API = f"https://api.telegram.org/bot{TG_BOT_TOKEN}"
HERE = Path(__file__).resolve().parent
TARGETS_FILE = HERE / "targets.json"
RECORD_FILE = HERE / "record.json"
REC_DIR = HERE / "recordings"
MIN_FREE_GB = 5                    # 硬盘剩余少于这个数就不录
REC_RETRY_AFTER = 600              # 录制启动失败后, 隔多久再试(秒)
ROOM_FRESH = 30                    # 查开播的回答里带的直播流地址, 这么多秒内直接用
REC_RETRY_SOON = 60                # TikTok 没回答 (临时拒绝) 而主播还在播: 隔这么久就再试
NIGHT_FILE = HERE / "night.json"   # 夜里几点到几点做重活, 用 /night 设置
NOSUB_FILE = HERE / "nosub.json"
SUB_QUEUE_FILE = HERE / "subtitle_queue.json"
SUB_HINT = os.getenv("SUBTITLE_HINT", "TikTok 直播, 主播在和观众聊天")
SUB_RUN = next((p for p in (os.getenv("SUBTITLE_RUN", ""),
                            str(Path.home() / "Library/Application Support/SubtitleTool/run.sh"),
                            str(HERE.parent / "阿语字幕程序" / "run.sh"),
                            str(HERE.parent / "subtitles" / "run.sh"))
                if p and Path(p).is_file()), None)
UPLOADER = HERE / "tg_upload.py"
UP_QUEUE_FILE = HERE / "upload_queue.json"
UP_SINCE_FILE = HERE / "upload_since.txt"     # 这个时间之后做好的字幕版视频, 启动时补传
UP_TARGET_FILE = HERE / "upload_target.json"  # 传到哪个群的哪个话题: 在那里发 /uploadhere@bot名 设置
SOURCES_FILE = HERE / "sources.json"          # 每段录像录的是哪种画质 (origin = TikTok 的原画), 上传说明里要写
KEEP_FILE = HERE / "keep.json"                # 这些主播的视频传完不删, 用 /keep 用户名 设置
KEEP_WARN_GB = 20                             # 留着视频时, 硬盘剩余少于这个数就提醒
TAG_FILE = HERE / "upload_tags.json"          # 上传时给某个主播打的标签, 用 /tag 用户名 标签 设置


def load_tags() -> dict[str, str]:
    try:
        d = json.loads(TAG_FILE.read_text("utf-8"))
        return {str(k).lower(): str(v) for k, v in d.items()} if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def save_tags(tags: dict[str, str]) -> None:
    tmp = TAG_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(tags, ensure_ascii=False, indent=2), "utf-8")
    os.replace(tmp, TAG_FILE)


def upload_ready() -> bool:
    return (UPLOADER.is_file() and UP_TARGET_FILE.is_file() and bool(TG_BOT_TOKEN)
            and bool(os.getenv("TG_API_ID")) and bool(os.getenv("TG_API_HASH")))

logging.basicConfig(level=logging.INFO, format="%(asctime)s  %(levelname)-7s  %(message)s",
                    datefmt="%Y-%m-%d %H:%M:%S")
log = logging.getLogger("tt-notifier")
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("TikTokLive").setLevel(logging.WARNING)
try:                                             # 同时写进 notifier.log (最多 3 个 x 5 MB), 出问题时能回头查
    import logging.handlers
    _fh = logging.handlers.RotatingFileHandler(HERE / "notifier.log", maxBytes=5_000_000,
                                               backupCount=2, encoding="utf-8")
    _fh.setFormatter(logging.Formatter("%(asctime)s  %(levelname)-7s  %(message)s", "%Y-%m-%d %H:%M:%S"))
    logging.getLogger().addHandler(_fh)
except OSError:
    pass

HELP = ("管理主播的指令:\n"
        "添加:  /add 用户名\n"
        "删除:  /del 用户名\n"
        "名单:  /list\n"
        "开启自动录制:  /rec 用户名\n"
        "关闭自动录制:  /norec 用户名\n"
        "字幕进度:  /sub\n"
        "某人录完不加字幕:  /nosub 用户名  (恢复: /sub 用户名)\n"
        "自动上传到群里的话题: 在那个话题里发 /uploadhere@bot用户名  (关闭: /noupload)\n"
        "上传时打的标签:  /tag 用户名 标签  (例如 /tag tom 汤姆; 只发 /tag 看全部)\n"
        "某人的视频传完不删, 留在电脑上:  /keep 用户名  (恢复删除: /nokeep 用户名)\n"
        "夜里再转换和加字幕:  /night 02:00 09:00  (马上做: /night now; 不分时间: /night off)\n"
        "也可以直接发 +用户名 或 -用户名; 一次可写多个, 用空格隔开; "
        "发 tiktok.com/@用户名 的主页链接也行.")

CMDS = [
    ("night", ["/night", "夜里"]),
    ("noupload", ["/noupload", "关闭上传", "不上传"]),
    ("uploadhere", ["/uploadhere"]),
    ("tag", ["/tag", "标签"]),
    ("nokeep", ["/nokeep", "不保留"]),
    ("keep", ["/keep", "保留"]),
    ("nosub", ["/nosub", "nosub", "不加字幕", "关闭字幕"]),
    ("sub", ["/sub", "sub", "字幕"]),
    ("norec", ["/norec", "/unrec", "norec", "停止录制", "取消录制", "关闭录制", "不录"]),
    ("rec", ["/rec", "rec", "开启录制", "录制", "录"]),
    ("add", ["/add", "add", "添加", "新增", "加"]),
    ("del", ["/delete", "/remove", "/del", "del", "删除", "移除", "删"]),
    ("list", ["/list", "/status", "list", "列表", "名单"]),
    ("help", ["/start", "/help", "help", "帮助"]),
]
VALID_NAME = re.compile(r"[a-z0-9._]{1,30}")


def find_ffmpeg() -> str | None:
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return shutil.which("ffmpeg")


FFMPEG = find_ffmpeg()


# ----------------------------------------------------------------------------
# 主播与名单
# ----------------------------------------------------------------------------
class Monitor:
    def __init__(self, username: str) -> None:
        self.username = username
        self.client = TikTokLiveClient(unique_id=f"@{username}")
        self.was_live = False          # 本次运行里是否已推送过这场直播
        self.offline_streak = 0
        self.status = "未查询"
        self.lock = asyncio.Lock()
        self.room: tuple[float, dict] = (0.0, {})      # 最近一次 TikTok 的回答: (时间, data)

    async def ask(self) -> dict:
        """问一次 TikTok. 同一个回答里既有「在不在播」, 也有直播流地址."""
        d = (await FetchRoomIdAPIRoute.fetch_user_room_data(self.client.web, self.username))["data"]
        self.room = (time.time(), d)
        return d


class Recording:
    def __init__(self, username: str, proc, base: Path, fmt: int = 0) -> None:
        self.username = username
        self.proc = proc
        self.base = base
        self.fmt = fmt                          # 用的是 FORMATS 里的第几种线路
        self.scan = FlvScan()
        self.stall_note = ""
        self.started = time.time()
        self.tail: collections.deque[str] = collections.deque(maxlen=8)
        self.stopped_by_user = False
        self.stalled = False
        self.upgrade = False                    # 为了换回直连的高画质而断开


monitors: dict[str, Monitor] = {}
record_set: set[str] = set()
recorders: dict[str, Recording] = {}
rec_retry_at: dict[str, float] = {}     # 启动失败后的冷却时间
rec_warned: set[str] = set()            # 本场直播已发过失败通知的主播


def _read_list(path: Path) -> list[str]:
    if not path.exists():
        return []
    out: list[str] = []
    for x in json.loads(path.read_text("utf-8")):
        n = str(x).strip().lstrip("@").lower()
        if n and n not in out:
            out.append(n)
    return out


def _write_list(path: Path, names) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(list(names), ensure_ascii=False, indent=2), "utf-8")
    os.replace(tmp, path)


def save_targets() -> None:
    _write_list(TARGETS_FILE, monitors)


def save_record_set() -> None:
    _write_list(RECORD_FILE, [u for u in monitors if u in record_set])


def live_url(u: str) -> str:
    return f"https://www.tiktok.com/@{u}/live"


def fmt_size(n: int) -> str:
    return f"{n / 1e9:.2f} GB" if n >= 1e9 else f"{n / 1e6:.1f} MB"


# ----------------------------------------------------------------------------
# Telegram 推送
# ----------------------------------------------------------------------------
async def send_tg(text: str) -> bool:
    if not (TG_BOT_TOKEN and TG_CHAT_ID):
        log.warning("没有设置 TG_BOT_TOKEN / TG_CHAT_ID, 无法推送")
        return False
    try:
        async with httpx.AsyncClient(timeout=20) as c:
            r = await c.post(f"{TG_API}/sendMessage",
                             json={"chat_id": TG_CHAT_ID, "text": text})
        if r.status_code == 200:
            return True
        log.warning("Telegram 发送失败: HTTP %s %s", r.status_code, r.text[:200])
    except Exception as e:
        log.warning("Telegram 发送失败: %r", e)
    return False


# ----------------------------------------------------------------------------
# 录制
# ----------------------------------------------------------------------------
# 录制流程:
#   开播 -> yt-dlp 录成原始片段 (*_partN.raw.flv)
#   连接断开或 60 秒收不到画面 -> 自动重连, 接着录下一段
#   直播结束 / 关闭录制 -> 把所有片段转成统一分辨率的 mp4 并合并成一个文件, 删除原始片段
STALL_SECONDS = 60                 # 多久收不到新画面就判定断流


class Session:
    """一场直播的录制: 可能由多个片段组成."""
    def __init__(self, username: str, stamp: str | None = None) -> None:
        self.username = username
        self.stamp = stamp or datetime.now().strftime("%Y%m%d_%H%M%S")
        self.parts: list[Path] = []
        self.count = 0
        self.stopped_by_user = False
        self.wall = 0.0                     # 有内容的片段一共录了多少秒 (墙上时间)
        self.fmt = 0                        # 下一段用 FORMATS 里的第几种线路
        self.fails = 0                      # 连续几段没录到内容
        self.switches = 0                   # 因为没画面换了几次线路
        self.upgrades = 0                   # 从备用线路换回直连几次
        self.direct_bad = False             # 直连在这场里没画面过: 不再自动换回去
        self.api_status: int | None = None  # 直连时 TikTok 接口说的状态: 2 在直播, 4 没直播


sessions: dict[str, Session] = {}


def raw_files(base: Path) -> list[Path]:
    return sorted(p for p in REC_DIR.glob(base.name + ".raw.*") if p.is_file())


# 录制线路, 卡住或拿不到内容时依次换下一种:
#   直连 = 自己向 TikTok 的 api-live/user/room 要地址, 用 flv_fetch.py 直接存流 (不依赖 yt-dlp)
#   其余三种由 yt-dlp 负责 (yt-dlp 2026.12 在没有 HLS 的直播上会报 400 并误判「没在直播」, 所以放在后面)
FORMATS = [
    ("直连 FLV", "direct", ""),
    ("yt-dlp 原画 FLV", "ytdlp", "best[ext=flv]/best"),
    ("yt-dlp 其他画质 FLV", "ytdlp", "best[ext=flv][format_id!=rtmp-pull][format_id!*=origin]/best[ext=flv]/best"),
    ("yt-dlp HLS", "ytdlp", "best[protocol^=m3u8]/best"),
]
FETCHER = HERE / "flv_fetch.py"
_QUALITY = ["origin", "uhd_60", "uhd", "hd_60", "hd", "sd", "ld"]


async def stream_urls(u: str) -> tuple[int | None, list[tuple[str, str]]]:
    """问 TikTok 要直播的 FLV 地址. 返回 (状态: 2=在直播, 4=没直播, None=没问到, [(说明, 地址), ...] 画质从高到低)"""
    mon = monitors.get(u) or Monitor(u)
    asked, d = mon.room
    mon.room = (0.0, {})                     # 一个回答只用一次; 断流后再来, 要问新的
    if time.time() - asked < ROOM_FRESH:
        if parse_room(d)[1]:
            return parse_room(d)             # 刚查过开播, 直接用那次的地址, 不再多问
        log.info("[@%s] 查开播的回答里还没有直播流地址 (状态 %s)", u, parse_room(d)[0])
    for wait in (2, 4, 6, None):             # TikTok 有时临时拒绝 (HTTP 403, 空内容), 隔几秒再问
        try:
            d = await mon.ask()
            mon.room = (0.0, {})
            break
        except Exception as e:
            log.warning("[@%s] 直连地址没问到: %r%s", u, e, f", {wait} 秒后再问" if wait else "")
            if wait is None:
                return None, []
            await asyncio.sleep(wait)
    return parse_room(d)


def parse_room(d: dict) -> tuple[int | None, list[tuple[str, str]]]:
    """从 api-live/user/room 的 data 里取出 FLV 地址, 画质从高到低. 有两组地址 (A: streamData, B: hevcStreamData;
    B 组名字里有 hevc, 但实测里面也可能是 H.264), 同画质先用 A 组."""
    status = (d.get("user") or {}).get("status")
    if status != 2:
        return status, []
    blocks = {}
    for key, codec in (("streamData", "A"), ("hevcStreamData", "B")):
        try:
            raw = (((d.get("liveRoom") or {}).get(key) or {}).get("pull_data") or {}).get("stream_data")
            blocks[codec] = json.loads(raw).get("data", {}) if raw else {}
        except (ValueError, AttributeError):
            blocks[codec] = {}
    out = []
    for name in _QUALITY:
        for codec in ("A", "B"):
            url = ((blocks[codec].get(name) or {}).get("main") or {}).get("flv")
            if url:
                out.append((f"{name}/{codec}", url))
    return status, out


def recorder_command(u: str, base: Path, fmt: int = 0) -> list[str]:
    cmd = [sys.executable, "-m", "yt_dlp", "--no-part", "--no-progress", "--newline",
           "--hls-use-mpegts", "-f", FORMATS[fmt % len(FORMATS)][2] or "best[ext=flv]/best",
           "-o", f"{base}.raw.%(ext)s"]
    if FFMPEG:
        cmd += ["--ffmpeg-location", FFMPEG]
    return cmd + [live_url(u)]


async def terminate(proc) -> None:
    try:
        proc.send_signal(signal.SIGINT)
    except ProcessLookupError:
        return
    try:
        await asyncio.wait_for(proc.wait(), 15)
    except asyncio.TimeoutError:
        try:
            proc.kill()
        except ProcessLookupError:
            pass


def load_sources() -> dict[str, str]:
    try:
        d = json.loads(SOURCES_FILE.read_text("utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def note_source(name: str, quality: str, drop: tuple[str, ...] = ()) -> None:
    """记下一段录像 (或一场成品) 的画质来源. 存盘, 因为转换和上传常常在重启以后."""
    d = {k: v for k, v in load_sources().items() if k != name and k not in drop}
    d[name] = quality
    tmp = SOURCES_FILE.with_suffix(".tmp")
    try:
        tmp.write_text(json.dumps(dict(list(d.items())[-500:]), ensure_ascii=False, indent=2), "utf-8")
        os.replace(tmp, SOURCES_FILE)
    except OSError as e:
        log.warning("画质来源没记下来: %r", e)


def main_source(parts: list[Path]) -> str:
    """整场的来源: 九成以上 (按大小) 是同一种才算, 否则是 mixed"""
    d, size = load_sources(), collections.Counter()
    for p in parts:
        size[d.get(p.name.split(".raw.")[0], "?")] += p.stat().st_size
    name, n = size.most_common(1)[0]
    return name if n >= 0.9 * sum(size.values()) else "mixed"


async def start_recording(u: str) -> None:
    if u in recorders or time.time() < rec_retry_at.get(u, 0):
        return
    REC_DIR.mkdir(exist_ok=True)
    free_gb = shutil.disk_usage(REC_DIR).free / 1e9
    if free_gb < MIN_FREE_GB:
        rec_retry_at[u] = time.time() + REC_RETRY_AFTER
        if u not in rec_warned:
            rec_warned.add(u)
            await send_tg(f"@{u} 正在直播, 但硬盘只剩 {free_gb:.1f} GB, 没有录制. 请清理空间.")
        return
    sess = sessions.get(u)
    if sess is None:
        sess = sessions[u] = Session(u)
    sess.count += 1
    base = REC_DIR / f"{u}_{sess.stamp}_part{sess.count}"
    label, kind, _ = FORMATS[sess.fmt % len(FORMATS)]
    if kind == "direct":
        sess.api_status, urls = await stream_urls(u)
        label = f"{label}, {urls[0][0]}" if urls else f"{label}, 没拿到地址 (状态 {sess.api_status})"
        cmd = [sys.executable, str(FETCHER), urls[0][1] if urls else "", f"{base}.raw.flv"]
        if urls:
            note_source(base.name, urls[0][0].split("/")[0])
    else:
        cmd = recorder_command(u, base, sess.fmt)
    proc = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    rec = Recording(u, proc, base, sess.fmt)
    recorders[u] = rec
    if shutil.which("caffeinate"):           # macOS: 录制期间不让电脑睡眠
        try:
            await asyncio.create_subprocess_exec("caffeinate", "-i", "-w", str(proc.pid))
        except Exception:
            pass
    log.info("[@%s] 开始录制 -> %s (%s)", u, base.name, label)
    asyncio.create_task(watchdog(rec))
    asyncio.create_task(watch_recording(rec, sess))


class FlvScan:
    """边录边读 FLV: 每次调用告诉你从上次到现在多了几帧音视频. 不是 FLV (例如 HLS) 返回 -1."""
    def __init__(self) -> None:
        self.path: Path | None = None
        self.pos = 0

    def update(self, path: Path) -> int:
        if path != self.path:
            self.path, self.pos = path, 0
        size = path.stat().st_size
        new = 0
        with open(path, "rb") as f:
            if self.pos == 0:
                head = f.read(13)
                if len(head) < 13:
                    return 0
                if head[:4] != b"FLV\x01":
                    return -1
                self.pos = 13
            while self.pos + 11 <= size:
                f.seek(self.pos)
                h = f.read(11)
                if h[:4] == b"FLV\x01":                     # 中途重连: 新的文件头
                    if self.pos + 13 > size:
                        break
                    self.pos += 13
                    continue
                kind, n = h[0] & 0x1F, int.from_bytes(h[1:4], "big")
                if kind not in (8, 9, 18) or h[8:11] != b"\0\0\0":   # 乱码: 跳到下一个文件头
                    rest = f.read(min(size - self.pos - 11, 8 << 20))
                    k = (h[1:] + rest).find(b"FLV\x01")
                    if k < 0:
                        self.pos = max(self.pos + 1, size - 12)
                        break
                    self.pos += 1 + k
                    continue
                end = self.pos + 11 + n + 4
                if end > size:                               # 这一帧还没写完
                    break
                if kind != 18 and _is_media(kind, f.read(min(n, 2))):
                    new += 1
                self.pos = end
        return new


async def watchdog(rec: Recording) -> None:
    """一分钟没有新的音视频帧就断开重连 (换下一条线路).
    只看文件大小不够: 服务器可能一直在发数据, 里面却没有画面."""
    step = max(1, STALL_SECONDS // 4)
    quiet, last = 0, 0
    while rec.proc.returncode is None:
        await asyncio.sleep(step)
        if rec.proc.returncode is not None:
            return
        files = raw_files(rec.base)
        size = sum(p.stat().st_size for p in files)
        try:
            frames = rec.scan.update(files[0]) if files else 0
        except OSError:
            frames = -1
        moved = (size - last >= 32_000) if frames < 0 else frames > 0
        grew, last = size - last, size
        quiet = 0 if moved else quiet + step
        if quiet >= STALL_SECONDS:
            rec.stall_note = f"{quiet} 秒没有新画面" + (
                f" (文件还在变大, 最近 {step} 秒多了 {grew // 1024} KB)" if grew > 0 else "")
            log.warning("[@%s] %s, 断开重连", rec.username, rec.stall_note)
            rec.stalled = True
            await terminate(rec.proc)
            return


def back_to_direct(u: str) -> bool:
    """正用备用线路 (yt-dlp) 录, 画质往往低一截. 每分钟查开播时, 回答里本来就带直连地址: 有了就换回去接着录."""
    rec, sess, mon = recorders.get(u), sessions.get(u), monitors.get(u)
    if (rec is None or sess is None or mon is None or FORMATS[rec.fmt][1] == "direct" or sess.direct_bad
            or sess.upgrades >= 3 or rec.stopped_by_user or rec.stalled or rec.upgrade or rec.proc.returncode is not None
            or time.time() - rec.started < 20 or not parse_room(mon.room[1])[1]):
        return False
    sess.upgrades += 1
    rec.upgrade = True
    log.info("[@%s] 拿到直连地址了, 从 %s 换回直连 (高画质)", u, FORMATS[rec.fmt][0])
    asyncio.create_task(terminate(rec.proc))         # watch_recording 会马上接着录下一段
    return True


async def end_recording(u: str) -> bool:
    """用户关闭录制或删除主播: 停掉当前片段, 整理已录内容."""
    sess = sessions.get(u)
    if sess is not None:
        sess.stopped_by_user = True
    rec = recorders.get(u)
    if rec is not None and rec.proc.returncode is None:
        rec.stopped_by_user = True
        asyncio.create_task(terminate(rec.proc))     # watch_recording 会接着整理
        return True
    if sess is not None:
        asyncio.create_task(finalize(u, sess))
        return True
    return False


async def watch_recording(rec: Recording, sess: Session) -> None:
    u = rec.username
    assert rec.proc.stdout is not None
    async for line in read_lines(rec.proc.stdout):
        rec.tail.append(line)
    code = await rec.proc.wait()
    if recorders.get(u) is rec:
        del recorders[u]
    files = []
    for p in raw_files(rec.base):
        if p.stat().st_size > 64_000:
            files.append(p)
        else:
            p.unlink(missing_ok=True)        # 几乎是空的片段, 丢掉
    sess.parts.extend(files)
    took = time.time() - rec.started
    if files:
        sess.wall += took
    log.info("[@%s] 片段 %s 结束: exit %s, 用时 %.1f 分钟, 文件 %s | %s", u, rec.base.name, code, took / 60,
             fmt_size(sum(p.stat().st_size for p in files)) if files else "无",
             " | ".join(list(rec.tail)[-3:])[:400])
    stopped = rec.stopped_by_user or sess.stopped_by_user
    mon = monitors.get(u)
    want_more = (u in record_set and not stopped and mon is not None and mon.status in ("直播中", "查询失败"))

    if rec.upgrade:                          # 换回直连
        sess.fmt = 0
    if rec.stalled:                          # 没画面: 下一段换一条线路
        sess.direct_bad = sess.direct_bad or FORMATS[rec.fmt][1] == "direct"
        sess.fmt = (rec.fmt + 1) % len(FORMATS)
        sess.switches += 1
        log.info("[@%s] 下一段改用 %s", u, FORMATS[sess.fmt][0])

    if files and want_more:                  # 断流或断线, 但直播还在: 马上接着录
        sess.fails = 0
        log.info("[@%s] 录制片段结束 (%s), %s接着录", u,
                 "换线路" if rec.upgrade else "没画面" if rec.stalled else f"exit {code}", "马上" if rec.upgrade else "3 秒后")
        await asyncio.sleep(0 if rec.upgrade else 3)
        if sessions.get(u) is sess:
            await start_recording(u)
        return

    ended = sess.api_status == 4             # 只信 TikTok 接口; yt-dlp 的「没在直播」可能是误判
    if not files and want_more and not ended and sess.fails < len(FORMATS) - 1:
        sess.fails += 1                      # 这一段没录到内容: 换一条线路马上再试
        sess.fmt = (rec.fmt + 1) % len(FORMATS)
        log.info("[@%s] 这一段没录到内容, 改用 %s 再试", u, FORMATS[sess.fmt][0])
        await asyncio.sleep(3)
        if sessions.get(u) is sess:
            await start_recording(u)
        return

    if not files and not sess.parts and not stopped:   # 一点都没录到
        if sessions.get(u) is sess:
            del sessions[u]
        if ended:                                    # TikTok 接口说已经下播, 不算故障
            rec_retry_at[u] = time.time() + 120
            log.info("[@%s] TikTok 接口显示已经下播, 不录了", u)
            return
        soon = sess.api_status in (None, 2)          # 没问到, 或者 TikTok 说在播: 很快再试
        rec_retry_at[u] = time.time() + (REC_RETRY_SOON if soon else REC_RETRY_AFTER)
        log.warning("[@%s] 录制失败 (exit %s): %s", u, code, " | ".join(rec.tail))
        if u not in rec_warned:
            rec_warned.add(u)
            detail = "\n".join(list(rec.tail)[-3:])[:600]
            await send_tg(f"@{u} 录制没能开始, {'1 分钟后再试, 录上之前会一直试' if soon else '10 分钟后会再试'}.\n{detail}")
        return

    if not stopped and not files:            # 续录失败 (通常是已经下播), 稍后再允许重试
        rec_retry_at[u] = time.time() + 120
    await finalize(u, sess)


# ----------------------------------------------------------------------------
# 夜里再做重活: 转换和加字幕很吃电脑. 白天只录制, 到了设定的时间再一个一个做.
# 队列就是硬盘上的文件 (原始片段 + subtitle_queue.json), 程序重启也不会丢.
# ----------------------------------------------------------------------------
night: dict = {"on": False, "start": "02:00", "end": "09:00"}
heavy_now = False                           # 发了 /night now: 先不管时间, 把排队的做完
heavy_lock = asyncio.Lock()                 # 转换和加字幕一次只做一件
heavy_waiting: dict[str, str] = {}          # 还在等的: 文件名 -> 在等什么
TIME = re.compile(r"(\d{1,2})(?:[:：点](\d{1,2})?)?")


def load_night() -> None:
    try:
        d = json.loads(NIGHT_FILE.read_text("utf-8"))
        night.update({k: d[k] for k in night if k in d})
    except (OSError, ValueError, TypeError):
        pass


def save_night() -> None:
    tmp = NIGHT_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(night), "utf-8")
    os.replace(tmp, NIGHT_FILE)


def _minutes(hhmm: str) -> int:
    h, m = hhmm.split(":")
    return int(h) * 60 + int(m)


def may_start(need: float = 0, now: datetime | None = None) -> bool:
    """现在能不能开始一件要 need 分钟的重活. 快到结束时间、做不完的, 留到第二天夜里."""
    if not night["on"] or heavy_now:
        return True
    now = now or datetime.now()
    start, end = _minutes(night["start"]), _minutes(night["end"])
    length = (end - start) % 1440 or 1440
    gone = (now.hour * 60 + now.minute - start) % 1440
    # 比整个夜晚还长的活, 只能在刚开始的时候做
    return gone < length and (need <= length - gone or (need > length and gone < 60))


@contextlib.asynccontextmanager
async def heavy(name: str, what: str, need: float = 0):
    """排队等到可以做重活, 一次只放一件进来."""
    heavy_waiting[name] = what
    try:
        while True:
            while not may_start(need):
                await asyncio.sleep(20)
            await heavy_lock.acquire()
            if may_start(need):              # 排到的时候可能已经过了结束时间
                break
            heavy_lock.release()
    finally:
        heavy_waiting.pop(name, None)
    try:
        yield
    finally:
        heavy_lock.release()


def night_text() -> str:
    if not night["on"]:
        return "现在是: 录完马上转换和加字幕. 想改成夜里做, 发 /night 02:00 09:00"
    return (f"现在是: 每天 {night['start']} 到 {night['end']} 才转换、加字幕、上传, 其他时间只录制."
            + (" (已发 /night now, 正在提前做)" if heavy_now else "")
            + "\n改时间: /night 01:00 08:00   马上开始做: /night now   不分时间: /night off")


def set_night(rest: str) -> str:
    global heavy_now
    word = rest.strip().lower()
    if word in ("", "status"):
        return night_text()
    if word in ("now", "马上", "现在"):
        heavy_now = True
        return "好, 现在就开始做排队的转换和字幕. 全部做完后恢复夜里的时间."
    if word in ("off", "关闭", "关"):
        night["on"] = False
    elif word in ("on", "开启", "开"):
        night["on"], heavy_now = True, False
    else:
        got = TIME.findall(word)
        times = [(int(h), int(m or 0)) for h, m in got]
        if len(times) != 2 or any(h > 23 or m > 59 for h, m in times) or times[0] == times[1]:
            return "没看懂时间. 例子: /night 02:00 09:00"
        night["start"], night["end"] = (f"{h:02}:{m:02}" for h, m in times)
        night["on"], heavy_now = True, False
    save_night()
    return night_text()


async def night_watch() -> None:
    """/night now 的那一批全部做完后, 恢复按时间做."""
    global heavy_now
    idle = 0
    while True:
        await asyncio.sleep(20)
        busy = heavy_waiting or heavy_lock.locked() or sub_pending
        idle = 0 if busy else idle + 1
        if heavy_now and idle >= 3:
            heavy_now = False
            if night["on"]:
                await send_tg("排队的都做完了, 恢复成夜里再做.")


async def read_lines(stream: asyncio.StreamReader):
    """一行一行读程序的输出. ffmpeg 的进度只用 \\r 刷新、从不换行, 用 StreamReader 自带的按行读取,
    一「行」超过 64 KB 就会报错, 没人接着读, 程序也就卡死了. 所以这里 \\r 和 \\n 都算换行."""
    buf = b""
    while chunk := await stream.read(8192):
        *lines, buf = re.split(rb"[\r\n]+", buf + chunk)
        if len(buf) > 65536:
            lines, buf = [*lines, buf], b""
        for x in lines:
            if x.strip():
                yield x.decode("utf-8", "replace").strip()
    if buf.strip():
        yield buf.decode("utf-8", "replace").strip()


async def run_ffmpeg(args: list[str]) -> tuple[int, str]:
    low = ["nice", "-n", "10"] if shutil.which("nice") else []      # 别跟你正在用的软件抢电脑
    p = await asyncio.create_subprocess_exec(
        *low, FFMPEG, "-y", "-hide_banner", "-nostdin", *args,
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
    _, err = await p.communicate()
    return p.returncode, err.decode("utf-8", "replace")


async def probe(path: Path) -> dict:
    _, err = await run_ffmpeg(["-i", str(path)])
    info = {"w": 0, "h": 0, "fps": 0.0, "audio": "Audio:" in err, "hevc": "Video: hevc" in err, "video": "Video:" in err, "dur": 0.0}
    m = re.search(r"Video:.*?\b(\d{2,5})x(\d{2,5})\b", err)
    if m:
        info["w"], info["h"] = int(m.group(1)), int(m.group(2))
    m = re.search(r"([\d.]+) fps", err)
    if m:
        info["fps"] = float(m.group(1))
    m = re.search(r"Duration: (\d+):(\d+):([\d.]+)", err)
    if m:
        info["dur"] = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
    return info


async def main_size(parts: list[Path]) -> tuple[int, int]:
    """整场里出现时间最长的画面形状, 取这种形状里最清晰的宽高. 主播和别人连线时形状会变, 所以不能只看开头;
    换线路时形状不变、清晰度会变, 不能因为低清的录得久, 就把高清的也缩小. 只解码关键帧, 很快."""
    seen: collections.Counter = collections.Counter()
    for p in parts:
        _, err = await run_ffmpeg(["-skip_frame", "nokey", "-i", str(p), "-map", "0:v:0",
                                   "-vf", "showinfo", "-fps_mode", "passthrough", "-f", "null", "-"])
        seen.update((int(w), int(h)) for w, h in re.findall(r"Parsed_showinfo.*? s:(\d+)x(\d+) ", err))
    return pick_size(seen)


def pick_size(seen: dict[tuple[int, int], int]) -> tuple[int, int]:
    def alike(a, b):                         # 宽高比差不到 3% 算同一种形状
        return abs(a[0] * b[1] - b[0] * a[1]) < 0.03 * b[0] * a[1]
    if not seen:
        return 0, 0
    main = max(seen, key=lambda s: (sum(n for x, n in seen.items() if alike(x, s)), seen[s]))
    return max((x for x in seen if alike(x, main)), key=lambda x: x[0] * x[1])


def frame_size(w: int, h: int) -> tuple[int, int]:
    """成品画面的宽高: 跟着主播的原画面走, 这样不用补黑边. 长边小于 1280 的放大到 1280."""
    if not w or not h:
        return 720, 1280
    k = min(2560, max(1280, max(w, h))) / max(w, h)
    return max(2, round(w * k / 2) * 2), max(2, round(h * k / 2) * 2)


async def merge_parts(parts: list[Path], final: Path, facts: dict | None = None) -> float:
    """把片段转成统一分辨率的 H.264/AAC 并合并. 成功返回时长(秒), 失败返回 0."""
    if not FFMPEG:
        return 0.0
    infos = [await probe(p) for p in parts]
    pairs = [(p, i) for p, i in zip(parts, infos) if i["video"]]
    if not pairs:
        return 0.0
    first = next((i for _, i in pairs if i["w"] and i["h"]), {"w": 720, "h": 1280})
    facts = facts or {}
    only = pairs[0] if len(pairs) == 1 and len(parts) == 1 else None
    if only and only[1]["audio"] and facts.get(only[0], {}).get("plain"):
        # 一整段、中途没换画面形状: 画面原样保存, 一点画质都不丢, 也几乎不占电脑. 声音补齐空隙
        rc, err = await run_ffmpeg(["-loglevel", "error", "-i", str(only[0]), "-map", "0:v:0", "-map", "0:a:0",
                                    "-c:v", "copy", *(["-tag:v", "hvc1"] if only[1]["hevc"] else []),
                                    "-af", "aresample=async=1:first_pts=0", "-c:a", "aac", "-b:a", "128k",
                                    "-ar", "48000", "-ac", "2", "-movflags", "+faststart", str(final)])
        done = await probe(final) if rc == 0 and final.exists() else {"dur": 0}
        want = facts[only[0]]["seconds"]
        if done["dur"] and abs(done["dur"] - want) < max(5, want * 0.02):
            log.info("画面原样保存, 没有重新压缩")
            return done["dur"]
        log.warning("不能原样保存, 改为重新压缩: %s", err.strip()[-200:])
        final.unlink(missing_ok=True)
    w, h = await main_size([p for p, _ in pairs])
    W, H = frame_size(w or first["w"], h or first["h"])
    # 帧率按整场里流畅的时候算; 只看开头的话, 刚开播卡的时候会算低
    fps = round(max((facts.get(p, {}).get("fps", 0) for p, _ in pairs), default=0) or first.get("fps") or 30)
    fps = min(30, max(10, fps))
    vf = (f"scale={W}:{H}:force_original_aspect_ratio=decrease,"
          f"pad={W}:{H}:(ow-iw)/2:(oh-ih)/2,setsar=1")
    tmp = final.with_name(final.stem + ".merging")
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir()
    outs = []
    try:
        for n, (p, info) in enumerate(pairs, 1):
            out = tmp / f"n{n}.mp4"
            src = ["-loglevel", "error", "-fflags", "+genpts+discardcorrupt", "-i", str(p)]
            if info["audio"]:
                maps = ["-map", "0:v:0", "-map", "0:a:0"]
            else:
                src += ["-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo"]
                maps = ["-map", "0:v:0", "-map", "1:a:0", "-shortest"]
            common = maps + ["-vf", vf, "-fps_mode", "cfr", "-r", str(fps),
                             "-af", "aresample=async=1:first_pts=0",      # 补齐丢包留下的音频空隙, 声音和时间轴一致
                             "-c:a", "aac", "-b:a", "128k", "-ar", "48000", "-ac", "2",
                             "-movflags", "+faststart"]
            ok = False
            # crf 16: 肉眼看不出损失, 再低只是文件变大、更吃电脑. 后面压字幕还要再编码一次, 这一步先丢细节, 后面就补不回来了
            for enc in (["-c:v", "libx264", "-preset", "veryfast", "-crf", "16", "-pix_fmt", "yuv420p"],
                        ["-c:v", "h264_videotoolbox", "-b:v", "12M", "-pix_fmt", "yuv420p"]):
                rc, err = await run_ffmpeg(src + common + enc + [str(out)])
                if rc == 0 and out.exists() and out.stat().st_size > 0:
                    ok = True
                    break
                log.warning("转换片段失败 (%s): %s", enc[1], err.strip()[-300:])
            if not ok:
                return 0.0
            outs.append(out)
        if len(outs) == 1:
            os.replace(outs[0], final)
        else:
            lst = tmp / "list.txt"
            lst.write_text("".join("file '" + str(o).replace("'", "'\\''") + "'\n" for o in outs), "utf-8")
            rc, err = await run_ffmpeg(["-loglevel", "error", "-f", "concat", "-safe", "0", "-i", str(lst),
                                        "-c", "copy", "-movflags", "+faststart", str(final)])
            if rc != 0:
                log.warning("合并失败: %s", err.strip()[-300:])
                return 0.0
        return (await probe(final))["dur"] or 0.1
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def stitch_parts(parts: list[Path], tmp: Path) -> tuple[list[Path], float | None, list[str], dict]:
    """转换前先用 flv_stitcher 把每个 FLV 片段理顺. 返回: 要转换的文件, 实际录到的画面秒数 (算不出是 None), 说明, 每个文件的情况 (帧率、能不能原样保存)."""
    facts: dict[Path, dict] = {}
    out: list[Path] = []
    total: float | None = 0.0
    notes: list[str] = []
    for i, p in enumerate(parts):
        plan = None
        if plan_flv_stitch is not None and p.suffix.lower() == ".flv":
            try:
                plan = plan_flv_stitch(p)
            except OSError as e:
                notes.append(f"{p.name}: 读不了连接信息 ({e})")
        dur = plan.report.duration if plan else None
        if plan is None or dur is None or dur <= 0:
            total = None
            out.append(p)
            continue
        r = plan.report
        if plan.parts > 1 or r.restarts or r.resent_ms:
            q = tmp / f"stitched_{i}.flv"
            with open(q, "wb") as fh:
                write_flv_stitch(p, plan, fh)
            out.append(q)
            bits = [f"接上 {r.connections} 段连接"]
            if r.resent_ms:
                bits.append(f"去掉重发的 {r.resent_ms / 1000:.0f} 秒")
            if r.missing_ms:
                bits.append(f"连接之间漏了 {r.missing_ms / 1000:.0f} 秒")
            notes.append(f"{p.name}: " + ", ".join(bits))
        else:
            out.append(p)
        notes += [f"{p.name}: {x}" for x in r.problems]
        if retime is not None:
            line = retime(out[-1])
            if line.jumps:                       # 时间戳突然往前跳: 压掉, 不然会变成很长的定格画面
                q = tmp / f"retimed_{i}.flv"
                with open(q, "wb") as fh:
                    line = retime(out[-1], fh)
                notes.append(f"{p.name}: 去掉了 {line.jumps} 处空档, 共 {line.removed:.0f} 秒")
                out[-1] = q
            dur = line.seconds or dur
            facts[out[-1]] = {"fps": line.fps, "seconds": line.seconds,
                              "plain": plan.video_setups == 1 and not line.backwards and not r.problems}
        if total is not None:
            total += dur
    return out, total, notes, facts


async def finalize(u: str, sess: Session, recovered: bool = False) -> None:
    if sessions.get(u) is sess:
        del sessions[u]
    parts = [p for p in sess.parts if p.exists()]
    if not parts:
        if sess.stopped_by_user:
            await send_tg(f"@{u} 的录制已停止 (还没录到内容)")
        return
    final = REC_DIR / f"{u}_{sess.stamp}.mp4"
    size = sum(p.stat().st_size for p in parts)
    need = size / 60e6                       # 粗略估计要几分钟
    if not may_start(need):
        log.info("[@%s] 录完了 (%s), 等到 %s 再转换和加字幕", u, fmt_size(size), night["start"])
        if not recovered:
            await send_tg(f"@{u} 录制结束, 已保存 ({fmt_size(size)}).\n"
                          f"今晚 {night['start']} 开始转换、加字幕、上传. 想马上做就发 /night now")
    if final.name in heavy_waiting:          # 已经在排队了, 不重复做
        return
    async with heavy(final.name, "转换", need):
        parts = [p for p in parts if p.exists()]
        if not parts:                        # 等的时候被你手动删掉了: 不用做, 也不算失败
            log.info("[@%s] 原始录像已经不在了, 跳过: %s", u, final.name)
            return
        await finalize_now(u, sess, parts, final, recovered)


async def finalize_now(u: str, sess: Session, parts: list[Path], final: Path, recovered: bool) -> None:
    log.info("[@%s] 整理录制: %d 个片段 -> %s", u, len(parts), final.name)
    tmp = final.with_name(final.stem + ".stitch")
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir()
    try:
        work, media, notes, facts = await asyncio.to_thread(stitch_parts, parts, tmp)
        for n in notes:
            log.info("[@%s] %s", u, n)
        secs = await merge_parts(work, final, facts)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    if media:                                # 跟原始文件里实际录到的画面比
        short = 0 < secs < media - max(30.0, 0.05 * media)
    else:                                    # 算不出来就跟录制时间比
        short = sess.wall > 120 and 0 < secs < 0.5 * sess.wall
    sparse = bool(media) and not short and sess.wall > 180 and media < 0.5 * sess.wall
    log.info("[@%s] 录制 %.0f 秒, 原始文件里画面 %s 秒, 转换出 %.0f 秒", u, sess.wall,
             f"{media:.0f}" if media else "?", secs)
    head = "整理了上次没处理完的录制: " if recovered else ""
    if secs <= 0:
        names = ", ".join(p.name for p in parts)
        await send_tg(f"{head}@{u} 录制结束, 但转换合并失败. 原始片段保留在 recordings 文件夹, "
                      f"可以用 VLC 或 IINA 播放: {names}")
        return
    note_source(final.stem, main_source(parts), tuple(p.name.split(".raw.")[0] for p in parts))
    kept: list[Path] = []
    for p in parts:
        if short:                                # 结果明显太短: 原始录像留着, 方便查原因或自己打开看
            keep = p.with_name(p.name.replace(".raw.", ".原始录像."))
            os.replace(p, keep)
            kept.append(keep)
        else:
            p.unlink(missing_ok=True)
    size = final.stat().st_size
    how = "已按你的指令停止录制" if sess.stopped_by_user else "直播录制完成"
    dur = "不到 1 分钟" if secs < 60 else f"约 {secs / 60:.0f} 分钟"
    extra = (f"\n中途断流 {len(parts) - 1} 次, 已自动续录并合并成一个文件"
             f" (断流期间的画面没有录到)") if len(parts) > 1 else ""
    if kept:
        got = f"原始文件里有约 {media / 60:.0f} 分钟画面" if media else f"这场录了约 {sess.wall / 60:.0f} 分钟"
        extra += (f"\n注意: {got}, 却只转换出 {secs / 60:.1f} 分钟, 可能出了问题."
                  f"\n原始录像已保留 (可以用 VLC 或 IINA 打开): " + ", ".join(p.name for p in kept))
    if sparse:
        extra += (f"\n提示: 连着录了约 {sess.wall / 60:.0f} 分钟, TikTok 只送来约 {media / 60:.0f} 分钟画面"
                  + (f", 中间自动换线路 {sess.switches} 次" if sess.switches else "")
                  + ". 多半是主播网络不好或者线路问题.")
        log.warning("[@%s] 结果太短, 原始录像已保留: %s", u, ", ".join(p.name for p in kept))
    log.info("[@%s] 录制完成 -> %s (%s)", u, final.name, fmt_size(size))
    nxt = ("\n接下来自动生成中文字幕, 完成后通知你" if subtitles_on(u)
           else "\n接下来自动上传到 Telegram, " + after_upload(final) if upload_ready() else "")
    await send_tg(f"{head}@{u} {how}\n视频时长{dur}, 大小 {fmt_size(size)}{extra}\n"
                  f"文件: recordings/{final.name}{nxt}")
    if subtitles_on(u):
        enqueue_subtitle(final)
    else:
        enqueue_upload(final, [final], up_caption(final, False))


async def recover_leftovers() -> None:
    """上次程序退出时没整理完的原始片段, 启动时补做."""
    if not REC_DIR.exists():
        return
    shows: dict[str, list[Path]] = {}
    for p in REC_DIR.glob("*.raw.*"):
        shows.setdefault(_show(p), []).append(p)
    # 同一场的几段要一起做: 只要有一段刚写过 (可能还在写), 整场都过两分钟再做
    fresh = [v for v in shows.values() if any(time.time() - p.stat().st_mtime < 120 for p in v)]
    for v in shows.values():
        if v not in fresh:
            await _recover(v)
    if fresh:
        sizes = {p: p.stat().st_size for v in fresh for p in v}
        await asyncio.sleep(130)
        for v in fresh:
            if all(not p.exists() or p.stat().st_size == sizes[p] for p in v):
                await _recover([p for p in v if p.exists()])


def _show(p: Path) -> str:
    """同一场直播的几段录像, 名字去掉「第几段」以后是一样的"""
    return re.sub(r"(_part\d+)?\.raw\..*$", "", p.name)


async def _recover(files: list[Path]) -> None:
    groups: dict[str, list[Path]] = {}
    for p in files:
        groups.setdefault(_show(p), []).append(p)

    def part_no(p: Path) -> int:
        m = re.search(r"_part(\d+)\.raw\.", p.name)
        return int(m.group(1)) if m else 0

    for key, parts in groups.items():
        bits = key.rsplit("_", 2)
        if len(bits) != 3:
            continue
        u = bits[0]
        sess = Session(u, stamp=f"{bits[1]}_{bits[2]}")
        sess.parts = sorted(parts, key=part_no)
        asyncio.create_task(finalize(u, sess, recovered=True))


# ----------------------------------------------------------------------------
# 自动字幕: 录完的视频交给「阿语字幕」的 run.sh, 跟手动拖进 App 效果一样
# ----------------------------------------------------------------------------
nosub_set: set[str] = set()
keep_set: set[str] = set()                  # 视频传完也留在电脑上的主播
sub_pending: list[str] = []                 # 等待/正在加字幕的视频 (存盘, 重启后接着做)
sub_current: dict = {}                      # 正在处理的那一个
sub_queue: asyncio.Queue | None = None


def sub_output(video: Path) -> Path:
    return video.with_name(video.stem + "_注音.mp4")


def load_sub_pending() -> list[str]:
    """队列里是文件路径, 不能像用户名那样转成小写 (转了以后, 传完就认不出是 recordings 里的文件, 不会删)."""
    try:
        data = json.loads(SUB_QUEUE_FILE.read_text("utf-8"))
    except (OSError, ValueError):
        return []
    here = {str(p).lower(): str(p) for p in REC_DIR.glob("*.mp4")}      # 旧版存的小写路径, 换回真正的
    return list(dict.fromkeys(here.get(str(v).lower(), str(v)) for v in data if v))


def save_sub_pending() -> None:
    _write_list(SUB_QUEUE_FILE, sub_pending)


def subtitles_on(u: str) -> bool:
    return SUB_RUN is not None and u not in nosub_set


def enqueue_subtitle(video: Path) -> None:
    v = str(video)
    if sub_queue is None or v in sub_pending:
        return
    sub_pending.append(v)
    save_sub_pending()
    sub_queue.put_nowait(v)


async def process_subtitle(v: str) -> None:
    video = Path(v)
    if not video.exists():
        return
    if sub_output(video).exists():           # 字幕版早就做好了 (例如上次中途出错), 只差上传
        if upload_ready():
            enqueue_upload(sub_output(video), [sub_output(video), video], up_caption(video, True))
        return
    name = video.name
    start = time.time()
    log.info("开始生成中文字幕: %s", name)
    logdir = video.parent / "字幕文件" / "数据"
    logdir.mkdir(parents=True, exist_ok=True)
    tail: collections.deque[str] = collections.deque(maxlen=6)
    with open(logdir / f"{video.stem}_自动字幕.log", "w", encoding="utf-8") as logf:
        proc = await asyncio.create_subprocess_exec(
            *(["nice", "-n", "10"] if shutil.which("nice") else []), "bash", SUB_RUN, "--hint", SUB_HINT, v,
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT, start_new_session=True)
        sub_current.update(name=name, start=start, proc=proc)
        try:
            async for line in read_lines(proc.stdout):
                tail.append(line[:200])
                if not line.startswith("frame="):        # 压制进度每秒好几条, 不用都记下来
                    logf.write(line + "\n")
            code = await proc.wait()
        finally:
            if proc.returncode is None:      # 我们这边出错了: 别留下没人管的程序
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    os.killpg(proc.pid, signal.SIGTERM)
    minutes = (time.time() - start) / 60
    out = sub_output(video)
    if code == 0 and out.exists():
        log.info("中文字幕完成: %s (%.0f 分钟)", out.name, minutes)
        up = upload_ready()
        await send_tg(f"中文字幕版已生成 (用时约 {max(1, round(minutes))} 分钟)\n"
                      f"文件: recordings/{out.name}"
                      + ("\n接下来自动上传到 Telegram, " + after_upload(video) if up else ""))
        if up:
            enqueue_upload(out, [out, video], up_caption(video, True))
    else:
        log.warning("中文字幕失败 (exit %s): %s", code, " | ".join(tail))
        detail = "\n".join(list(tail)[-3:])
        await send_tg(f"{name} 自动加字幕没有完成. 可以稍后把它拖进「阿语字幕」App 再试一次.\n{detail}")
        enqueue_upload(video, [], up_caption(video, False, " (字幕没做成, 电脑上的视频保留)"))


async def subtitle_worker() -> None:
    tries: collections.Counter = collections.Counter()
    while True:
        v = await sub_queue.get()
        try:
            if sub_output(Path(v)).exists() or not Path(v).exists():
                await process_subtitle(v)                            # 只差上传, 不用等到夜里
            else:
                need = (await probe(Path(v)))["dur"] / 60 if FFMPEG else 0
                async with heavy(Path(v).name, "加字幕", need):      # 一分钟视频大约要一分钟
                    await process_subtitle(v)
        except asyncio.CancelledError:
            raise                      # 程序退出: 留在队列文件里, 下次启动接着做
        except Exception as e:
            log.warning("自动字幕出错 (%s): %r", Path(v).name, e)
            sub_current.clear()
            tries[v] += 1
            if tries[v] < 3:                 # 程序自己出错: 留在队列里再做, 已经听写、翻译好的会直接用
                sub_queue.put_nowait(v)
                await asyncio.sleep(5)
                continue
            await send_tg(f"{Path(v).name} 加字幕时程序连续出错 3 次, 先不做了, 视频留在电脑上.\n{e!r}"[:500])
        sub_current.clear()
        tries.pop(v, None)
        if v in sub_pending:
            sub_pending.remove(v)
            save_sub_pending()


def subtitle_status() -> str:
    if SUB_RUN is None:
        return "没找到「阿语字幕」程序 (run.sh), 自动字幕没有开启."
    lines = []
    if sub_current:
        mins = (time.time() - sub_current["start"]) / 60
        lines.append(f"正在加字幕: {sub_current['name']} (已 {mins:.0f} 分钟)")
    waiting = [Path(v).name for v in sub_pending if Path(v).name != sub_current.get("name")]
    if waiting:
        lines.append("排队中: " + ", ".join(waiting))
    todo = [f"{n} ({w})" for n, w in heavy_waiting.items() if Path(n).name not in waiting]
    if todo:
        lines.append("等着做: " + ", ".join(todo))
    if not lines:
        lines.append("目前没有要加字幕的视频.")
    if night["on"]:
        lines.append(night_text().splitlines()[0])
    if nosub_set:
        lines.append("录完不加字幕的主播: " + ", ".join("@" + u for u in sorted(nosub_set)))
    if keep_set:
        lines.append("传完留在电脑上的主播: " + ", ".join("@" + u for u in sorted(keep_set)))
    return "\n".join(lines + upload_status())


# ----------------------------------------------------------------------------
# 自动上传: 做好的视频用你自己的 Telegram 账号传到群里的话题 (tg_upload.py),
# 传成功才删除电脑上的视频; 失败就隔 15 分钟再试, 最多 3 次. 队列存盘, 重启后接着传.
# ----------------------------------------------------------------------------
up_pending: list[dict] = []
up_current: dict = {}
up_queue: asyncio.Queue | None = None
UP_RETRY_AFTER = int(os.getenv("TT_UP_RETRY_AFTER", "900"))
UP_MAX_TRIES = 3


def save_up_pending() -> None:
    tmp = UP_QUEUE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(up_pending, ensure_ascii=False, indent=2), "utf-8")
    os.replace(tmp, UP_QUEUE_FILE)


def load_up_pending() -> list[dict]:
    try:
        data = json.loads(UP_QUEUE_FILE.read_text("utf-8"))
    except (OSError, ValueError):
        return []
    return [x for x in data if isinstance(x, dict) and x.get("file")]


def name_parts(video: Path):
    """文件名 -> 用户名, 日期, 时间"""
    return re.match(r"(.+)_(\d{8})_(\d{6})$", video.stem.replace("_注音", ""))


def keep_local(video: Path) -> bool:
    m = name_parts(video)
    return bool(m) and m.group(1).lower() in keep_set


def after_upload(video: Path) -> str:
    return "传完视频也留在电脑上" if keep_local(video) else "传完删除电脑上的视频"


def keep_note() -> str:
    free = shutil.disk_usage(REC_DIR).free / 1e9
    return (f"\n视频留在电脑上的 recordings 文件夹, 硬盘还剩 {free:.0f} GB"
            + (f". 空间不多了, 看完请删掉一些 (少于 {MIN_FREE_GB} GB 就不能录制)" if free < KEEP_WARN_GB else ""))


def up_caption(video: Path, subbed: bool, note: str = "") -> str:
    m = name_parts(video)
    if m:
        u, d, t = m.groups()
        when = f"{d[:4]}-{d[4:6]}-{d[6:]} {t[:2]}:{t[2:4]}"
    else:
        u, when = video.stem, ""
    tag = "#" + re.sub(r"\W", "_", load_tags().get(u.lower()) or u)
    return f"[自动上传] @{u} 直播录像 {when}\n{'中文字幕版' if subbed else '原版'}{note}\n{tag}"


def tier(w: int, h: int) -> str:
    """清晰度按长边归档: 1920 是 1080P, 1280 是 720P. 不到一档就算低的那一档 (容许差 2%)"""
    for side, p in ((3840, 2160), (2560, 1440), (1920, 1080), (1280, 720), (960, 540), (854, 480)):
        if max(w, h) >= 0.98 * side:
            return f"{p}P"
    return "360P"


async def with_quality(caption: str, video: Path) -> str:
    """在「中文字幕版」后面写上这个视频实际的清晰度, 录的是 TikTok 原画就再写 Original"""
    try:
        i = await probe(video)
    except Exception as e:
        log.warning("读不出清晰度: %s: %r", video.name, e)
        return caption
    lines = caption.split("\n")
    if not i["w"] or len(lines) < 2:
        return caption
    lines[1] += "  " + tier(i["w"], i["h"])
    if load_sources().get(video.stem.replace("_注音", "")) == "origin":
        lines[1] += " Original"
    log.info("%s: %dx%d, 说明里写: %s", video.name, i["w"], i["h"], lines[1])
    return "\n".join(lines)


def enqueue_upload(file: Path, delete: list[Path], caption: str) -> None:
    if up_queue is None or not upload_ready():
        return
    f = str(file)
    if any(x["file"] == f for x in up_pending):
        return
    item = {"file": f, "delete": [str(p) for p in delete], "caption": caption, "tries": 0}
    up_pending.append(item)
    save_up_pending()
    up_queue.put_nowait(item)


def _delete_video(p: Path) -> bool:
    """只删 recordings 文件夹里的 mp4"""
    try:
        p = p.resolve()
        if p.parent != REC_DIR.resolve() or p.suffix.lower() != ".mp4" or not p.exists():
            return False
        p.unlink()
        return True
    except OSError:
        return False


async def process_upload(item: dict) -> str:
    f = Path(item["file"])
    if not f.exists():
        return "gone"
    start = time.time()
    caption = await with_quality(item["caption"], f)
    log.info("开始上传到 Telegram: %s", f.name)
    tail: collections.deque[str] = collections.deque(maxlen=4)
    proc = await asyncio.create_subprocess_exec(
        sys.executable, str(UPLOADER), str(f), "--caption", caption,
        stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT, start_new_session=True)
    up_current.update(name=f.name, start=start, proc=proc, pct="")
    async for line in read_lines(proc.stdout):
        tail.append(line[:200])
        if line.startswith("上传 "):
            up_current["pct"] = line.rsplit(" ", 1)[-1]
    code = await proc.wait()
    mins = max(1, round((time.time() - start) / 60))
    if code == 0:
        keep = keep_local(f)
        gone = [] if keep else [Path(p).name for p in item["delete"] if _delete_video(Path(p))]
        log.info("上传完成: %s, %s", f.name, "按 /keep 留在电脑上" if keep else f"删除: {gone}")
        await send_tg(f"已上传到 Telegram (用时约 {mins} 分钟): {f.name}"
                      + (keep_note() if keep else "\n电脑上的视频已删除" if gone else ""))
        return "done"
    item["tries"] = item.get("tries", 0) + 1
    detail = "\n".join(list(tail)[-2:])
    log.warning("上传失败 (exit %s, 第 %d 次): %s", code, item["tries"], " | ".join(tail))
    if item["tries"] < UP_MAX_TRIES:
        await send_tg(f"{f.name} 上传到 Telegram 失败, {max(1, UP_RETRY_AFTER // 60)} 分钟后自动重试"
                      f" (第 {item['tries']} 次)\n{detail}")
        return "retry"
    await send_tg(f"{f.name} 上传失败 {UP_MAX_TRIES} 次, 先不传了, 视频留在电脑上.\n{detail}")
    return "failed"


async def upload_worker() -> None:
    while True:
        item = await up_queue.get()
        result = "failed"
        try:
            result = await process_upload(item)
        except asyncio.CancelledError:
            raise                      # 程序退出: 留在队列文件里, 下次启动接着传
        except Exception as e:
            log.warning("自动上传出错: %r", e)
        up_current.clear()
        if result == "retry":
            save_up_pending()
            asyncio.get_running_loop().call_later(UP_RETRY_AFTER, up_queue.put_nowait, item)
        elif item in up_pending:
            up_pending.remove(item)
            save_up_pending()


def upload_status() -> list[str]:
    if not upload_ready():
        return []
    out = []
    if up_current:
        mins = (time.time() - up_current["start"]) / 60
        pct = f", {up_current['pct']}" if up_current.get("pct") else ""
        out.append(f"正在上传到 Telegram: {up_current['name']} (已 {mins:.0f} 分钟{pct})")
    waiting = [Path(x["file"]).name for x in up_pending if Path(x["file"]).name != up_current.get("name")]
    if waiting:
        out.append("等待上传: " + ", ".join(waiting))
    return out


def catch_up_uploads() -> None:
    """登录Telegram.command 等待重启期间做好的字幕版视频, 也补传"""
    if not UP_SINCE_FILE.exists():
        return
    try:
        since = float(UP_SINCE_FILE.read_text("utf-8").strip())
    except (OSError, ValueError):
        since = time.time()
    UP_SINCE_FILE.unlink(missing_ok=True)
    for sub in sorted(REC_DIR.glob("*_注音.mp4")):
        if sub.stat().st_mtime >= since:
            raw = sub.with_name(sub.name[:-len("_注音.mp4")] + ".mp4")
            enqueue_upload(sub, [sub, raw], up_caption(raw, True))


# ----------------------------------------------------------------------------
# 开播检测
# ----------------------------------------------------------------------------
SPREAD = 0                         # 每个主播错开多少秒再查. 实测错开 0.7 秒时一半以上被 TikTok 拒绝, 一起查几乎不会


async def check(mon: Monitor, delay: float = 0):
    try:
        await asyncio.sleep(delay)
        return mon, (await mon.ask())["liveRoom"]["status"] != 4, None
    except Exception as e:
        return mon, None, e


async def handle_result(mon: Monitor, is_live, err) -> None:
    async with mon.lock:
        u = mon.username
        if err is not None:
            mon.status = "查询失败"
            log.warning("[@%s] is_live() failed: %r", u, err)
            return
        if is_live:
            mon.status = "直播中"
            mon.offline_streak = 0
            if mon.was_live:
                log.info("[@%s] still live", u)
            else:
                log.info("[@%s] TRANSITION -> LIVE", u)
                ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                note = "\n已开始自动录制" if u in record_set else ""
                if await send_tg(f"@{u} is LIVE on TikTok\nDetected at: {ts}\n{live_url(u)}{note}"):
                    log.info("Telegram sent")
                    mon.was_live = True
                else:
                    log.warning("[@%s] alert NOT delivered - retry next cycle", u)
            if u in record_set:
                await start_recording(u)
                back_to_direct(u)
            return
        mon.status = "未开播"
        if mon.was_live:
            mon.offline_streak += 1
            log.info("[@%s] reads offline (%d/%d) - debouncing", u, mon.offline_streak, OFFLINE_CONFIRM)
            if mon.offline_streak >= OFFLINE_CONFIRM:
                log.info("[@%s] TRANSITION -> ended", u)
                mon.was_live = False
                mon.offline_streak = 0
                rec_warned.discard(u)
                rec_retry_at.pop(u, None)
                if u in sessions and u not in recorders:
                    asyncio.create_task(finalize(u, sessions[u]))
        else:
            log.info("[@%s] offline", u)


async def poll_loop() -> None:
    while True:
        todo = [check(m, i * SPREAD) for i, m in enumerate(list(monitors.values()))]
        for done in asyncio.as_completed(todo):         # 查到一个处理一个, 直播流地址还新鲜
            mon, is_live, err = await done
            if monitors.get(mon.username) is mon:      # 期间被删除的跳过
                await handle_result(mon, is_live, err)
        await asyncio.sleep(POLL_INTERVAL)


# ----------------------------------------------------------------------------
# Telegram 指令
# ----------------------------------------------------------------------------
def parse_command(text: str):
    s = text.strip()
    if s[:1] in ("+", "＋"):
        return "add", s[1:]
    if s[:1] in ("-", "－"):
        return "del", s[1:]
    low = s.lower()
    for action, words in CMDS:
        for w in words:
            if low.startswith(w):
                rest = s[len(w):]
                if w.startswith("/") and rest.startswith("@"):        # /add@某某bot 名字
                    head, _, tail = rest.partition(" ")
                    if head.lower().endswith("bot"):
                        return action, tail
                if w.isascii() and rest and not (rest[0].isspace() or rest[0] == "@"):
                    continue
                return action, rest
    return None, s


def extract_names(rest: str) -> list[str]:
    names: list[str] = []
    for tok in re.split(r"[\s,，、;；]+", rest.strip()):
        if not tok:
            continue
        m = re.search(r"tiktok\.com/@([A-Za-z0-9._]+)", tok)
        n = (m.group(1) if m else tok).strip().lstrip("@").lower()
        if n and n not in names:
            names.append(n)
    return names


async def add_streamer(n: str) -> str:
    if VALID_NAME.fullmatch(n) is None:
        return f"无法识别「{n}」: 请发用户名, 或 tiktok.com/@用户名 的链接 (短链接不行)"
    if n in monitors:
        return f"@{n} 已在名单里"
    mon = Monitor(n)
    monitors[n] = mon
    save_targets()
    _, is_live, err = await check(mon)
    await handle_result(mon, is_live, err)
    if err is not None:
        return f"已添加 @{n}, 但首次查询失败 ({type(err).__name__}), 过一两分钟发 /list 再看"
    return f"已添加 @{n} (当前: {'直播中' if is_live else '未开播'})"


async def handle_command(text: str) -> str:
    action, rest = parse_command(text)
    if action == "help":
        return HELP
    if action == "night":
        return set_night(rest)
    if action == "list":
        if not monitors:
            return "名单是空的. 发 /add 用户名 来添加."
        lines = [f"共 {len(monitors)} 个主播:"]
        for u, m in monitors.items():
            plus = "+字幕" if subtitles_on(u) else ""
            tag = "  [录制中]" if u in recorders else (f"  [自动录制{plus}]" if u in record_set else "")
            lines.append(f"@{u}  {m.status}{tag}")
        return "\n".join(lines)
    if action == "tag":
        tags = load_tags()
        parts = rest.split()
        if not parts:
            if not tags:
                return "还没设置标签. 上传时默认用主播用户名当标签. 设置: /tag 用户名 标签  (例如 /tag tom 汤姆)"
            return "上传时打的标签:\n" + "\n".join(f"@{u} -> #{t}" for u, t in sorted(tags.items())) + \
                "\n改: /tag 用户名 标签   删: /tag 用户名 -"
        names = extract_names(parts[0])
        if not names or VALID_NAME.fullmatch(names[0]) is None:
            return "格式: /tag 用户名 标签  (例如 /tag tom 汤姆)"
        u = names[0]
        if len(parts) < 2 or parts[1] in ("-", "删除"):
            if tags.pop(u, None) is None:
                return f"@{u} 本来就没设置标签"
            save_tags(tags)
            return f"已删除 @{u} 的标签, 以后上传用 #{re.sub(chr(92) + 'W', '_', u)}"
        t = parts[1].lstrip("#＃")
        if not t:
            return "标签不能是空的"
        tags[u] = t
        save_tags(tags)
        return f"好的: 以后自动上传的 @{u} 视频会打上 #{re.sub(chr(92) + 'W', '_', t)}"
    if action == "uploadhere":
        return (f"这条指令要发在群里: 先把我 (@{BOT_NAME or 'bot'}) 拉进你的群, 再到要放视频的那个话题里发\n"
                f"/uploadhere@{BOT_NAME or 'bot用户名'}")
    if action == "noupload":
        if UP_TARGET_FILE.exists():
            UP_TARGET_FILE.unlink()
            return "已关闭自动上传, 视频会留在电脑上. 想重新开启, 在群里的话题里再发一次 /uploadhere@" + (BOT_NAME or "bot用户名")
        return "自动上传本来就没开启."
    if action is None:
        return "没看懂这条消息.\n\n" + HELP
    names = extract_names(rest)
    if action == "sub" and not names:
        return subtitle_status()
    if action == "keep" and not names:
        return ("传完留在电脑上的主播: " + ", ".join("@" + u for u in sorted(keep_set)) if keep_set
                else "现在所有视频传完都会从电脑上删除.") + "\n设置: /keep 用户名   恢复删除: /nokeep 用户名"
    if not names:
        return f"请在后面写用户名, 例如: /{action} username"
    lines = []
    for n in names:
        if action == "add":
            lines.append(await add_streamer(n))
        elif action == "del":
            if n in monitors:
                del monitors[n]
                record_set.discard(n)
                save_targets()
                save_record_set()
                stopped = await end_recording(n)
                lines.append(f"已删除 @{n}" + (", 已录的内容正在整理, 完成后会通知你" if stopped else ""))
            else:
                lines.append(f"@{n} 本来就不在名单里")
        elif action == "rec":
            if n not in monitors:
                msg = await add_streamer(n)
                if n not in monitors:
                    lines.append(msg)
                    continue
                lines.append(msg)
            if n in record_set:
                lines.append(f"@{n} 已经开启了自动录制")
                continue
            record_set.add(n)
            save_record_set()
            await handle_result(*(await check(monitors[n])))   # 马上查一次, 在播就立刻开录
            if n in recorders:
                lines.append(f"已开启 @{n} 的自动录制. 他正在直播, 已开始录制")
            else:
                lines.append(f"已开启 @{n} 的自动录制, 下次开播时自动录")
        elif action in ("keep", "nokeep"):
            if VALID_NAME.fullmatch(n) is None:
                lines.append(f"无法识别「{n}」")
                continue
            (keep_set.add if action == "keep" else keep_set.discard)(n)
            _write_list(KEEP_FILE, sorted(keep_set))
            lines.append(f"@{n} 的视频以后传完" + ("会留在电脑上 (原片和字幕版)" if action == "keep" else "会从电脑上删除"))
        elif action == "nosub":
            nosub_set.add(n)
            _write_list(NOSUB_FILE, sorted(nosub_set))
            lines.append(f"@{n} 以后录完不自动加字幕")
        elif action == "sub":
            if SUB_RUN is None:
                lines.append("没找到「阿语字幕」程序, 没法自动加字幕")
                continue
            nosub_set.discard(n)
            _write_list(NOSUB_FILE, sorted(nosub_set))
            lines.append(f"@{n} 以后录完会自动加中文字幕" + ("" if n in record_set else " (他还没开启录制, 发 /rec " + n + " 开启)"))
        elif action == "norec":
            if n in record_set:
                record_set.discard(n)
                save_record_set()
                stopped = await end_recording(n)
                lines.append(f"已关闭 @{n} 的自动录制" + (", 已录的内容正在整理, 完成后会通知你" if stopped else ""))
            else:
                lines.append(f"@{n} 本来就没有开启自动录制")
    if action in ("add", "del"):
        lines.append(f"现在共 {len(monitors)} 个主播")
    return "\n".join(lines)


BOT_NAME = ""


async def run_uploader(*args: str, timeout: float = 180) -> tuple[bool, str]:
    proc = await asyncio.create_subprocess_exec(
        sys.executable, str(UPLOADER), *args, stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT, start_new_session=True)
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.TimeoutError:
        proc.kill()
        return False, "超时没有反应"
    lines = [x for x in out.decode("utf-8", "replace").splitlines() if x.strip()]
    return proc.returncode == 0, "\n".join(lines[-3:])


async def setup_upload_target(msg: dict) -> None:
    """用户在群里的某个话题发 /uploadhere@bot: 以后视频传到这里."""
    chat = msg.get("chat", {})
    if chat.get("type") not in ("group", "supergroup"):
        await send_tg("请在要放视频的群里 (那个话题里) 发这条指令.")
        return
    if not (os.getenv("TG_API_ID") and os.getenv("TG_API_HASH")):
        await send_tg("还缺 TG_API_ID / TG_API_HASH (在 my.telegram.org 申请, 写进 .env), 暂时不能自动上传.")
        return
    topic = msg.get("message_thread_id") if msg.get("is_topic_message") else 1
    target = {"chat": chat["id"], "topic": topic or 1, "title": chat.get("title", "")}
    tmp = UP_TARGET_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(target, ensure_ascii=False, indent=2), "utf-8")
    os.replace(tmp, UP_TARGET_FILE)
    ok, detail = await run_uploader("--test")
    if ok:
        log.info("自动上传位置: %s", target)
        await send_tg(f"设置好了: 以后做好的视频会自动传到「{target['title']}」的这个话题, "
                      "传完删除电脑上的视频. 那里应该已经收到一条测试消息.")
    else:
        UP_TARGET_FILE.unlink(missing_ok=True)
        await send_tg(f"设置没成功, 还不会自动上传:\n{detail}")


async def tg_loop() -> None:
    global BOT_NAME
    if not (TG_BOT_TOKEN and TG_CHAT_ID):
        log.warning("没有设置 TG_BOT_TOKEN / TG_CHAT_ID, Telegram 指令不可用")
        return
    offset = None
    async with httpx.AsyncClient(timeout=httpx.Timeout(70.0)) as c:
        try:
            BOT_NAME = (await c.get(f"{TG_API}/getMe")).json().get("result", {}).get("username", "")
        except Exception:
            pass
        try:   # 跳过启动前积压的旧消息
            r = await c.get(f"{TG_API}/getUpdates", params={"offset": -1, "timeout": 0})
            old = r.json().get("result", [])
            if old:
                offset = old[-1]["update_id"] + 1
        except Exception as e:
            log.warning("Telegram 初始化失败: %r", e)
        while True:
            try:
                params = {"timeout": 50, "allowed_updates": json.dumps(["message"])}
                if offset is not None:
                    params["offset"] = offset
                r = await c.get(f"{TG_API}/getUpdates", params=params)
                data = r.json()
                if data.get("ok") is not True:
                    log.warning("Telegram 指令接收失败: %s (如果提示 Conflict, 说明这个 bot "
                                "同时被别的程序在读消息)", data.get("description"))
                    await asyncio.sleep(15)
                    continue
                for upd in data.get("result", []):
                    offset = upd["update_id"] + 1
                    msg = upd.get("message") or {}
                    text = msg.get("text") or ""
                    if (text and str(msg.get("from", {}).get("id")) == str(TG_CHAT_ID)
                            and msg.get("chat", {}).get("type") != "private"
                            and re.match(r"/uploadhere(@\w+)?(\s|$)", text.strip(), re.I)):
                        log.info("Telegram 群里的指令: %s", text)
                        await setup_upload_target(msg)
                        continue
                    if str(msg.get("chat", {}).get("id")) == str(TG_CHAT_ID) and text:
                        log.info("Telegram 指令: %s", text)
                        try:
                            reply = await handle_command(text)
                        except Exception as e:
                            reply = f"处理指令时出错: {repr(e)}"
                        await send_tg(reply)
            except Exception as e:
                log.warning("Telegram 指令接收出错: %r", e)
                await asyncio.sleep(10)


# ----------------------------------------------------------------------------
async def main() -> None:
    for n in _read_list(TARGETS_FILE):
        monitors[n] = Monitor(n)
    record_set.update(u for u in _read_list(RECORD_FILE) if u in monitors)
    global sub_queue
    load_night()
    nosub_set.update(_read_list(NOSUB_FILE))
    keep_set.update(_read_list(KEEP_FILE))
    sub_queue = asyncio.Queue()
    left = [v for v in load_sub_pending() if Path(v).exists()]      # 上次没做完的字幕任务
    made = [Path(v) for v in left if sub_output(Path(v)).exists()]          # 其中字幕版已经做好, 只差上传的
    for v in left:
        if Path(v) not in made:
            sub_pending.append(v)
            sub_queue.put_nowait(v)
    save_sub_pending()
    global up_queue
    up_queue = asyncio.Queue()
    if upload_ready():
        for x in load_up_pending():                   # 上次没传完的
            if Path(x["file"]).exists():
                up_pending.append(x)
                up_queue.put_nowait(x)
        save_up_pending()
        for v in made:
            enqueue_upload(sub_output(v), [sub_output(v), v], up_caption(v, True))
        catch_up_uploads()
    loop = asyncio.get_running_loop()
    me = asyncio.current_task()
    for sig in (signal.SIGTERM, signal.SIGHUP):
        try:
            loop.add_signal_handler(sig, me.cancel)
        except (NotImplementedError, RuntimeError):
            pass
    log.info("Monitoring %d streamer(s): %s | 自动录制: %s | ffmpeg: %s | 自动字幕: %s",
             len(monitors), ", ".join("@" + u for u in monitors),
             ", ".join("@" + u for u in record_set) or "无", "有" if FFMPEG else "没有",
             SUB_RUN or "没找到阿语字幕程序")
    await send_tg(f"监控已启动, 正在盯 {len(monitors)} 个主播"
                  + (f", 其中 {len(record_set)} 个开启了自动录制" if record_set else "") + ".\n"
                  "发 /list 看名单, /add 用户名 添加, /del 用户名 删除, /rec 用户名 开启录制."
                  + ("\n做好的视频会自动传到 Telegram, 传完删除电脑上的视频" + (" (" + ", ".join("@" + u for u in sorted(keep_set)) + " 的留着)" if keep_set else "") + "." if upload_ready() else ""))
    asyncio.create_task(recover_leftovers())
    asyncio.create_task(night_watch())
    if SUB_RUN:
        asyncio.create_task(subtitle_worker())
    asyncio.create_task(upload_worker())        # 随时可能用 /uploadhere 开启上传
    try:
        await asyncio.gather(poll_loop(), tg_loop())
    finally:
        sp = sub_current.get("proc")            # 退出时停掉正在跑的字幕任务, 下次启动重新接着做
        if sp is not None and sp.returncode is None:
            try:
                os.killpg(sp.pid, signal.SIGTERM)
            except (ProcessLookupError, PermissionError):
                pass
        up = up_current.get("proc")             # 退出时停掉正在进行的上传, 下次启动重新传
        if up is not None and up.returncode is None:
            try:
                os.killpg(up.pid, signal.SIGTERM)
            except (ProcessLookupError, PermissionError):
                pass
        for rec in list(recorders.values()):    # 退出时让录制程序保存文件后结束
            if rec.proc.returncode is None:
                try:
                    rec.proc.send_signal(signal.SIGINT)
                except ProcessLookupError:
                    pass


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, asyncio.CancelledError):
        log.info("Stopped")
