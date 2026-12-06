"""HTTP 抓取工具：只用标准库，不依赖第三方包。

IPTV 源里大量地址证书不规范（自签名、过期、http/https 混用），
所以统一关闭证书校验；这是探测可用性的必要妥协，脚本只读不写。
"""
from __future__ import annotations

import gzip
import io
import json
import re
import socket
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field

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

# ------------------------------------------------------------ 代理口径（重要）
# 这台机器长期开着本地代理（127.0.0.1:10808）上 GitHub，而 IPTV 源全在国内专网。
# 坑在于：urllib 在 Windows 上会自己读注册表里的系统代理，所以「探测到底走不走代理」
# 完全取决于代理客户端当时的分流规则。规则一改、客户端一挂，202 个台会一起被误判成死链，
# 而且现象是「整批掉线」，很容易被当成节点故障去排查。
#
# 所以不依赖系统设置，按目标显式分流：
#   国内 IPTV 源、出口查询   → 强制直连，ProxyHandler({}) 关掉一切代理
#   GitHub / jsDelivr 等墙外 → 允许走系统代理，否则国内直连 raw 经常被断
#
# 判断原则（换项目也适用）：先问这次请求的目的是什么。
#   目的是「验证国内链路的真实质量」→ 必须直连，代理会改写视角，测出来的不是用户的路。
#   目的是「把资料取回来」→ 能走代理就走代理，取得到比取得纯更重要。
_DIRECT_OPENER = urllib.request.build_opener(
    urllib.request.ProxyHandler({}),
    urllib.request.HTTPSHandler(context=_CTX),
)
_PROXY_OPENER = urllib.request.build_opener(
    urllib.request.HTTPSHandler(context=_CTX),
)

# 这些域名在国内直连不稳定，允许借用系统代理
_OVERSEAS_HINTS = (
    "githubusercontent.com",
    "github.com",
    "gh-proxy.com",
    "jsdelivr.net",
    "github.io",
)


def is_overseas(url: str) -> bool:
    host = (urllib.parse.urlsplit(url).hostname or "").lower()
    return any(host == h or host.endswith("." + h) for h in _OVERSEAS_HINTS)


def _pick_opener(url: str, direct: bool | None):
    if direct is True:
        return _DIRECT_OPENER
    if direct is False:
        return _PROXY_OPENER
    return _PROXY_OPENER if is_overseas(url) else _DIRECT_OPENER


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
          headers: dict | None = None, budget: float | None = None,
          direct: bool | None = None) -> Result:
    """抓取 URL，最多读取 max_bytes，返回统一结果对象。

    direct：走不走代理。None（默认）按目标域名自动决定——墙外域名借系统代理，
    国内地址强制直连。探测 IPTV 源时永远是直连，不受本机代理规则影响。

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
    opener = _pick_opener(url, direct)
    try:
        resp = opener.open(req, timeout=timeout)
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
        with _DIRECT_OPENER.open(req, timeout=timeout) as resp:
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


# ------------------------------------------------------------ 出口身份校验
# 探活结果只在「探测视角 == 使用视角」时才成立。本机可能开着代理、可能换了网络，
# 一旦视角变了，202 个台会整批误判，而现象长得像节点故障。所以每次真探测前先确认身份。
PROBE_NODES = ("222.85.69.6",)  # 省网分发节点，只有电信网内到得了，本身就是最好的「我在不在电信」探针
TELECOM_ASN = "4134"


@dataclass
class Identity:
    ip: str = ""
    asn: str = ""
    isp: str = ""
    node_ok: bool = False
    node_ms: int = 0
    node_err: str = ""
    verdict: str = "ok"  # ok = 照常跑；warn = 能跑但口径存疑；abort = 别跑，跑了也是错的
    notes: list[str] = field(default_factory=list)

    def summary(self) -> str:
        who = f"{self.ip or '出口未知'} / {self.asn or 'ASN 未知'} / {self.isp or '运营商未知'}"
        node = f"专网节点{'可达 ' + str(self.node_ms) + 'ms' if self.node_ok else '不可达（' + (self.node_err or '无响应') + '）'}"
        return f"{who}｜{node}"


def _asn_ipapi(timeout: float):
    r = fetch("http://ip-api.com/json/?fields=query,as,isp,org", timeout=timeout, direct=True)
    if not r.ok:
        return None
    try:
        d = json.loads(r.text)
    except ValueError:
        return None
    asn = (d.get("as") or "").split(" ")[0] if d.get("as") else ""
    return d.get("query", ""), asn, d.get("isp") or d.get("org") or ""


def _asn_ipip(timeout: float):
    r = fetch("https://myip.ipip.net", timeout=timeout, direct=True)
    if not r.ok:
        return None
    text = r.text.strip()
    m = re.search(r"IP[：:]\s*([0-9a-fA-F:.]+)", text)
    tail = text.split("来自于：")[-1].strip() if "来自于：" in text else ""
    return (m.group(1) if m else ""), "", tail


def check_probe_identity(timeout: float = 6.0, nodes: tuple[str, ...] = PROBE_NODES) -> Identity:
    """跑探测前调一次：我现在是谁、专网通不通、这个视角能不能用来判断可用性。

    判定以「专网节点能不能连上」为准——那是最贴近使用端的硬指标；ASN 只用于诊断，
    因为双线/BGP 出口也能通，不该因为 ASN 不是 4134 就拒绝出结果。
    """
    ident = Identity()
    for probe in (_asn_ipapi, _asn_ipip):
        try:
            got = probe(timeout)
        except Exception:
            got = None
        if got:
            ident.ip, ident.asn, ident.isp = got
            break

    for host in nodes:
        r = fetch(f"http://{host}/", timeout=timeout, max_bytes=2048, direct=True)
        if r.status is not None:  # 拿到任何 HTTP 状态码都算网络可达，503 也算「够得着」
            ident.node_ok, ident.node_ms = True, r.ms
            break
        ident.node_err = r.error or "无响应"

    num = ident.asn.replace("AS", "").strip()
    if ident.node_ok and (not num or num == TELECOM_ASN):
        ident.verdict = "ok"
    elif ident.node_ok:
        ident.verdict = "warn"
        ident.notes.append(f"专网可达，但出口是 AS{num} 而不是电信 AS4134，结果可用，仅作记录")
    else:
        ident.verdict = "abort"
        ident.notes.append("专网节点不可达：当前网络可能不在电信内，或代理把探测流量带走了")
        if num and num != TELECOM_ASN:
            ident.notes.append(f"出口 AS{num}（{ident.isp}）与电信不符，基本可以确认是代理或换网造成的")
    return ident
