#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
softpedia_rss_downloader.py
===========================
下载受 Cloudflare Turnstile / managed challenge 保护的文件。

实测结论（本模块设计依据）：
- 目标 https://www.softpedia.com/rss/12.xml?_free 被 Cloudflare managed challenge
  (cf-mitigated: challenge, chl_page/v1 orchestrate + Turnstile) 保护。
- requests / cloudscraper / curl_cffi(多浏览器指纹) 全部返回 403 —— 纯 HTTP 库无法执行
  Turnstile JS，必须真实 Chrome 执行 JS 拿到 cf_clearance。
- 因此主方案使用 nodriver：专门为绕过 Cloudflare Turnstile 设计的库，隐藏自动化
  指纹、直接驱动本机真实 Chrome，成功率高、依赖少(pip 一行安装)。

⚠️ 2026-08-30 修复要点（上一版"假成功" bug）：
- 旧版用 document.title 是否含英文 "just a moment" 判断 challenge 是否通过，
  但 Softpedia 的 challenge 页是**本地化中文标题"请稍候…"**，导致判断立即误判为
  "已通过"，于是立刻 fetch 拿到 challenge HTML(200) 并当成成功保存 → 下载到的是
  Cloudflare 拦截页而非 RSS。
- 新方案**不再依赖 title/语言**，改用内容本身判定：同源 fetch 后检查
  content-type 是否含 xml，或正文是否以 <?xml / <rss / <feed 开头；只有真正
  拿到 RSS 才保存，并额外用 xml 解析器做合法性校验。否则持续轮询等待 Turnstile
  真正解出（最多 timeout 秒），超时则明确报错，绝不保存垃圾。

依赖：
    pip install nodriver          # 主方案
    pip install curl_cffi         # 轻量降级(对本站无效，但对非 Turnstile 站点有用)
    pip install cloudscraper      # 备用降级
环境要求(主方案)：
    本机已安装 Google Chrome 或 Chromium；建议普通住宅/办公 IP(数据中心 IP 易被 CF
    拦截 Turnstile)；Linux 无显示器时用 headless=False 需配 xvfb，或改 headless=True。
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import warnings
import xml.dom.minidom as minidom
from typing import Optional, Tuple

# 抑制 Windows + Python3.11 asyncio 子进程在解释器退出时的 ResourceWarning 噪声
warnings.simplefilter("ignore", ResourceWarning)


# 抑制 Windows + Python3.11 asyncio 子进程/管道 transport 在解释器退出时的良性噪声：
#   "Exception ignored in: <function BaseSubprocessTransport.__del__>"
#   -> ValueError: I/O operation on closed pipe
# 该异常发生在 nodriver 关闭 Chrome 子进程后、事件循环销毁阶段，纯属退出期 GC 噪声，
# 不影响已下载的 12.xml，故在 sys.unraisablehook 中按需吞掉（其余异常仍正常上报）。
def _silence_unraisable(unraisable) -> None:
    exc = unraisable.exc_value
    if isinstance(exc, ValueError) and "closed pipe" in str(exc):
        return
    sys.__unraisablehook__(unraisable)


sys.unraisablehook = _silence_unraisable

DEFAULT_URL = "https://www.softpedia.com/rss/12.xml?_free"
DEFAULT_OUT = "12.xml"


# ---------------------------------------------------------------------------
# 内容判定辅助
# ---------------------------------------------------------------------------
def _looks_like_feed(status: int, content_type: str, text: str) -> bool:
    """判断取回的内容是否为真实 RSS/XML，而非 Cloudflare challenge 页。

    判定依据（与语言无关，避免旧版"请稍候…"误判）：
      - HTTP 200 且 content-type 含 'xml'
      - 或正文去空白后以 '<?xml' / '<rss' / '<feed' 开头
    """
    if status != 200 or not text:
        return False
    ctl = (content_type or "").lower()
    if "xml" in ctl:
        return True
    t = text.lstrip()
    return (
        t.startswith("<?xml")
        or t.startswith("<rss")
        or t.startswith("<feed")
    )


