"""
TikTok Live Notifier + Telegram 名单管理 + 自动录制
- 每 60 秒检查 targets.json 里的主播, 开播时推送到 Telegram
- 在 Telegram 里给 bot 发指令即可增删主播, 不用改代码, 不用重启:
    /add 用户名    /del 用户名    /list
- 对开启了录制的主播, 开播时自动录制到 recordings 文件夹 (断流自动续录, 结束后合并成一个 mp4):
    /rec 用户名    /norec 用户名
- 录完自动交给「阿语字幕」生成中文字幕版 (*_注音.mp4), 一次处理一个:
    /sub 查看字幕进度   /nosub 用户名 不加字幕   /sub 用户名 恢复
"""
from __future__ import annotations

import asyncio
import collections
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
NOSUB_FILE = HERE / "nosub.json"
SUB_QUEUE_FILE = HERE / "subtitle_queue.json"
SUB_HINT = os.getenv("SUBTITLE_HINT", "TikTok 直播, 主播在和观众聊天")
SUB_RUN = next((p for p in (os.getenv("SUBTITLE_RUN", ""),
                            str(Path.home() / "Library/Application Support/SubtitleTool/run.sh"),
                            str(HERE.parent / "阿语字幕程序" / "run.sh"),
                            str(HERE.parent / "subtitles" / "run.sh"))
                if p and Path(p).is_file()), None)

logging.basicConfig(level=logging.INFO, format="%(asctime)s  %(levelname)-7s  %(message)s",
                    datefmt="%Y-%m-%d %H:%M:%S")
log = logging.getLogger("tt-notifier")
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("TikTokLive").setLevel(logging.WARNING)

HELP = ("管理主播的指令:\n"
        "添加:  /add 用户名\n"
        "删除:  /del 用户名\n"
        "名单:  /list\n"
        "开启自动录制:  /rec 用户名\n"
        "关闭自动录制:  /norec 用户名\n"
        "字幕进度:  /sub\n"
        "某人录完不加字幕:  /nosub 用户名  (恢复: /sub 用户名)\n"
        "也可以直接发 +用户名 或 -用户名; 一次可写多个, 用空格隔开; "
        "发 tiktok.com/@用户名 的主页链接也行.")

