#!/usr/bin/env python3
"""直连下载 TikTok 直播的 FLV 流 (yt-dlp 拿不到地址时的备用办法). 除证书清单 certifi 外只用 Python 自带的库.

  flv_fetch.py 地址 输出文件.flv

直播结束 (服务器关闭连接) 时退出码 0; 连不上或中途出错退出码 1; 收到中断信号时保存后退出.
"""
import signal
import ssl
import sys
import time
import urllib.error
import urllib.request

UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")
stop = False


def tls_context() -> ssl.SSLContext:
    """python.org 装的 Mac 版 Python 不读系统钥匙串, 默认没有证书清单 (CERTIFICATE_VERIFY_FAILED).
    所以额外加载 certifi 的证书清单 (运行环境里本来就有, httpx 依赖它)."""
    ctx = ssl.create_default_context()
    try:
        import certifi
        ctx.load_verify_locations(cafile=certifi.where())
    except (ImportError, OSError, ssl.SSLError):
        pass
    return ctx


def on_signal(*_):
    global stop
    stop = True


def main() -> int:
    if len(sys.argv) < 3 or not sys.argv[1].startswith("http"):
        print("ERROR: 没有拿到直播地址", flush=True)
        return 1
    url, out = sys.argv[1], sys.argv[2]
    signal.signal(signal.SIGINT, on_signal)
    signal.signal(signal.SIGTERM, on_signal)
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Referer": "https://www.tiktok.com/"})
    try:
        resp = urllib.request.urlopen(req, timeout=30, context=tls_context())  # 30 秒收不到数据就算断了
    except (urllib.error.URLError, OSError) as e:
        print(f"ERROR: 连不上直播地址: {e}", flush=True)
        return 1
    print(f"[direct] 已连上 (HTTP {resp.status}), 开始保存", flush=True)
    total, last_note = 0, time.time()
    try:
        with open(out, "wb") as f:
            while not stop:
                chunk = resp.read(256 * 1024)
                if not chunk:
                    print(f"[direct] 服务器结束了直播流, 共 {total / 1e6:.1f} MB", flush=True)
                    return 0
                f.write(chunk)
                total += len(chunk)
                if time.time() - last_note > 300:
                    f.flush()
                    print(f"[direct] 已保存 {total / 1e6:.0f} MB", flush=True)
                    last_note = time.time()
    except (OSError, urllib.error.URLError) as e:
        print(f"ERROR: 直播流中断: {e} (已保存 {total / 1e6:.1f} MB)", flush=True)
        return 1
    print(f"[direct] 收到停止信号, 已保存 {total / 1e6:.1f} MB", flush=True)
    return 1


if __name__ == "__main__":
    sys.exit(main())
