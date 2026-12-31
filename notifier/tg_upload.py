#!/usr/bin/env python3
"""用 Telegram 机器人 (bot) 的身份, 把录好的视频传到你群里的某个话题。
单个文件最大 2 GB (bot 走 MTProto 协议上传, 不受网页接口 50 MB 的限制), 超过就自动切成几段。
不需要登录你的个人账号。

  tg_upload.py 视频 [--caption 文字]   上传一个视频; 成功时退出码为 0
  tg_upload.py --test                  往设置好的话题发一条测试消息

需要: .env 里的 TG_BOT_TOKEN, TG_API_ID, TG_API_HASH (后两个在 my.telegram.org 申请);
      upload_target.json (在群里那个话题发 /uploadhere@bot名 自动生成)。
"""
from __future__ import annotations

import asyncio
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ENV = HERE / ".env"
SESSION = HERE / "tg_bot"                         # bot 的登录信息, Telethon 存成 tg_bot.session
TARGET = HERE / "upload_target.json"
LIMIT = int(os.getenv("TG_UP_LIMIT", "1900000000"))  # Telegram 单个文件上限 2 GB, 留余量


# ---------------------------------------------------------------- .env
def read_env() -> dict[str, str]:
    env = {}
    if ENV.exists():
        for line in ENV.read_text("utf-8").splitlines():
            m = re.match(r"\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*['\"]?([^'\"]*)['\"]?\s*$", line)
            if m:
                env[m.group(1)] = m.group(2)
    return env


