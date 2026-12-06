#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""全段扫描：把 222.85.69.6 与 222.85.81.15 两个平台的号段扫干净，只留 1080p 以上且能播的线路。

分四个阶段，结果落在 .cache/scanall/ 下，可断点续跑：
  discover  枚举号段（69.6 密扫区间；81.15 以已知号为种子向两侧扩展 + 千段粗扫发现新块）
  measure   对命中的号做真实分辨率测量（SPS 投票）与播放校验
  report    按频道汇总：每个频道几条 1080p 以上线路、明细

用法：
  python scripts/inventory/scan_all.py --phase discover
  python scripts/inventory/scan_all.py --phase measure
  python scripts/inventory/scan_all.py --phase report
"""
from __future__ import annotations

import argparse
import json
import os
import random
import re
import sys
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

sys.stdout.reconfigure(encoding="utf-8")

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "scripts"))
CACHE = os.path.join(ROOT, ".cache", "scanall")
os.makedirs(CACHE, exist_ok=True)

HOST_A = "222.85.69.6"
URL_A = "http://{h}/PLTV/88888888/224/{i}/index.m3u8?icpid=88888888&servicetype=1"
HOST_B = "222.85.81.15:6060"
URL_B = "http://{h}/PLTV{p}/{i}/index.m3u8?icpid=dxrm{p}"

UA = "okhttp/3.12.0"
RES_RE = re.compile(r"RESOLUTION=(\d+)x(\d+)")
BW_RE = re.compile(r"BANDWIDTH=(\d+)")

RAW = os.path.join(CACHE, "raw.jsonl")
MEAS = os.path.join(CACHE, "meas.jsonl")
_lock = threading.Lock()


def url_of(rec: dict) -> str:
    if rec["host"] == "A":
        return URL_A.format(h=HOST_A, i=rec["id"])
    return URL_B.format(h=HOST_B, p=rec["prefix"], i=rec["id"])


def key_of(rec: dict) -> str:
    return "%s|%s|%d" % (rec["host"], rec.get("prefix") or "", rec["id"])


def load_keys(path: str) -> set[str]:
    keys = set()
    if not os.path.exists(path):
        return keys
    for line in open(path, encoding="utf-8", errors="ignore"):
        line = line.strip()
        if not line:
            continue
        try:
            keys.add(key_of(json.loads(line)))
        except Exception:
            pass
    return keys


def probe(rec: dict, timeout: float = 4.0) -> dict | None:
    url = url_of(rec)
    try:
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if resp.status != 200:
                return None
            body = resp.read(2048).decode("utf-8", "ignore")
    except Exception:
        return None
    if "#EXTM3U" not in body:
        return None
    res = RES_RE.search(body)
    bws = [int(x) for x in BW_RE.findall(body)]
    out = dict(rec)
    out["url"] = url
    out["declared"] = "%sx%s" % (res.group(1), res.group(2)) if res else ""
    out["kbps"] = max(bws) // 1000 if bws else 0
    return out


def known_ids() -> tuple[set[int], dict[tuple[int, int], set[int]], dict[str, set[str]]]:
    """从 config/*.m3u 读：69.6 的 id、81.15 的 (前缀,号)，以及 id -> 台名。"""
    a: set[int] = set()
    b: dict[tuple[int, int], set[int]] = {1: set(), 2: set()}
    names: dict[str, set[str]] = {}
    for fn in os.listdir(os.path.join(ROOT, "config")):
        if not fn.endswith((".m3u", ".m3u8")):
            continue
        name = None
        for line in open(os.path.join(ROOT, "config", fn), encoding="utf-8", errors="ignore"):
            line = line.strip()
            if line.startswith("#EXTINF"):
                m = re.search(r",([^,]*)$", line)
                name = m.group(1).strip() if m else None
                continue
            if not line.startswith("http"):
                continue
            m = re.search(r"/224/(\d+)/", line)
            if m:
                a.add(int(m.group(1)))
                if name:
                    names.setdefault("A|%s" % m.group(1), set()).add(name)
                continue
            m = re.search(r"/PLTV(\d)/(\d+)/", line)
            if m:
                p, n = int(m.group(1)), int(m.group(2))
                b.setdefault(p, set()).add(n)
                if name:
                    names.setdefault("B|%d|%s" % (p, n), set()).add(name)
    return a, b, names


def run_batch(recs: list[dict], workers: int, timeout: float, pause: float) -> list[dict]:
    hits, done = [], 0
    t0 = time.time()
    with ThreadPoolExecutor(max_workers=workers) as ex:
        for r in ex.map(lambda x: probe(x, timeout), recs):
            done += 1
            if r:
                hits.append(r)
            if done % 500 == 0:
                print("    进度 %d/%d  命中 %d  %.0fs" % (done, len(recs), len(hits), time.time() - t0), flush=True)
            if pause:
                time.sleep(pause * random.random())
    return hits


def append_raw(hits: list[dict]) -> None:
    with _lock, open(RAW, "a", encoding="utf-8", newline="\n") as fh:
        for h in hits:
            fh.write(json.dumps(h, ensure_ascii=False) + "\n")


def discover() -> None:
    a_ids, b_ids, _ = known_ids()

    # ---- 69.6：无效号 25ms 就 404，直接密扫 ----
    done = load_keys(RAW)
    span = [i for i in range(3221226000, 3221230001)]
    todo = [{"host": "A", "id": i} for i in span if key_of({"host": "A", "id": i}) not in done]
    print("→ 69.6 待扫 %d 个号" % len(todo), flush=True)
    hits = run_batch(todo, workers=12, timeout=4.0, pause=0.002)
    append_raw(hits)
    print("   69.6 命中 %d" % len(hits), flush=True)

    # ---- 81.15：以已知号为种子向两侧扩展，遇连续 8 个无效即停 ----
    for p in (1, 2):
        seeds = sorted(b_ids.get(p, set()))
        if not seeds:
            continue
        blocks, cur = [], [seeds[0]]
        for n in seeds[1:]:
            if n - cur[-1] <= 40:
                cur.append(n)
            else:
                blocks.append(cur)
                cur = [n]
        blocks.append(cur)
        todo = []
        for blk in blocks:
            todo.append({"host": "B", "prefix": p, "_walk": [min(blk) - 1, -1, 0]})
            todo.append({"host": "B", "prefix": p, "_walk": [max(blk) + 1, 1, 0]})
        done = load_keys(RAW)
        todo = [t for t in todo if True]
        print("→ 81.15 PLTV%d：%d 个块，%d 个扩展方向" % (p, len(blocks), len(todo)), flush=True)

        found = []
        for t in todo:
            n, step, miss = t["_walk"]
            while miss < 8:
                rec = {"host": "B", "prefix": p, "id": n}
                if key_of(rec) not in done:
                    r = probe(rec, 4.0)
                    done.add(key_of(rec))
                    if r:
                        found.append(r)
                        miss = 0
                    else:
                        miss += 1
                else:
                    miss += 1
                n += step
        append_raw(found)
        print("   81.15 PLTV%d 扩展命中 %d" % (p, len(found)), flush=True)

    # ---- 81.15：千段粗扫，找清单里完全没有的新块 ----
    done = load_keys(RAW)
    todo = []
    for p in (1, 2):
        for k in range(0, 1000):
            n = k * 1000 + 500
            rec = {"host": "B", "prefix": p, "id": n}
            if key_of(rec) not in done:
                todo.append(rec)
    print("→ 81.15 千段粗扫 %d 个采样点" % len(todo), flush=True)
    hits = run_batch(todo, workers=20, timeout=4.0, pause=0.01)
    append_raw(hits)
    print("   粗扫命中 %d 个千段" % len(hits), flush=True)

    for h in hits:
        p, base = h["prefix"], (h["id"] // 1000) * 1000
        todo = [{"host": "B", "prefix": p, "id": n} for n in range(base, base + 1000)]
        todo = [t for t in todo if key_of(t) not in done]
        sub = run_batch(todo, workers=20, timeout=4.0, pause=0.01)
        append_raw(sub)
        print("   千段 %d 细扫命中 %d" % (base, len(sub)), flush=True)


def measure_all() -> None:
    import measure as M

    raw = {}
    if os.path.exists(RAW):
        for line in open(RAW, encoding="utf-8", errors="ignore"):
            line = line.strip()
            if line:
                r = json.loads(line)
                raw[key_of(r)] = r
    done = load_keys(MEAS)
    todo = [r for k, r in raw.items() if k not in done]
    print("→ 命中 %d 条，待测量 %d 条" % (len(raw), len(todo)), flush=True)

    def work(r):
        try:
            m = M.segment_check(r["url"], timeout=7.0)
        except Exception as e:
            m = {"ok": False, "reason": str(e)[:60]}
        out = dict(r)
        out.update(m)
        return out

    done_n = 0
    t0 = time.time()
    with ThreadPoolExecutor(max_workers=8) as ex:
        for out in ex.map(work, todo):
            done_n += 1
            with _lock, open(MEAS, "a", encoding="utf-8", newline="\n") as fh:
                fh.write(json.dumps(out, ensure_ascii=False) + "\n")
            if done_n % 50 == 0:
                print("   测量 %d/%d %.0fs" % (done_n, len(todo), time.time() - t0), flush=True)


def report() -> None:
    a_ids, b_ids, names = known_ids()
    rows = []
    for line in open(MEAS, encoding="utf-8", errors="ignore"):
        line = line.strip()
        if line:
            rows.append(json.loads(line))
    ok = [r for r in rows if r.get("ok")]
    hd = [r for r in ok if (r.get("h") or 0) >= 1000]
    print("总命中 %d，能播 %d，其中 1080p 以上 %d" % (len(rows), len(ok), len(hd)))

    def name_of(r):
        if r["host"] == "A":
            return "/".join(sorted(names.get("A|%s" % r["id"], {"?"})))
        return "/".join(sorted(names.get("B|%d|%s" % (r["prefix"], r["id"]), {"?"})))

    from collections import defaultdict
    by = defaultdict(list)
    for r in hd:
        by[name_of(r)].append(r)

    out = os.path.join(ROOT, "output", "hd-inventory.md")
    lines = ["# 1080p 及以上线路清单", "",
             "扫描时间 %s，来源 222.85.69.6 与 222.85.81.15:6060" % time.strftime("%Y-%m-%d %H:%M"), ""]
    for nm in sorted(by, key=lambda x: (-len(by[x]), x)):
        ls = by[nm]
        lines.append("## %s（%d 条）" % (nm, len(ls)))
        for r in sorted(ls, key=lambda x: -(x.get("bps") or 0)):
            lines.append("- %dx%d %s %.1fMbps %sms `%s`" % (
                r.get("w"), r.get("h"), r.get("codec") or "-",
                (r.get("bps") or 0) / 1e6, r.get("ms") or 0, r["url"]))
        lines.append("")
    open(out, "w", encoding="utf-8", newline="\n").write("\n".join(lines))
    print("→", out)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--phase", required=True, choices=["discover", "measure", "report"])
    args = ap.parse_args()
    {"discover": discover, "measure": measure_all, "report": report}[args.phase]()