def _save_xml(out_path: str, text: str, url: str) -> None:
    """保存前做 XML 合法性校验，避免把 challenge 页当成功落盘。"""
    try:
        minidom.parseString(text)
    except Exception as e:  # 非合法 XML → 明确报错，不让"假成功"发生
        raise RuntimeError(
            f"取回的内容不是合法 XML(疑似仍是 Cloudflare 拦截页): {e}\n"
            f"  head={text[:200]!r}\n"
            f"  url={url}"
        )
    with open(out_path, "w", encoding="utf-8") as f:
        f.write(text)


# ---------------------------------------------------------------------------
# 主方案：nodriver —— 驱动真实 Chrome 绕过 Cloudflare Turnstile
# ---------------------------------------------------------------------------
async def download_via_cloudflare(
    url: str,
    out_path: str,
    *,
    headless: bool = False,
    timeout: float = 90.0,
    poll_interval: float = 1.0,
) -> str:
    """
    用 nodriver 启动真实 Chrome 访问 url，在页面内用同源 fetch 反复探测，
    直到 Cloudflare challenge 真正解出、取回真实 RSS/XML 才保存。

    关键修复：
      - 以"内容是否为 RSS/XML"作为唯一成功判据（与 Challenge 页标题语言无关）。
      - 持续轮询等待 Turnstile 解出（最多 timeout 秒），给 CF 足够时间完成校验，
        而不是像旧版那样立刻 fetch 拿到拦截页。

    参数:
        url: 目标下载链接
        out_path: 本地保存路径
        headless: 是否无头。False(默认)成功率更高——Turnstile 对 headless 检测较严；
                  Linux 无显示器需配 xvfb(run: xvfb-run python3 xxx.py)。
        timeout: 等待 challenge 通过的最长秒数
        poll_interval: 轮询间隔秒数

    返回: 保存的文件路径

    抛出: RuntimeError(challenge 未通过 / 取到的不是合法 XML)
    依赖: 本机已安装 Chrome/Chromium; pip install nodriver
    """
    import nodriver

    # 额外反检测参数：关闭 AutomationControlled 特征、固定英文界面便于调试
    browser_args = [
        "--disable-blink-features=AutomationControlled",
        "--lang=en-US",
    ]
    browser = await nodriver.start(headless=headless, browser_args=browser_args)
    try:
        tab = await browser.get(url)

        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        last_status = None
        last_ct = ""

        while loop.time() < deadline:
            # 在页面内用同源 fetch 重新请求原始 URL（带 cookie，含 cf_clearance）
            js = (
                "(async () => {"
                "  try {"
                f"    const r = await fetch({url!r}, {{credentials: 'include'}});"
                "    const ct = (r.headers && r.headers.get) "
                "? (r.headers.get('content-type') || '') : '';"
                "    const text = await r.text();"
                "    return JSON.stringify({ok: true, status: r.status, "
                "ct: ct, len: text.length, text: text});"
                "  } catch (e) {"
                "    return JSON.stringify({ok: false, status: 0, "
                "ct: '', len: 0, text: '', err: String(e)});"
                "  }"
                "})()"
            )
            try:
                raw = await tab.evaluate(js, await_promise=True, return_by_value=True)
            except Exception:
                # 页面正在 reload / 导航中，evaluate 可能短暂失败，下一轮再试
                raw = None
            if isinstance(raw, tuple):  # 部分 nodriver 版本返回 (value, exc)
                raw = raw[0]
            data = json.loads(raw) if isinstance(raw, str) else (raw or {})

            status = int(data.get("status", 0) or 0)
            ct = data.get("ct", "") or ""
            text = data.get("text", "") or ""
            last_status, last_ct = status, ct

            if _looks_like_feed(status, ct, text):
                _save_xml(out_path, text, url)
                return os.path.abspath(out_path)

            await asyncio.sleep(poll_interval)

        raise RuntimeError(
            f"Cloudflare challenge 未在 {timeout}s 内通过，未能取得真实 RSS。"
            f"(最近一次 fetch: status={last_status}, content-type={last_ct!r})\n"
            "可能原因：本机为数据中心 IP(被 CF 拦截 Turnstile) / WebGPU 不可用 / "
            "Chrome 被检测为自动化。建议：换普通住宅网络、headless=False、确认 Chrome "
            "版本较新、Linux 下用 xvfb-run 启动。"
        )

    finally:
        try:
            await browser.stop()
        except Exception:
            pass


