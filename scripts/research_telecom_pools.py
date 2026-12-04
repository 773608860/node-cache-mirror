"""专网源池调研：把网上能找到的「各省运营商专网清单」抓下来，在本机（河南电信）实测。

要回答的问题：除了手里那份河南电信清单，还有没有性质相同、能直接播的源池。

做法：
1. 抓两类清单：yonsm/IPTV（按城市+运营商拆分，最干净）、imDazui/Tvlist（30k star 汇总仓库）
2. 按协议分类：http 单播 HLS / rtsp smil / rtp-udp 组播——只有第一种能直接进播放器
3. 全部 http 单播候选在本机实测：探活 + 拉真分片
4. 对 rtsp 清单做「改写实验」：同一套 PLTV 路径换成 index.m3u8 的 http 形式，看能不能通

用法：
    python scripts/research_telecom_pools.py
    python scripts/research_telecom_pools.py --no-probe     # 只统计清单规模
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

SCRIPTS = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, SCRIPTS)

import measure                      # noqa: E402
import pipeline                     # noqa: E402
from naming import Matcher          # noqa: E402

UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/120 Safari/537.36"}
TOKEN_FILE = r"D:\cctv-gh-token.txt"

# 来源 1：yonsm/IPTV —— 按「城市 + 运营商」拆好的专网清单
YONSM = "https://yonsm.github.io/IPTV/"
YONSM_LISTS = [
    ("上海电信专网", "shanghai/telecom.m3u8"),
    ("江西电信专网", "jiangxi/telecom.m3u8"),
    ("宁波电信专网", "ningbo/telecom.m3u8"),
    ("苏州电信专网", "suzhou/telecom.m3u8"),
]

# 来源 2：imDazui/Tvlist —— 只挑「电信 / 河南」相关的清单
DAZUI_API = "https://api.github.com/repos/imDazui/Tvlist-awesome-m3u-m3u8/contents/m3u/"

EXTINF = re.compile(r"^#EXTINF[^,]*,(.*)$")
RTSP_HOST = re.compile(r"rtsp://([^/]+)/PLTV/[^/]+/(\d+)/(\d+)/")


def token() -> str | None:
    try:
        return open(TOKEN_FILE, encoding="utf-8").read().strip()
    except OSError:
        return None


def api_fetch(path: str, tok: str | None) -> str | None:
    url = DAZUI_API + urllib.parse.quote(path)
    headers = dict(UA, Accept="application/vnd.github.raw")
    if tok:
        headers["Authorization"] = f"Bearer {tok}"
    for _ in range(2):
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=30) as resp:
                return resp.read().decode("utf-8", "ignore")
        except Exception as exc:
            last = exc
    print(f"  [抓取失败] {path}: {last}", flush=True)
    return None


def web_fetch(url: str) -> str | None:
    try:
        req = urllib.request.Request(url, headers=UA)
        with urllib.request.urlopen(req, timeout=25) as resp:
            return resp.read().decode("utf-8", "ignore")
    except Exception as exc:
        print(f"  [抓取失败] {url}: {exc}", flush=True)
        return None


def parse(text: str) -> tuple[list[tuple[str, str]], list[tuple[str, str, str]]]:
    """拆成 http 单播 与 rtsp 两组。返回 (http条目, rtsp条目[x,host,id])。"""
    http, rtsp, title = [], [], ""
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("#EXTINF"):
            m = EXTINF.match(line)
            title = (m.group(1).strip() if m else "")[:24]
        elif line and not line.startswith("#") and title:
            low = line.lower()
            if low.startswith("http") and ".m3u8" in low:
                http.append((title, line))
            elif low.startswith("rtsp://"):
                m = RTSP_HOST.search(line)
                rtsp.append((title, (m.group(1) if m else ""), line))
            title = ""
    return http, rtsp


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--workers", type=int, default=60)
    ap.add_argument("--timeout", type=float, default=3.5)
    ap.add_argument("--no-probe", action="store_true")
    ap.add_argument("--root", default=os.path.dirname(SCRIPTS))
    args = ap.parse_args()
    tok = token()

    print("→ 抓取清单")
    pools: dict[str, dict] = {}
    for name, path in YONSM_LISTS:
        text = web_fetch(YONSM + path)
        if text:
            h, r = parse(text)
            pools[name] = {"http": h, "rtsp": r}

    listing = None
    try:
        headers = dict(UA, Accept="application/vnd.github+json")
        if tok:
            headers["Authorization"] = f"Bearer {tok}"
        req = urllib.request.Request(DAZUI_API, headers=headers)
        with urllib.request.urlopen(req, timeout=30) as resp:
            listing = json.loads(resp.read().decode())
    except Exception as exc:
        print(f"  [目录读取失败] {exc}")

    if listing:
        pick = [x["name"] for x in listing
                if x.get("name", "").lower().endswith((".m3u", ".m3u8"))
                and re.search("电信|河南", x["name"])
                and "组播" not in x["name"] and "rtp" not in x["name"].lower()]
        print(f"  imDazui 命中 {len(pick)} 份电信/河南单播清单")
        for fn in pick:
            text = api_fetch(fn, tok)
            if text:
                h, r = parse(text)
                pools[f"imDazui/{fn}"] = {"http": h, "rtsp": r}

    for name, pool in pools.items():
        print(f"  {name:<26} http {len(pool['http']):>4}  rtsp {len(pool['rtsp']):>4}")

    all_http: dict[str, set[str]] = {}
    for name, pool in pools.items():
        for _, u in pool["http"]:
            all_http.setdefault(u, set()).add(name)
    uniq = sorted(all_http)
    print(f"\n→ http 单播去重后 {len(uniq)} 条")

    report = {"built_at": datetime.now().strftime("%Y-%m-%d %H:%M"), "pools": {}, "detail": [],
              "rtsp_hosts": []}
    # rtsp 主机（用于改写实验）
    rh: dict[str, int] = {}
    for name, pool in pools.items():
        for _, host, _u in pool["rtsp"]:
            if host:
                rh[host] = rh.get(host, 0) + 1
    report["rtsp_hosts"] = sorted(rh.items(), key=lambda x: -x[1])

    if args.no_probe:
        json.dump(report, open(os.path.join(args.root, "output", "telecom-pools.json"), "w"),
                  ensure_ascii=False, indent=1)
        return 0

    res: dict[str, dict] = {}
    if uniq:
        print(f"→ 探活 {len(uniq)} 条，并发 {args.workers}")
        res = pipeline.probe_many(uniq, workers=args.workers, timeout=args.timeout,
                                 log=lambda m: print(m, flush=True))
    alive = [u for u in uniq if res.get(u, {}).get("ok")]
    print(f"→ 探活通过 {len(alive)} / {len(uniq)}")

    seg: dict[str, dict] = {}
    if alive:
        print(f"→ 验分片 {len(alive)} 条")
        with ThreadPoolExecutor(max_workers=24) as pool:
            for u, r in pool.map(lambda x: (x, measure.segment_check(x)), alive):
                seg[u] = r
    good = [u for u in alive if seg.get(u, {}).get("ok")]
    print(f"→ 验分片通过 {len(good)} / {len(alive)}")

    for name, pool in pools.items():
        urls = {u for _, u in pool["http"]}
        a = [u for u in urls if res.get(u, {}).get("ok")]
        g = [u for u in a if seg.get(u, {}).get("ok")]
        report["pools"][name] = {"http": len(urls), "rtsp": len(pool["rtsp"]),
                                  "alive": len(a), "verified": len(g)}
        print(f"  {name:<26} 单播{len(urls):>4}  通{len(a):>4}  真播{len(g):>4}  rtsp{len(pool['rtsp']):>4}")

    chs = json.load(open(os.path.join(args.root, "config", "channels.json"), encoding="utf-8"))
    matcher = Matcher(chs["channels"])
    titles: dict[str, set[str]] = {}
    for pool in pools.values():
        for t, u in pool["http"]:
            titles.setdefault(u, set()).add(t)
    for u in good:
        r = seg[u]
        report["detail"].append({
            "url": u,
            "pools": sorted(all_http[u]),
            "titles": sorted(titles.get(u, []))[:3],
            "channel": matcher.match(next(iter(titles.get(u, {""})), "")),
            "bps": r.get("bps", 0),
            "w": r.get("w") or 0, "h": r.get("h") or 0,
        })

    path = os.path.join(args.root, "output", "telecom-pools.json")
    json.dump(report, open(path, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print(f"\n→ 明细写入 {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
