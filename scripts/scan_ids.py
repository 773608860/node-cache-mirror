"""邻域扫描：在河南电信专网平台 (222.85.69.6) 上枚举频道 id，找出「能播但公开清单没收录」的频道。

为什么有效：这套 PLTV 平台的频道 id 是从一个连续区间里顺序分配的（实测河南在
3221226944~3221227333 之间密集分布），而公开流传的 m3u 往往只截取了其中一部分。
把区间里清单没有的 id 挨个试一遍，就能捡到没被收录的台——2026-12-04 用这个方法
找到了 CCTV-16 奥林匹克4K、贵州/天津/江西/辽宁/重庆卫视4K 等 6 个 4K 频道。

判定标准：返回 200 且内容是 #EXTM3U 才算存在；再从 master 里读 RESOLUTION/BANDWIDTH
给出「像不像 4K」，供人工核对台名。

用法：
    python scripts/scan_ids.py                     # 扫默认区间
    python scripts/scan_ids.py --lo 3221226800 --hi 3221227500
    python scripts/scan_ids.py --apply             # 把新发现写进 config/src2.m3u（台名用占位）
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

SCRIPTS = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(SCRIPTS)
HOST = "222.85.69.6"
TMPL = "http://{host}/PLTV/88888888/224/{cid}/index.m3u8?icpid=88888888&servicetype=1"
UA = {"User-Agent": "Mozilla/5.0"}
ID_RE = re.compile(r"/224/(\d+)/")
RES_RE = re.compile(r"RESOLUTION=(\d+)x(\d+)")
BW_RE = re.compile(r"BANDWIDTH=(\d+)")


def known_ids(root: str) -> set[int]:
    """已知 id = config 里所有 m3u 清单中出现过的 id。"""
    ids: set[int] = set()
    cfg = os.path.join(root, "config")
    for name in os.listdir(cfg):
        if not name.endswith((".m3u", ".m3u8")):
            continue
        for line in open(os.path.join(cfg, name), encoding="utf-8", errors="ignore"):
            m = ID_RE.search(line)
            if m:
                ids.add(int(m.group(1)))
    return ids


def probe_id(cid: int, timeout: float = 6.0) -> dict | None:
    url = TMPL.format(host=HOST, cid=cid)
    try:
        req = urllib.request.Request(url, headers=UA)
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if resp.status != 200:
                return None
            body = resp.read(3000).decode("utf-8", "ignore")
    except Exception:
        return None
    if "#EXTM3U" not in body:
        return None
    res = RES_RE.search(body)
    bws = [int(x) // 1000 for x in BW_RE.findall(body)]
    return {
        "cid": cid,
        "url": url,
        "resolution": f"{res.group(1)}x{res.group(2)}" if res else "",
        "kbps": max(bws) if bws else 0,
        "likely_4k": bool(res and res.group(1) == "3840"),
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--lo", type=int, default=3221226800)
    ap.add_argument("--hi", type=int, default=3221227500)
    ap.add_argument("--workers", type=int, default=40)
    ap.add_argument("--timeout", type=float, default=6.0)
    ap.add_argument("--apply", action="store_true", help="把结果追加进 config/src2.m3u（占位台名）")
    ap.add_argument("--root", default=ROOT)
    args = ap.parse_args()

    known = known_ids(args.root)
    span = [i for i in range(args.lo, args.hi + 1) if i not in known]
    print(f"→ 已知 {len(known)} 个 id，区间 {args.lo}~{args.hi}，待扫 {len(span)} 个空位")

    hits = []
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        for r in pool.map(lambda c: probe_id(c, args.timeout), span):
            if r:
                hits.append(r)
    hits.sort(key=lambda h: -h["kbps"])
    print(f"→ 捡到 {len(hits)} 条清单外线路，其中像 4K 的 {sum(1 for h in hits if h['likely_4k'])} 条")
    for h in hits:
        flag = "4K" if h["likely_4k"] else "  "
        print(f"  {flag} {h['cid']}  {h['resolution'] or '未声明':<10} {h['kbps']:>5} kbps")

    out = os.path.join(args.root, "output", "id-scan.json")
    os.makedirs(os.path.dirname(out), exist_ok=True)
    json.dump({"scanned_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
               "range": [args.lo, args.hi], "known": len(known), "hits": hits},
              open(out, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print(f"→ {out}")

    if args.apply:
        path = os.path.join(args.root, "config", "henan-extra.m3u")
        existing = set(known_ids(args.root))
        added = 0
        with open(path, "a", encoding="utf-8", newline="\n") as fh:
            for h in hits:
                if h["cid"] in existing:
                    continue
                tag = f"待识别_{h['cid']}"
                fh.write(f'#EXTINF:-1 tvg-name="{tag}" group-title="待识别",'
                         f'{tag}（{h["resolution"] or "?"} {h["kbps"]}kbps）\n{h["url"]}\n')
                added += 1
        print(f"→ 追加 {added} 条到 config/src2.m3u（台名待人工核对）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
