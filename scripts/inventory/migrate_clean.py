"""把清洗结果（output/clean.m3u）落成 config/channels.json + output/lines.json。

思路：不改上游聚合逻辑，只把「配置里的频道表」和「上一轮的线路表」换成清洗后的版本，
之后照常跑 run.py --carry-local 重渲染 a/c/d/g/f，HTTP 一条都不出。
"""
from __future__ import annotations

import json
import os
import re
import sys
from datetime import datetime

sys.stdout.reconfigure(encoding="utf-8")

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
CFG = os.path.join(ROOT, "config", "channels.json")
CLEAN = os.path.join(ROOT, "output", "clean.m3u")
MEAS = os.path.join(ROOT, ".cache", "scanall", "meas.jsonl")
DASH = re.compile(r"[\s\-_·•\.]+")


def norm(s: str) -> str:
    return DASH.sub("", (s or "").strip().lower())


def group_of(title: str) -> str:
    if "4K" in title.upper() or "8K" in title.upper() or "超高清" in title:
        return "4K/8K"
    if title.upper().startswith(("CCTV", "CGTN", "CETV")):
        return "央视"
    if "卫视" in title:
        return "卫视"
    return "河南地市"


def slug(title: str) -> str:
    """给新频道起一个稳定的 id（也是 EPG 的 channel id）。"""
    s = title.replace(" ", "").replace("-", "")
    s = s.replace("＋", "P").replace("+", "P")
    return s


def parse_clean():
    entries = []
    title = url = None
    for raw in open(CLEAN, encoding="utf-8"):
        line = raw.strip()
        if line.startswith("#EXTINF"):
            m = re.search(r'tvg-name="([^"]+)"', line)
            title = m.group(1) if m else None
        elif line and not line.startswith("#") and title:
            entries.append((title, line))
            title = None
    return entries


def load_meas():
    out = {}
    if not os.path.exists(MEAS):
        return out
    for line in open(MEAS, encoding="utf-8"):
        line = line.strip()
        if not line:
            continue
        try:
            d = json.loads(line)
        except ValueError:
            continue
        out[d["url"]] = d
    return out


def main() -> int:
    entries = parse_clean()
    meas = load_meas()
    cfg = json.load(open(CFG, encoding="utf-8"))
    old = cfg["channels"]

    by_title = {c["title"]: c for c in old}
    by_norm = {norm(c["title"]): c for c in old}
    taken = {c["name"] for c in old}

    # 频道按 clean.m3u 出现顺序建表；线路按 69.6 优先、再画质/码率排
    order, lines = [], {}
    for title, url in entries:
        if title not in lines:
            order.append(title)
            lines[title] = []
        lines[title].append(url)

    def rank(u):
        info = meas.get(u, {})
        return (0 if "222.85.69.6" in u else 1,
                -(info.get("h") or 0), -(info.get("bps") or 0))

    for t in lines:
        lines[t].sort(key=rank)

    new, added = [], []
    for title in order:
        hit = by_title.get(title) or by_norm.get(norm(title))
        if hit:
            rec = dict(hit)
            rec["title"] = title
            rec["group"] = group_of(title)
            new.append(rec)
            continue
        name = slug(title)
        while name in taken:
            name += "_2"
        taken.add(name)
        rec = {"name": name, "title": title, "group": group_of(title),
               "logo": "", "aliases": [title.lower(), norm(title)]}
        new.append(rec)
        added.append(title)

    if not os.path.exists(CFG + ".bak2"):
        json.dump(cfg, open(CFG + ".bak2", "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    cfg["channels"] = new
    cfg["version"] = 2
    json.dump(cfg, open(CFG, "w", encoding="utf-8", newline="\n"), ensure_ascii=False, indent=1)

    # 线路表：load_prev_lines 会把它当作「上次已验证的专网线路」接回队首
    name_of = {c["title"]: c["name"] for c in new}
    out_ch, total = [], 0
    for title in order:
        recs = []
        for u in lines[title]:
            info = meas.get(u, {})
            recs.append({
                "url": u,
                "kind": "专网",
                "source": "省专网",
                "ms": 0,
                "unprobed": False,
                "verified": True,
                "width": info.get("w") or 0,
                "height": info.get("h") or 0,
                "bps": info.get("bps") or 0,
                "declared": bool(info.get("declared")),
            })
            total += 1
        out_ch.append({"name": title, "group": group_of(title), "logo": "",
                       "lines": recs})
    payload = {"built_at": datetime.now().strftime("%Y-%m-%d %H:%M"), "channels": out_ch}
    json.dump(payload, open(os.path.join(ROOT, "output", "lines.json"), "w", encoding="utf-8",
                            newline="\n"), ensure_ascii=False, indent=1)

    from collections import Counter
    cnt = Counter(c["group"] for c in new)
    print(f"频道 {len(new)} 个，线路 {total} 条")
    print("分组：" + "  ".join(f"{k} {v}" for k, v in cnt.items()))
    print(f"新增频道 {len(added)} 个：" + ("、".join(added) if added else "无"))
    print("单线台 %d 个，4 线台 %d 个，其余 2 线"
          % (sum(1 for c in out_ch if len(c["lines"]) == 1),
             sum(1 for c in out_ch if len(c["lines"]) == 4)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
