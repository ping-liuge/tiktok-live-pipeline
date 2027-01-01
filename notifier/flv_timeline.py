"""录像转换前检查 FLV 的时间轴.

TikTok 的直播流有时会让时间戳突然往前跳几分钟, 而实际上没有漏掉内容. 直接转换的话, 空档会被填成
定格画面加静音. 这里把大跳压掉, 并顺便算出帧率和真实时长 (不解码画面, 很快).
"""
from __future__ import annotations

from dataclasses import dataclass

from flv_stitcher import _encode, _is_media, _read_tag, _timestamp

JUMP_MS = 5_000          # 往前跳超过这么多才算时间戳出错, 更短的是真实的网络卡顿, 保留
STEP_MS = 40             # 压掉之后, 前后两段之间留的间隔
VIDEO = 9


@dataclass
class Timeline:
    seconds: float = 0.0      # 压掉大跳之后的时长
    removed: float = 0.0      # 一共压掉多少秒
    jumps: int = 0
    backwards: int = 0        # 时间戳往回退的次数 (有的话不能直接复制画面)
    fps: float = 0.0          # 画面流畅时每秒几帧


def _tags(f):
    while True:
        here = f.tell()
        try:
            yield _read_tag(f)
        except (OSError, IndexError):       # 文件末尾, 或最后一个没写完的标签
            f.seek(here)
            return


def retime(src, out=None) -> Timeline:
    """读一遍 src. 给了 out (二进制文件) 就同时写出修好的 FLV."""
    t = Timeline()
    epochs: list[list[int]] = []            # 每次大跳开始新的一段: [这一段最新的原始时间, 要减掉多少]
    where: dict[int, int] = {}              # 音频/视频各自走到第几段
    last: dict[int, int] = {}
    newest = 0
    windows: dict[int, int] = {}
    with open(src, "rb", buffering=1 << 20) as f:
        head = f.read(13)
        if out is not None:
            out.write(head)
        for tag, body in _tags(f):
            track, raw = tag[0] & 0x1F, _timestamp(tag)
            if not _is_media(track, body):
                if out is not None:
                    out.write(_encode(tag, newest, body))
                continue
            if not epochs:
                epochs.append([raw, raw])
            i = where.get(track, 0)
            # 跟两条轨道里最新的时间比: 只有画面停住、声音还在走, 不算跳
            if raw - epochs[i][0] > JUMP_MS:
                # 另一条轨道可能已经先跳过去了: 跟它用同一段, 声音和画面才对得上
                j = next((k for k in range(i + 1, len(epochs)) if abs(raw - epochs[k][0]) < JUMP_MS), None)
                if j is None:
                    epochs.append([raw, raw - newest - STEP_MS])
                    j = len(epochs) - 1
                    t.jumps += 1
                    t.removed += (epochs[j][1] - epochs[j - 1][1]) / 1000
                i = j
            elif raw < last.get(track, raw):
                t.backwards += 1
            where[track], last[track] = i, raw
            epochs[i][0] = max(epochs[i][0], raw)
            ts = max(0, raw - epochs[i][1])
            newest = max(newest, ts)
            if track == VIDEO:
                windows[ts // 5000] = windows.get(ts // 5000, 0) + 1
            if out is not None:
                out.write(_encode(tag, ts, body))
    t.seconds = newest / 1000
    full = sorted(n / 5 for w, n in windows.items() if w < newest // 5000) or [n * 1000 / max(newest, 1) for n in windows.values()]
    if full:
        t.fps = full[int(len(full) * 0.9) if len(full) > 1 else 0]
    return t
