"""EPG 节目单对齐。

做法：下载公开 XMLTV（epg.112114.xyz），用其中的 <channel id> / <display-name>
建立「归一化名称 → 节目单 id」映射，再给每个频道写 tvg-id。
m3u 里同时写 x-tvg-url，播放器会自己去拉节目单，仓库不镜像 3MB 的 XML，避免 git 膨胀。
"""
from __future__ import annotations

import os
import re

from naming import normalize

EPG_URL = "https://epg.112114.xyz/pp.xml"
_CACHE_NAME = "pp.xml"

_BLOCK = re.compile(r"<channel[^>]*?id=\"([^\"]+)\"[^>]*>(.*?)</channel>", re.S | re.I)
_DISPLAY = re.compile(r"<display-name[^>]*>(.*?)</display-name>", re.S | re.I)


def load(cache_dir: str, channels: list[dict], refresh: bool = True) -> dict[str, str]:
    """返回 {频道 canonical name: epg id}。失败时退回用频道名本身当 id。"""
    text = None
    cache_path = os.path.join(cache_dir, _CACHE_NAME)
    if refresh:
        try:
            from net import fetch_text
            text = fetch_text(EPG_URL, timeout=45, max_bytes=12 * 1024 * 1024)
        except Exception:
            text = None
    if not text and os.path.exists(cache_path):
        text = open(cache_path, encoding="utf-8", errors="ignore").read()
    if not text:
        return {ch["name"]: ch["name"] for ch in channels}

    os.makedirs(cache_dir, exist_ok=True)
    try:
        with open(cache_path, "w", encoding="utf-8") as fh:
            fh.write(text)
    except OSError:
        pass

    index: dict[str, str] = {}
    for cid, body in _BLOCK.findall(text):
        index.setdefault(normalize(cid), cid)
        for name in _DISPLAY.findall(body):
            index.setdefault(normalize(re.sub(r"<[^>]+>", "", name)), cid)

    result: dict[str, str] = {}
    for ch in channels:
        hit = None
        for key in [ch["name"], ch["title"], *ch.get("aliases", [])]:
            hit = index.get(normalize(key))
            if hit:
                break
        result[ch["name"]] = hit or ch["name"]
    return result
