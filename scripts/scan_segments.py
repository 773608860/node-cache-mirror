#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""扫 222.85.81.15:6060 的六位频道号段，找清单外的号。

这台机器是中兴平台，有效号集中在三个六位段：190xxx（地市/县级台）、
890xxx（4K）、990xxx（4K 与高清）。号是按块连续分配的，必须逐 1 扫，
按 10 或 20 抽会漏掉九成。

用法：
  python scripts/scan_segments.py                    # 扫全部三个段，两个前缀
  python scripts/scan_segments.py --prefix 1         # 只扫 PLTV1
  python scripts/scan_segments.py --lo 990100 --hi 990200
  python scripts/scan_segments.py --apply            # 命中的号写进 output/ 待认清单
"""
import argparse
import json
import os
import re
import sys
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor

HOST = "http://222.85.81.15:6060"
UA = {"User-Agent": "okhttp/3.12.0"}
SEGMENTS = (190000, 890000, 990000)


def known_ids(path="config/src4.m3u"):
    """清单里已有的号，扫的时候跳过。"""
    out = set()
    if not os.path.exists(path):
        return out
    for m in re.finditer(r"/PLTV(\d)/(\d+)/", open(path, encoding="utf-8").read()):
        out.add((int(m.group(1)), int(m.group(2))))
    return out


def probe(prefix, num):
    icpid = "dxrm1" if prefix == 1 else "dxrm2"
    url = f"{HOST}/PLTV{prefix}/{num}/index.m3u8?icpid={icpid}"
    try:
        b = urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=6).read(2048).decode("utf-8", "ignore")
        if "#EXTM3U" not in b:
            return None
        bw = re.search(r"BANDWIDTH=(\d+)", b)
        rs = re.search(r"RESOLUTION=(\d+x\d+)", b)
        return {
            "prefix": prefix,
            "num": num,
            "url": url,
            "res": rs.group(1) if rs else "?",
            "kbps": int(bw.group(1)) // 1000 if bw else 0,
        }
    except Exception:
        return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--prefix", type=int, default=0, help="1 或 2，0 表示两个都扫")
    ap.add_argument("--lo", type=int, default=0)
    ap.add_argument("--hi", type=int, default=0)
    ap.add_argument("--workers", type=int, default=32)
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()

    prefixes = [args.prefix] if args.prefix in (1, 2) else [1, 2]
    if args.lo and args.hi:
        rng = list(range(args.lo, args.hi + 1))
        jobs = [(p, n) for p in prefixes for n in rng]
    else:
        jobs = [(p, n) for p in prefixes for base in SEGMENTS for n in range(base, base + 1000)]

    skip = known_ids()
    jobs = [j for j in jobs if j not in skip]
    print(f"待扫 {len(jobs)} 个（已跳过清单里已有的 {len(skip)} 个）")

    t0 = time.time()
    hits, done = [], 0
    with ThreadPoolExecutor(max_workers=args.workers) as ex:
        for r in ex.map(lambda j: probe(*j), jobs):
            done += 1
            if r:
                hits.append(r)
                print(f"  ✓ PLTV{r['prefix']}/{r['num']}  {r['res']:<10} {r['kbps']}k")
            if done % 1000 == 0:
                print(f"    ...{done}/{len(jobs)}")
    cost = time.time() - t0
    k8 = [h for h in hits if h["res"].startswith("7680")]
    print(f"\n扫完，用时 {cost:.1f}s，命中 {len(hits)} 个" + (f"，其中 8K {len(k8)} 个" if k8 else "，无 8K"))

    json.dump(hits, open(".cache/seg-scan.json", "w", encoding="utf-8"), ensure_ascii=False, indent=1)

    if args.apply and hits:
        lines = ["#EXTM3U", "# 六位段扫描新发现，台名待认", ""]
        for h in sorted(hits, key=lambda x: (x["prefix"], x["num"])):
            suffix = "" if h["prefix"] == 1 else "-2"
            lines.append(f'#EXTINF:-1 tvg-name="待认-{h["num"]}{suffix}" group-title="待认台",待认-{h["num"]}{suffix} [{h["res"]} {h["kbps"]}k]')
            lines.append(h["url"])
        os.makedirs("output", exist_ok=True)
        open("output/n2-newfound.m3u", "w", encoding="utf-8", newline="\n").write("\n".join(lines) + "\n")
        print(f"已写 output/n2-newfound.m3u（{len(hits)} 条）")


if __name__ == "__main__":
    main()