def set_env(**kv: str) -> None:
    lines = ENV.read_text("utf-8").splitlines() if ENV.exists() else []
    for k, v in kv.items():
        for i, line in enumerate(lines):
            if re.match(rf"\s*(?:export\s+)?{k}\s*=", line):
                lines[i] = f"{k}={v}"
                break
        else:
            lines.append(f"{k}={v}")
    tmp = ENV.with_name(".env.tmp")
    tmp.write_text("\n".join(lines) + "\n", "utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, ENV)


# ---------------------------------------------------------------- ffmpeg
def ffmpeg() -> str:
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return shutil.which("ffmpeg") or "ffmpeg"


def probe(path: Path) -> tuple[float, int, int]:
    """时长(秒), 宽, 高"""
    r = subprocess.run([ffmpeg(), "-hide_banner", "-i", str(path)], capture_output=True, text=True)
    d = re.search(r"Duration: (\d+):(\d+):(\d+(?:\.\d+)?)", r.stderr)
    v = re.search(r"Video:.*?(\d{2,5})x(\d{2,5})", r.stderr)
    dur = int(d.group(1)) * 3600 + int(d.group(2)) * 60 + float(d.group(3)) if d else 0.0
    return dur, (int(v.group(1)) if v else 0), (int(v.group(2)) if v else 0)


def make_thumb(path: Path, out: Path, dur: float) -> Path | None:
    at = "1" if dur > 2 else "0"
    subprocess.run([ffmpeg(), "-v", "error", "-y", "-ss", at, "-i", str(path), "-frames:v", "1",
                    "-vf", "scale='if(gt(iw,ih),320,-2)':'if(gt(iw,ih),-2,320)'", "-q:v", "5", str(out)],
                   capture_output=True)
    return out if out.exists() and out.stat().st_size > 0 else None


def split(path: Path, dur: float, tmp: Path) -> list[Path]:
    """超过 2 GB 就按时长切成几段 (不重新编码, 很快)"""
    size = path.stat().st_size
    if size <= LIMIT:
        return [path]
    n = math.ceil(size / (LIMIT * 0.9))
    for _ in range(6):
        for old in tmp.glob("part_*.mp4"):
            old.unlink()
        seg = dur / n + 1
        subprocess.run([ffmpeg(), "-v", "error", "-y", "-i", str(path), "-map", "0", "-c", "copy",
                        "-f", "segment", "-segment_time", f"{seg:.0f}", "-reset_timestamps", "1",
                        "-segment_format_options", "movflags=+faststart", str(tmp / "part_%02d.mp4")],
                       check=True)
        parts = sorted(tmp.glob("part_*.mp4"))
        if parts and all(p.stat().st_size <= LIMIT for p in parts):
            return parts
        n += 1
    raise SystemExit("视频太大, 切段失败")


# ---------------------------------------------------------------- Telegram (bot 身份)
async def connect(env: dict[str, str]):
    from telethon import TelegramClient, errors
    try:
        api_id, api_hash = int(env["TG_API_ID"]), env["TG_API_HASH"]
    except (KeyError, ValueError):
        raise SystemExit("缺少 TG_API_ID / TG_API_HASH: 在 my.telegram.org 申请后写进 .env")
    token = env.get("TG_BOT_TOKEN") or os.getenv("TG_BOT_TOKEN", "")
    if not token:
        raise SystemExit("缺少 TG_BOT_TOKEN")
    for attempt in (1, 2):
        client = TelegramClient(str(SESSION), api_id, api_hash, flood_sleep_threshold=300)
        try:
            await client.start(bot_token=token)
            for f in HERE.glob("tg_bot.session*"):
                os.chmod(f, 0o600)
            return client
        except errors.RPCError as e:             # 换过 token 等: 旧的登录信息作废, 删掉重来一次
            await client.disconnect()
            for f in HERE.glob("tg_bot.session*"):
                f.unlink()
            if attempt == 2:
                raise SystemExit(f"bot 登录失败: {e}")


async def target(client):
    try:
        t = json.loads(TARGET.read_text("utf-8"))
        chat, topic = int(t["chat"]), int(t.get("topic") or 1)
    except (OSError, ValueError, KeyError):
        raise SystemExit("还没设置上传到哪里: 在群里那个话题发 /uploadhere@bot名")
    try:
        entity = await client.get_input_entity(chat)
    except ValueError:
        raise SystemExit("bot 找不到那个群: 请确认已经把 bot 拉进群")
    return entity, (None if topic == 1 else topic)   # 1 = General 话题, 不用指定


async def upload(path: Path, caption: str) -> None:
    from telethon import types
    client = await connect(read_env())
    try:
        entity, topic = await target(client)
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            dur, _, _ = probe(path)
            parts = split(path, dur, tmp)
            for i, part in enumerate(parts, 1):
                pdur, w, h = probe(part)
                cap = caption + (f"\n第 {i}/{len(parts)} 段" if len(parts) > 1 else "") \
                    + (f"\n时长约 {max(1, round(pdur / 60))} 分钟" if pdur else "")
                thumb = make_thumb(part, tmp / f"thumb_{i}.jpg", pdur)
                shown = [-1]

                def progress(done: int, total: int, i=i) -> None:
                    pct = int(done * 100 / max(total, 1)) // 10 * 10
                    if pct != shown[0]:
                        shown[0] = pct
                        print(f"上传 {i}/{len(parts)}: {pct}%", flush=True)

                for attempt in range(3):
                    try:
                        await client.send_file(
                            entity, str(part), caption=cap, reply_to=topic, thumb=thumb,
                            supports_streaming=True, progress_callback=progress,
                            attributes=[types.DocumentAttributeVideo(
                                duration=pdur, w=w, h=h, supports_streaming=True)])
                        break
                    except (ConnectionError, OSError, asyncio.TimeoutError) as e:
                        if attempt == 2:
                            raise
                        print(f"网络出错, 30 秒后重试: {e!r}", flush=True)
                        await asyncio.sleep(30)
                        if not client.is_connected():
                            await client.connect()
        print("上传完成", flush=True)
    finally:
        await client.disconnect()


async def test() -> None:
    client = await connect(read_env())
    try:
        entity, topic = await target(client)
        await client.send_message(entity, "[自动上传] 测试: 以后录好的直播视频会自动传到这里。", reply_to=topic)
        print("测试消息已发出")
    finally:
        await client.disconnect()


def main() -> None:
    args = sys.argv[1:]
    if args[:1] == ["--test"]:
        asyncio.run(test())
        return
    if not args or args[0].startswith("-"):
        sys.exit(__doc__)
    path = Path(args[0]).expanduser().resolve()
    caption = args[args.index("--caption") + 1] if "--caption" in args else path.stem
    if not path.is_file():
        sys.exit(f"找不到文件: {path}")
    asyncio.run(upload(path, caption))


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(130)
