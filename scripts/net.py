"""HTTP 抓取工具：只用标准库，不依赖第三方包。

IPTV 源里大量地址证书不规范（自签名、过期、http/https 混用），
所以统一关闭证书校验；这是探测可用性的必要妥协，脚本只读不写。
"""
from __future__ import annotations

import gzip
import io
import socket
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass

# ---------------------------------------------------------------- 强制 IPv4
# 现象：不少家宽/运营商网络 IPv6 是「有地址但黑洞」，而 DNS 往往优先返回 AAAA 记录
# （GitHub 的 raw.githubusercontent.com 就是典型）。Python 会先试 IPv6，
# 一挂就是几十秒，看起来像「脚本卡死」。PowerShell/浏览器有 Happy Eyeballs 回退所以没事。
# 这里直接把 getaddrinfo 固定成 IPv4，探测和抓取都只走 v4，稳定且可预期。
_ORIG_GETADDRINFO = socket.getaddrinfo


def _ipv4_only(host, port, family=0, type=0, proto=0, flags=0):
    return _ORIG_GETADDRINFO(host, port, socket.AF_INET, type, proto, flags)


socket.getaddrinfo = _ipv4_only

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/122.0 Safari/537.36"
)

_CTX = ssl.create_default_context()
_CTX.check_hostname = False
_CTX.verify_mode = ssl.CERT_NONE


@dataclass
class Result:
    url: str
    status: int | None
    body: bytes
    content_type: str
    ms: int
    error: str = ""

    @property
    def ok(self) -> bool:
        return self.status is not None and 200 <= self.status < 400 and bool(self.body)

    @property
    def text(self) -> str:
        return self.body.decode("utf-8", "ignore")


def _quote(url: str) -> str:
    """含中文（频道名写进路径）的地址要先做百分号编码，否则 urllib 在 ascii 层直接报错。"""
    if all(ord(c) < 128 for c in url):
        return url
    return urllib.parse.quote(url, safe=":/?#[]@!$&'()*+,;=%")


def fetch(url: str, timeout: float = 8.0, max_bytes: int = 16 * 1024 * 1024,
          headers: dict | None = None, budget: float | None = None) -> Result:
    """抓取 URL，最多读取 max_bytes，返回统一结果对象。

    budget：整次读取的总时间预算（秒）。urllib 的 timeout 只管「单次 socket 等待」，
    遇到一个字节一个字节往外挤的服务器，read() 会一直续命、把构建拖上十几分钟。
    所以这里改成手动分块读，每块前检查总耗时，到点就掐断（已读到的内容照样可用）。
    """
    url = _quote(url)
    t0 = time.perf_counter()
    hdrs = {"User-Agent": UA, "Accept": "*/*", "Connection": "close"}
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(url, headers=hdrs)
    try:
        resp = urllib.request.urlopen(req, timeout=timeout, context=_CTX)
        chunks: list[bytes] = []
        total = 0
        while total < max_bytes:
            if budget is not None and time.perf_counter() - t0 > budget:
                break
            chunk = resp.read(min(4096, max_bytes - total))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
        raw = b"".join(chunks)
        ctype = resp.headers.get("Content-Type", "") or ""
        enc = (resp.headers.get("Content-Encoding", "") or "").lower()
        if enc == "gzip" or url.endswith(".gz"):
            try:
                raw = gzip.decompress(raw)
            except Exception:
                pass
        try:
            resp.close()
        except Exception:
            pass
        ms = int((time.perf_counter() - t0) * 1000)
        return Result(url, resp.status, raw, ctype, ms)
    except urllib.error.HTTPError as e:  # 4xx/5xx 也算“活着但不可用”
        ms = int((time.perf_counter() - t0) * 1000)
        body = b""
        try:
            body = e.read(4096)
        except Exception:
            pass
        return Result(url, e.code, body, e.headers.get("Content-Type", "") if e.headers else "", ms, f"HTTP {e.code}")
    except Exception as e:  # 超时、DNS、TLS、连接重置
        ms = int((time.perf_counter() - t0) * 1000)
        return Result(url, None, b"", "", ms, f"{type(e).__name__}: {e}")


def head_size(url: str, timeout: float = 6.0) -> int:
    """只取分片的 Content-Length，用来估算码率。拿不到就返回 0。"""
    url = _quote(url)
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "*/*"},
                                 method="HEAD")
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=_CTX) as resp:
            return int(resp.headers.get("Content-Length") or 0)
    except Exception:
        return 0


# 国内直连 GitHub raw 经常被间歇性阻断，配置镜像前缀做兜底。
# 只在 raw.githubusercontent.com 上生效，不影响 IPTV 源探测。
MIRROR_PREFIXES = ("https://gh-proxy.com/",)


def _is_github_raw(url: str) -> bool:
    return url.startswith("https://raw.githubusercontent.com/")


def fetch_resilient(url: str, timeout: float = 30.0, max_bytes: int = 16 * 1024 * 1024,
                    attempts: int = 3) -> Result:
    """带重试 + 镜像兜底的抓取，用于配置、上游列表这类「必须拿到」的资源。"""
    last: Result | None = None
    for i in range(attempts):
        last = fetch(url, timeout=timeout, max_bytes=max_bytes)
        if last.ok:
            return last
        if i < attempts - 1:
            time.sleep(1.5 * (i + 1))
    if _is_github_raw(url):
        for prefix in MIRROR_PREFIXES:
            mirrored = fetch(prefix + url, timeout=timeout, max_bytes=max_bytes)
            if mirrored.ok:
                return mirrored
            last = mirrored
    return last


def fetch_text(url: str, timeout: float = 20.0, max_bytes: int = 8 * 1024 * 1024) -> str | None:
    """抓取文本类资源（m3u / txt / xml），失败返回 None。"""
    r = fetch_resilient(url, timeout=timeout, max_bytes=max_bytes)
    if not r.ok:
        return None
    body = r.body
    # 某些镜像对 GBK 编码的 txt 会返回乱码，做一次兜底解码
    for enc in ("utf-8", "gb18030"):
        try:
            text = body.decode(enc)
        except UnicodeDecodeError:
            continue
        if "\ufffd" not in text[:512]:
            return text
    return body.decode("utf-8", "ignore")