CMDS = [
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


class Recording:
    def __init__(self, username: str, proc, base: Path) -> None:
        self.username = username
        self.proc = proc
        self.base = base
        self.started = time.time()
        self.tail: collections.deque[str] = collections.deque(maxlen=8)
        self.stopped_by_user = False
        self.stalled = False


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


sessions: dict[str, Session] = {}


def raw_files(base: Path) -> list[Path]:
    return sorted(p for p in REC_DIR.glob(base.name + ".raw.*") if p.is_file())


def recorder_command(u: str, base: Path) -> list[str]:
    cmd = [sys.executable, "-m", "yt_dlp", "--no-part", "--no-progress", "--newline",
           "--hls-use-mpegts", "-f", "best[ext=flv]/best",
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
    proc = await asyncio.create_subprocess_exec(
        *recorder_command(u, base), stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    rec = Recording(u, proc, base)
    recorders[u] = rec
    if shutil.which("caffeinate"):           # macOS: 录制期间不让电脑睡眠
        try:
            await asyncio.create_subprocess_exec("caffeinate", "-i", "-w", str(proc.pid))
        except Exception:
            pass
    log.info("[@%s] 开始录制 -> %s", u, base.name)
    asyncio.create_task(watchdog(rec))
    asyncio.create_task(watch_recording(rec, sess))


async def watchdog(rec: Recording) -> None:
    """片段文件一段时间不再变大, 说明连接挂住了 (主播掉线重连后旧连接不再有画面), 主动断开重连."""
    step = max(1, STALL_SECONDS // 4)
    last, quiet = 0, 0
    while rec.proc.returncode is None:
        await asyncio.sleep(step)
        if rec.proc.returncode is not None:
            return
        size = sum(p.stat().st_size for p in raw_files(rec.base))
        quiet = quiet + step if size - last < 32_000 else 0
        last = size
        if quiet >= STALL_SECONDS:
            log.warning("[@%s] 已 %d 秒收不到新画面, 断开重连", rec.username, quiet)
            rec.stalled = True
            await terminate(rec.proc)
            return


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
    async for raw in rec.proc.stdout:
        line = raw.decode("utf-8", "replace").strip()
        if line:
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
    stopped = rec.stopped_by_user or sess.stopped_by_user
    mon = monitors.get(u)
    want_more = (u in record_set and not stopped and mon is not None and mon.status == "直播中")

    if files and want_more:                  # 断流或断线, 但直播还在: 马上接着录
        log.info("[@%s] 录制片段结束 (%s), 3 秒后接着录", u,
                 "断流" if rec.stalled else f"exit {code}")
        await asyncio.sleep(3)
        if sessions.get(u) is sess:
            await start_recording(u)
        return

    if not files and not sess.parts and not stopped:   # 一点都没录到
        if sessions.get(u) is sess:
            del sessions[u]
        if any("not currently live" in t for t in rec.tail):
            rec_retry_at[u] = time.time() + 120       # 其实已经下播, 不算故障
            return
        rec_retry_at[u] = time.time() + REC_RETRY_AFTER
        log.warning("[@%s] 录制失败 (exit %s): %s", u, code, " | ".join(rec.tail))
        if u not in rec_warned:
            rec_warned.add(u)
            detail = "\n".join(list(rec.tail)[-3:])[:600]
            await send_tg(f"@{u} 录制没能开始, 10 分钟后会再试.\n{detail}")
        return

    if not stopped and not files:            # 续录失败 (通常是已经下播), 稍后再允许重试
        rec_retry_at[u] = time.time() + 120
    await finalize(u, sess)


async def run_ffmpeg(args: list[str]) -> tuple[int, str]:
    p = await asyncio.create_subprocess_exec(
        FFMPEG, "-y", "-hide_banner", "-nostdin", *args,
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
    _, err = await p.communicate()
    return p.returncode, err.decode("utf-8", "replace")


async def probe(path: Path) -> dict:
    _, err = await run_ffmpeg(["-i", str(path)])
    info = {"w": 0, "h": 0, "fps": 0.0, "audio": "Audio:" in err, "video": "Video:" in err, "dur": 0.0}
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


async def merge_parts(parts: list[Path], final: Path) -> float:
    """把片段转成统一分辨率的 H.264/AAC 并合并. 成功返回时长(秒), 失败返回 0."""
    if not FFMPEG:
        return 0.0
    infos = [await probe(p) for p in parts]
    pairs = [(p, i) for p, i in zip(parts, infos) if i["video"]]
    if not pairs:
        return 0.0
    first = next((i for _, i in pairs if i["w"] and i["h"]), {"w": 720, "h": 1280})
    portrait = first["w"] <= first["h"]
    big = max(first["w"], first["h"]) > 1280
    W, H = ((1080, 1920) if big else (720, 1280)) if portrait else ((1920, 1080) if big else (1280, 720))
    fps = round(first.get("fps") or 30)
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
            for enc in (["-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-pix_fmt", "yuv420p"],
                        ["-c:v", "h264_videotoolbox", "-b:v", "3M", "-pix_fmt", "yuv420p"]):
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


async def finalize(u: str, sess: Session, recovered: bool = False) -> None:
    if sessions.get(u) is sess:
        del sessions[u]
    parts = [p for p in sess.parts if p.exists()]
    if not parts:
        if sess.stopped_by_user:
            await send_tg(f"@{u} 的录制已停止 (还没录到内容)")
        return
    final = REC_DIR / f"{u}_{sess.stamp}.mp4"
    log.info("[@%s] 整理录制: %d 个片段 -> %s", u, len(parts), final.name)
    secs = await merge_parts(parts, final)
    head = "整理了上次没处理完的录制: " if recovered else ""
    if secs <= 0:
        names = ", ".join(p.name for p in parts)
        await send_tg(f"{head}@{u} 录制结束, 但转换合并失败. 原始片段保留在 recordings 文件夹, "
                      f"可以用 VLC 或 IINA 播放: {names}")
        return
    for p in parts:
        p.unlink(missing_ok=True)
    size = final.stat().st_size
    how = "已按你的指令停止录制" if sess.stopped_by_user else "直播录制完成"
    dur = "不到 1 分钟" if secs < 60 else f"约 {secs / 60:.0f} 分钟"
    extra = (f"\n中途断流 {len(parts) - 1} 次, 已自动续录并合并成一个文件"
             f" (断流期间的画面没有录到)") if len(parts) > 1 else ""
    log.info("[@%s] 录制完成 -> %s (%s)", u, final.name, fmt_size(size))
    nxt = "\n接下来自动生成中文字幕, 完成后通知你" if subtitles_on(u) else ""
    await send_tg(f"{head}@{u} {how}\n视频时长{dur}, 大小 {fmt_size(size)}{extra}\n"
                  f"文件: recordings/{final.name}{nxt}")
    if subtitles_on(u):
        enqueue_subtitle(final)


async def recover_leftovers() -> None:
    """上次程序退出时没整理完的原始片段, 启动时补做."""
    if not REC_DIR.exists():
        return
    groups: dict[str, list[Path]] = {}
    for p in REC_DIR.glob("*.raw.*"):
        if time.time() - p.stat().st_mtime < 120:      # 可能还在写入
            continue
        key = re.sub(r"(_part\d+)?\.raw\..*$", "", p.name)
        groups.setdefault(key, []).append(p)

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
        await finalize(u, sess, recovered=True)


# ----------------------------------------------------------------------------
# 自动字幕: 录完的视频交给「阿语字幕」的 run.sh, 跟手动拖进 App 效果一样
# ----------------------------------------------------------------------------
nosub_set: set[str] = set()
sub_pending: list[str] = []                 # 等待/正在加字幕的视频 (存盘, 重启后接着做)
sub_current: dict = {}                      # 正在处理的那一个
sub_queue: asyncio.Queue | None = None


def sub_output(video: Path) -> Path:
    return video.with_name(video.stem + "_注音.mp4")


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
    if not video.exists() or sub_output(video).exists():
        return
    name = video.name
    start = time.time()
    log.info("开始生成中文字幕: %s", name)
    logdir = video.parent / "字幕文件" / "数据"
    logdir.mkdir(parents=True, exist_ok=True)
    tail: collections.deque[str] = collections.deque(maxlen=6)
    with open(logdir / f"{video.stem}_自动字幕.log", "w", encoding="utf-8") as logf:
        proc = await asyncio.create_subprocess_exec(
            "bash", SUB_RUN, "--hint", SUB_HINT, v,
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT, start_new_session=True)
        sub_current.update(name=name, start=start, proc=proc)
        async for raw in proc.stdout:
            line = raw.decode("utf-8", "replace").rstrip()
            logf.write(line + "\n")
            for part in line.split("\r"):
                if part.strip():
                    tail.append(part.strip()[:200])
        code = await proc.wait()
    minutes = (time.time() - start) / 60
    out = sub_output(video)
    if code == 0 and out.exists():
        log.info("中文字幕完成: %s (%.0f 分钟)", out.name, minutes)
        await send_tg(f"中文字幕版已生成 (用时约 {max(1, round(minutes))} 分钟)\n"
                      f"文件: recordings/{out.name}")
    else:
        log.warning("中文字幕失败 (exit %s): %s", code, " | ".join(tail))
        detail = "\n".join(list(tail)[-3:])
        await send_tg(f"{name} 自动加字幕没有完成. 可以稍后把它拖进「阿语字幕」App 再试一次.\n{detail}")


async def subtitle_worker() -> None:
    while True:
        v = await sub_queue.get()
        try:
            await process_subtitle(v)
        except asyncio.CancelledError:
            raise                      # 程序退出: 留在队列文件里, 下次启动接着做
        except Exception as e:
            log.warning("自动字幕出错: %r", e)
        sub_current.clear()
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
    if not lines:
        lines.append("目前没有要加字幕的视频.")
    if nosub_set:
        lines.append("录完不加字幕的主播: " + ", ".join("@" + u for u in sorted(nosub_set)))
    return "\n".join(lines)


# ----------------------------------------------------------------------------
# 开播检测
# ----------------------------------------------------------------------------
async def check(mon: Monitor):
    try:
        return mon, await mon.client.is_live(), None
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
        results = await asyncio.gather(*(check(m) for m in list(monitors.values())))
        for mon, is_live, err in results:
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
    if action == "list":
        if not monitors:
            return "名单是空的. 发 /add 用户名 来添加."
        lines = [f"共 {len(monitors)} 个主播:"]
        for u, m in monitors.items():
            plus = "+字幕" if subtitles_on(u) else ""
            tag = "  [录制中]" if u in recorders else (f"  [自动录制{plus}]" if u in record_set else "")
            lines.append(f"@{u}  {m.status}{tag}")
        return "\n".join(lines)
    if action is None:
        return "没看懂这条消息.\n\n" + HELP
    names = extract_names(rest)
    if action == "sub" and not names:
        return subtitle_status()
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


async def tg_loop() -> None:
    if not (TG_BOT_TOKEN and TG_CHAT_ID):
        log.warning("没有设置 TG_BOT_TOKEN / TG_CHAT_ID, Telegram 指令不可用")
        return
    offset = None
    async with httpx.AsyncClient(timeout=httpx.Timeout(70.0)) as c:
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
    nosub_set.update(_read_list(NOSUB_FILE))
    sub_queue = asyncio.Queue()
    for v in _read_list(SUB_QUEUE_FILE):              # 上次没做完的字幕任务
        if Path(v).exists() and not sub_output(Path(v)).exists():
            sub_pending.append(v)
            sub_queue.put_nowait(v)
    save_sub_pending()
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
                  "发 /list 看名单, /add 用户名 添加, /del 用户名 删除, /rec 用户名 开启录制.")
    asyncio.create_task(recover_leftovers())
    if SUB_RUN:
        asyncio.create_task(subtitle_worker())
    try:
        await asyncio.gather(poll_loop(), tg_loop())
    finally:
        sp = sub_current.get("proc")            # 退出时停掉正在跑的字幕任务, 下次启动重新接着做
        if sp is not None and sp.returncode is None:
            try:
                os.killpg(sp.pid, signal.SIGTERM)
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
