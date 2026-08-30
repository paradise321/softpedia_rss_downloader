# softpedia_rss_downloader

下载受 **Cloudflare Turnstile / managed challenge** 保护的 RSS/XML 文件。

## 背景

Softpedia 的 RSS 接口（如 `https://www.softpedia.com/rss/12.xml?_free`）被 Cloudflare managed challenge 保护。普通 HTTP 库：

- `requests`
- `cloudscraper`
- `curl_cffi`（模拟 Chrome TLS 指纹）

一律返回 `403`，因为它们无法执行 Turnstile 的 JavaScript、拿不到 `cf_clearance` Cookie。**必须让真实 Chrome 执行 JS** 才能通过。

## 方案

主方案使用 [nodriver](https://github.com/ultrafunkamsterdam/nodriver)：一个专为绕过 Cloudflare Turnstile 设计的库，隐藏自动化指纹、直接驱动本机真实 Chrome。

流程：

1. 启动真实 Chrome 访问目标 URL；
2. 在页面内用同源 `fetch`（带 cookie）反复探测，直到 Cloudflare 真正解出、返回真实 RSS/XML；
3. 成功判据**基于内容本身**（`content-type` 含 `xml`，或正文以 `<?xml` / `<rss` / `<feed` 开头），与 Challenge 页标题语言无关；
4. 落盘前用 XML 解析器做合法性校验，非合法 XML 绝不保存 —— **杜绝“假成功”**。

## 依赖

```bash
pip install nodriver      # 主方案（绕过 Turnstile）
pip install curl_cffi     # 轻量降级（对本站无效，对非 Turnstile 站点有用）
pip install cloudscraper  # 备用降级
```

环境要求（主方案）：

- 本机已安装 **Google Chrome 或 Chromium**；
- 建议普通住宅 / 办公 IP（数据中心 IP 易被 CF 拦截 Turnstile）；
- Linux 无显示器：`headless=False` 需配 `xvfb`（`xvfb-run python softpedia_rss_downloader.py`），或改 `headless=True`。

## 用法

```bash
# 默认下载 https://www.softpedia.com/rss/12.xml?_free -> 12.xml
python softpedia_rss_downloader.py

# 自定义 URL 与输出路径
python softpedia_rss_downloader.py <URL> <OUT_FILE>
```

运行后会先做一次轻量探测（确认纯 HTTP 库确实被拦），再走 nodriver 主路径。

## 已知问题

- **Windows + Python 3.11**：nodriver 关闭 Chrome 子进程后，解释器退出阶段会打印一段
  `Exception ignored in: <function BaseSubprocessTransport.__del__>` /
  `ValueError: I/O operation on closed pipe` 噪声。这是退出期的良性 GC 噪声，**不影响下载结果**，
  脚本已通过 `sys.unraisablehook` 针对性抑制（仅吞掉 `closed pipe` 这类良性异常，真实异常仍正常上报）。
- 若主路径报告 “challenge 未在 90s 内通过”，通常是本机 IP 被 CF 拦截 Turnstile，需要换住宅网络或调整 `headless` 参数。

## 版本说明

- **2026-08-30**：修复“假成功”bug。旧版用 `document.title` 是否含英文 `"just a moment"` 判定挑战是否通过，
  但 Softpedia 的拦截页是**本地化中文标题“请稍候…”**，导致立即误判为“已通过”，随即 `fetch` 拿到挑战页 HTML(200)
  并落盘成 `12.xml`。改为基于内容的判定 + 落地前 XML 合法性校验，并持续轮询等待 Turnstile 真正解出。

## 许可证与合规

仅供学习与研究使用。请遵守目标站点的 `robots.txt` 与服务条款，勿高频请求。
