"""第二层校验：列表 200 不算通，必须能拉到真实分片。

顺带把「这条线路能拿到什么画质信息」一起带回来：
- master 列表里声明的 BANDWIDTH / RESOLUTION（上游自己标的）
- 媒体列表里按「分片字节数 / EXTINF 时长」折算出的实测码率（这个是真数据）

不再调用 ffprobe：解一帧要下载几 MB，代价太大，而分片字节数已经够判断「真 4K 还是假 4K」了
（真 4K 的 25fps HEVC 分片折算下来必然在 15 Mbps 以上，1080p 通常 3-8 Mbps）。
"""
from __future__ import annotations

import re
import urllib.parse

import resprobe
from net import fetch, head_size

BANDWIDTH_RE = re.compile(r"BANDWIDTH=(\d+)")
RESOLUTION_RE = re.compile(r"RESOLUTION=(\d+)x(\d+)")
EXTINF_RE = re.compile(r"#EXTINF:([0-9.]+)")
STREAM_INF = "#EXT-X-STREAM-INF:"


def _variants(text: str, base: str) -> list[dict]:
    """把 master 列表拆成 (属性, 子地址) 的列表——属性必须跟着各自的子地址走。

    之前图省事「取最大 BANDWIDTH 的子地址，再取全表最大 RESOLUTION」，
    结果会把 720p 那一路的分辨率套到 1080p 那一路头上，页面数据全错。
    """
    out, pending = [], None
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        if line.startswith(STREAM_INF):
            pending = line[len(STREAM_INF):]
        elif pending is not None and not line.startswith("#"):
            out.append({"attrs": pending, "url": urllib.parse.urljoin(base, line)})
            pending = None
    return out


def segment_check(url: str, timeout: float = 7.0, depth: int = 0) -> dict:
    """验一条线路能不能真播，并尽量带回分辨率/码率。"""
    r = fetch(url, timeout=timeout, max_bytes=256 * 1024)
    if not r.ok:
        return {"ok": False, "reason": f"列表 HTTP {r.status}"}
    text = r.text

    if STREAM_INF in text:
        variants = _variants(text, url)
        if not variants:
            return {"ok": False, "reason": "master 无子列表"}
        if depth >= 2:
            return {"ok": False, "reason": "嵌套过深"}
        def _bw(v: dict) -> int:
            m = BANDWIDTH_RE.search(v["attrs"])
            return int(m.group(1)) if m else 0

        target = max(variants, key=_bw)
        res = segment_check(target["url"], timeout=timeout, depth=depth + 1)
        if res.get("ok"):
            if _bw(target):
                res["bps"] = max(res.get("bps", 0), _bw(target))
            rm = RESOLUTION_RE.search(target["attrs"])
            if rm:
                res["declared_res"] = "%sx%s" % (rm.group(1), rm.group(2))
                # 只有 SPS 解不出来时才退而信声明。上游这个 RESOLUTION 普遍偏保守：
                # CCTV-1、CCTV-2 的 master 写 1280x720，真实码流 SPS 是 1920x1080。
                # 之前拿声明覆盖实测，结果把整个央视都误判成 720p。
                if not res.get("parsed"):
                    res["w"], res["h"] = int(rm.group(1)), int(rm.group(2))
                    res["declared"] = True
                res["declared"] = True
        return res

    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    segs = [(float(m.group(1)), nxt) for m, nxt in
            ((EXTINF_RE.match(a), b) for a, b in zip(lines, lines[1:])) if m]
    if not segs:
        return {"ok": False, "reason": "无分片"}

    # 不要只试最后一片：直播列表的末片往往「已登记、未落盘」，试它必然 404。
    # 从中间往两边找，任一片真能拉到就算这条线路能播。
    order = [len(segs) // 2]
    order += [i for i in (len(segs) - 2, 0, len(segs) // 3) if 0 <= i < len(segs)]
    tried: set[int] = set()
    last_reason = "分片不可读"
    for idx in order:
        if idx in tried:
            continue
        tried.add(idx)
        dur, seg = segs[idx]
        seg_url = urllib.parse.urljoin(url, seg)
        size = head_size(seg_url, timeout=timeout)
        body = b""
        if size < 1000:
            got = fetch(seg_url, timeout=timeout, max_bytes=2 * 1024 * 1024, budget=timeout)
            if not got.ok or len(got.body) < 1000:
                last_reason = f"分片 {idx} 不可读"
                continue
            size = len(got.body)
            body = got.body
        res = {"ok": True, "seg_bytes": size, "seg_dur": dur,
               "bps": int(size * 8 / dur) if dur > 0 else 0}
        # 分辨率不能只信上游声明的 RESOLUTION：专网大量线路根本不写，
        # 只能自己从 TS 里的 SPS 读。只取分片头部，SPS 一定在最前面。
        if not body:
            head = fetch(seg_url, timeout=timeout, max_bytes=320 * 1024, budget=timeout)
            if head.ok:
                body = head.body
        if body:
            try:
                wh = resprobe.from_ts(body)
            except Exception:
                wh = None
            if wh:
                res["w"], res["h"], res["codec"] = wh
                res["parsed"] = True
        return res
    return {"ok": False, "reason": last_reason}
