"""频道名归一与匹配。

上游命名极其混乱：`CCTV-1` / `CCTV1 综合` / `央视一套` / `CCTV1高清` 都指同一个台。
这里用「别名表 + CCTV 规则兜底」两层匹配，宁缺毋滥：匹配不上就丢弃，不猜。
"""
from __future__ import annotations

import re
import unicodedata

# 画质/编码后缀：只剥离修饰词，绝不动 4K/8K（那是频道本身的名字）
# 注意顺序：「超高清」必须排在「超清」之前，否则 "CCTV-4K 超高清" 会被剥成 "cctv4k超" 而匹配失败
_DROP = re.compile(r"(超高清|高清|超清|蓝光|标清|极清|流畅|杜比|H265|HEVC|HD|SD|高清版)", re.I)
_PUNCT = re.compile(r"[^\w\u4e00-\u9fff+＋]")
# CCTV 规则兜底时允许的栏目后缀，避免 `CCTV4K` 被误判成 `CCTV4`
_CCTV_TAILS = {
    "", "综合", "财经", "综艺", "中文国际", "体育", "体育赛事", "电影", "国防军事",
    "军事", "电视剧", "纪录", "记录", "科教", "戏曲", "社会与法", "新闻", "少儿",
    "音乐", "奥林匹克", "农业农村", "农业", "频道", "综合频道",
}


def normalize(text: str) -> str:
    s = unicodedata.normalize("NFKC", text or "")
    s = s.replace("＋", "+").replace("—", "-").replace("－", "-")
    s = _DROP.sub("", s)
    s = _PUNCT.sub("", s)
    return s.lower()


class Matcher:
    def __init__(self, channels: list[dict]):
        self.alias: dict[str, str] = {}
        self.order = {ch["name"]: i for i, ch in enumerate(channels)}
        self.config = {ch["name"]: ch for ch in channels}
        for ch in channels:
            for key in [ch["name"], ch["title"], *ch.get("aliases", [])]:
                norm = normalize(key)
                if norm:
                    self.alias.setdefault(norm, ch["name"])

    def match(self, raw: str) -> str | None:
        if not raw:
            return None
        norm = normalize(raw)
        if not norm:
            return None
        if norm in self.alias:
            return self.alias[norm]

        # CCTV 兜底：cctv1 / cctv1综合频道 / cctv5+
        m = re.match(r"cctv(\d+)(\+|p)?(.*)$", norm)
        if m:
            tail = m.group(3) or ""
            if tail in _CCTV_TAILS:
                name = f"CCTV{m.group(1)}"
                if m.group(2):
                    name += "P"
                if name in self.config:
                    return name
        return None

    def quality(self, raw: str) -> int:
        """粗粒度画质分值，仅用于排序偏好，不代表真实分辨率。"""
        low = (raw or "").lower()
        if "8k" in low:
            return 4
        if "4k" in low or "uhd" in low:
            return 3
        if "高清" in low or "hd" in low or "超清" in low:
            return 2
        return 1