def download(url: str, out_path: str, **kwargs) -> str:
    """同步封装：方便直接调用。"""
    return asyncio.run(download_via_cloudflare(url, out_path, **kwargs))


# ---------------------------------------------------------------------------
# 轻量降级：curl_cffi / cloudscraper / requests
# 对本站(因 Turnstile)无效，但保留用于非 Turnstile 站点或快速探测。
# ---------------------------------------------------------------------------
def lightweight_attempt(url: str, timeout: float = 20.0) -> Tuple[int, str]:
    """
    用 curl_cffi 模拟 Chrome TLS 指纹直接请求。返回 (status, body)。
    对 Cloudflare Turnstile 站点会返回 403(仅用于探测/对比)。
    """
    try:
        from curl_cffi import requests as cffi_req
    except ImportError:
        try:
            import cloudscraper
            s = cloudscraper.create_scraper()
            r = s.get(url, timeout=timeout)
            return r.status_code, r.text
        except Exception as e:
            return -1, f"cloudscraper error: {e}"

    last = None
    for impersonate in ("chrome124", "chrome120", "chrome116", "chrome110"):
        try:
            r = cffi_req.get(url, impersonate=impersonate, timeout=timeout)
            last = (r.status_code, r.text)
            if r.status_code == 200:
                return last
        except Exception as e:
            last = (-1, f"{impersonate} error: {e}")
    return last or (-1, "no attempt")


# ---------------------------------------------------------------------------
# 自检入口
# ---------------------------------------------------------------------------
def _selfcheck(url: str, out_path: str) -> int:
    """运行能力边界自检：轻量探测(沙箱可跑) + nodriver 主路径(需本机 Chrome)。"""
    print(f"[selfcheck] target = {url}")
    print(f"[selfcheck] output = {os.path.abspath(out_path)}")

    # ---- 轻量探测：沙箱内可执行，验证代码逻辑与网络可达 ----
    print("\n[1/2] lightweight attempt (curl_cffi/cloudscraper) ...")
    status, body = lightweight_attempt(url)
    head = (body or "")[:160].replace("\n", " ")
    print(f"      -> status={status}, len={len(body or '')}")
    print(f"      -> head={head!r}")
    is_cf = "just a moment" in (body or "").lower() or status == 403
    if is_cf:
        print("      => 命中 Cloudflare Turnstile/managed challenge，纯 HTTP 库无法绕过(符合预期)。")
    elif status == 200 and _looks_like_feed(status, "", body):
        _save_xml(out_path, body, url)
        print(f"      => 已直接下载到 {out_path} (无需绕过)。")
        return 0
    elif status == 200:
        print("      => 返回 200 但内容不像 RSS/XML，仍走主路径确认。")

    # ---- nodriver 主路径：需本机 Chrome ----
    print("\n[2/2] nodriver bypass (needs local Chrome/Chromium) ...")
    try:
        import nodriver  # noqa: F401
    except ImportError:
        print("      => nodriver 未安装: pip install nodriver")
        return 2
    try:
        path = download(url, out_path, headless=False, timeout=90)
        size = os.path.getsize(path) if os.path.exists(path) else 0
        # 校验落盘文件确实是 RSS 而非拦截页
        with open(path, "r", encoding="utf-8") as f:
            saved = f.read()
        if _looks_like_feed(200, "", saved):
            print(f"      => 成功: {path} ({size} bytes)，内容已校验为合法 RSS/XML。")
            return 0
        print(f"      => 警告: 落盘内容仍非 RSS/XML(head={saved[:120]!r})，请检查网络/IP。")
        return 1
    except Exception as e:
        print(f"      => 主路径执行失败: {type(e).__name__}: {e}")
        print("         若为'找不到 Chrome'/'未能创建 Chrome 进程': 请先安装 Chrome 或 Chromium。")
        print("         若为'challenge 未通过': 换普通住宅 IP / headless=False / 配 xvfb / "
              "确认 WebGPU 可用。")
        return 1


if __name__ == "__main__":
    target_url = sys.argv[1] if len(sys.argv) > 1 else DEFAULT_URL
    target_out = sys.argv[2] if len(sys.argv) > 2 else DEFAULT_OUT
    raise SystemExit(_selfcheck(target_url, target_out))
