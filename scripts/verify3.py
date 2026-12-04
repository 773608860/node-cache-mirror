"""三级校验：判断一条直播源是不是「真能用、真高清」。

为什么不能只测 HTTP 200：
    很多源的 index.m3u8 返回 200，但里面指向的分片早就 404 了；
    也有源列表正常、分片能下，但其实是 720p 硬标成 4K。
    这两种在播放器里都表现为「加进去全是黑屏」，属于假可用。

三级分别是：
    L1  主地址：HTTP 200 且响应里有 #EXTM3U
    L2  节目单：如果拿到的是 master（含 EXT-X-STREAM-INF），跟进去拿子列表，
               子列表必须有 #EXTINF 和 TARGETDURATION（说明是真 HLS 直播）
    L3  真实分片：取列表里最后一个分片（最新的那个），跟随 302，
               校验首字节 0x47（TS 包）或 ftyp（fMP4），
               并按 EXTINF 时长折算码率，判断是不是真高清

任何一级失败即整条判为不可用——宁可少，不要假。

用法：
    python scripts/verify3.py                 # 校验 config/official.json 里的候选 + 从上游自动发现
    python scripts/verify3.py --no-discover   # 只校验手工清单
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from urllib.parse import urljoin

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import net  # noqa: E402

OK_BPS = {"4k": 5_000_000, "1080p": 2_000_000, "any": 800_000}


def _clean(u: str) -> str:
    """上游常把多条地址用 '#' 拼成一条（播放器专用的多源语法），这里只保留第一条。"""
    u = u.strip()
    if "#http" in u:
        u = u.split("#http")[0]
    return u.strip()


def _parse_pairs(text: str) -> list[dict]:
    """从 m3u 文本里抽 (频道名, url) 对，忽略其它行。"""
    out, name = [], ""
    for line in text.splitlines():
        s = line.strip()
        if not s:
            continue
        if s.upper().startswith("#EXTINF"):
            name = s.rsplit(",", 1)[-1].strip() if "," in s else ""
            g = re.search(r'group-title="([^"]*)"', s)
            grp = g.group(1) if g else ""
            out.append({"name": name, "group": grp, "url": "", "_pending": True})
            continue
        if s.startswith("#"):
            continue
        if re.match(r"^[a-z]+://", s, re.I) and out and out[-1].get("_pending"):
            out[-1]["url"] = _clean(s)
            out[-1].pop("_pending", None)
    return [x for x in out if x.get("url") and x.get("name")]


def _segments(playlist: str) -> list[str]:
    return [s.strip() for s in playlist.splitlines()
            if s.strip() and not s.strip().startswith("#")]


def _durations(playlist: str) -> list[float]:
    vals = re.findall(r"#EXTINF:\s*([\d.]+)", playlist)
    return [float(v) for v in vals if v.replace(".", "").isdigit()]


def verify(url: str, want: str = "any", timeout: float = 8.0) -> dict:
    """执行三级校验，返回结构化结论。"""
    r = {"url": url, "level": 0, "ok": False, "reason": "", "bps": 0,
         "segments": 0, "seg_ms": 0, "seg_bytes": 0, "proto": ""}

    # ---------- L1 ----------
    base = net.fetch(url, timeout=timeout, max_bytes=128 * 1024, budget=timeout)
    if not base.ok:
        r["reason"] = f"L1 {base.error or base.status}"
        return r
    head = base.text.lstrip()
    if "#EXTM3U" not in head[:256]:
        r["reason"] = "L1 不是 m3u8（可能是错误页或非 HLS 流）"
        return r
    r["level"] = 1

    # ---------- L2 ----------
    playlist, cur_url = base.text, url
    if "#EXT-X-STREAM-INF" in playlist:
        variants = _segments(playlist)
        if not variants:
            r["reason"] = "L2 master 里没有子列表"
            return r
        cur_url = urljoin(url, variants[0])
        sub = net.fetch(cur_url, timeout=timeout, max_bytes=256 * 1024, budget=timeout)
        if not sub.ok or "#EXTINF" not in sub.text:
            r["reason"] = f"L2 子列表不可用 {sub.error or sub.status}"
            return r
        playlist = sub.text
    if "#EXTINF" not in playlist or "#EXT-X-TARGETDURATION" not in playlist:
        r["reason"] = "L2 不像直播列表（缺 EXTINF/TARGETDURATION）"
        return r
    segs = _segments(playlist)
    if not segs:
        r["reason"] = "L2 列表里没有分片"
        return r
    r["level"] = 2
    r["segments"] = len(segs)

    # ---------- L3：取最后一个（最新）分片 ----------
    seg_url = urljoin(cur_url, segs[-1])
    durs = _durations(playlist)
    dur = durs[-1] if durs else 0
    seg = net.fetch(seg_url, timeout=timeout + 4, max_bytes=8 * 1024 * 1024,
                    budget=timeout + 6)
    if not seg.ok:
        r["reason"] = f"L3 分片不可用 {seg.error or seg.status}"
        return r
    body = seg.body
    if len(body) < 32 * 1024:
        r["reason"] = f"L3 分片过小（{len(body)}B），多半不是视频"
        return r
    sig = body[:16]
    if sig[0:1] == b"\x47":
        r["proto"] = "TS"
    elif b"ftyp" in body[:64] or sig[4:8] == b"ftyp":
        r["proto"] = "fMP4"
    else:
        r["reason"] = f"L3 分片不是 TS/fMP4（首字节 {sig[:4].hex()}）"
        return r

    r["level"] = 3
    r["seg_bytes"] = len(body)
    r["seg_ms"] = seg.ms
    if dur > 0:
        r["bps"] = int(len(body) * 8 / dur)
    r["ok"] = bool(r["bps"] >= OK_BPS.get(want, OK_BPS["any"]))
    if not r["ok"]:
        r["reason"] = f"L3 码率 {r['bps'] / 1e6:.1f}Mbps 低于 {want} 门槛"
    return r


def discover(sources: list[dict], domains: list[str], log=print) -> list[dict]:
    """从上游 m3u 里捞出域名属于官方 CDN 白名单的条目。"""
    found: dict[str, dict] = {}
    for src in sources:
        text = net.fetch_text(src["url"], timeout=25)
        if not text:
            log(f"[发现] {src['name']} 抓取失败，跳过")
            continue
        pairs = _parse_pairs(text)
        hit = 0
        for p in pairs:
            host = re.sub(r"^[a-z]+://", "", p["url"], flags=re.I).split("/")[0].split(":")[0].lower()
            if any(host.endswith(d) for d in domains):
                key = f"{p['name']}|{p['url']}"
                if key not in found:
                    found[key] = {**p, "from": src["name"]}
                    hit += 1
        log(f"[发现] {src['name']}：{len(pairs)} 条 → 官方域名命中 {hit} 条")
    return list(found.values())


def main() -> int:
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default=root)
    ap.add_argument("--workers", type=int, default=16)
    ap.add_argument("--timeout", type=float, default=8.0)
    ap.add_argument("--no-discover", action="store_true", help="只校验手工清单，不扫上游")
    args = ap.parse_args()

    cfg_path = os.path.join(args.root, "config", "official.json")
    with open(cfg_path, encoding="utf-8") as f:
        cfg = json.load(f)

    candidates: list[dict] = []
    for name, urls in cfg.get("manual", {}).items():
        for u in urls:
            candidates.append({"name": name, "url": _clean(u), "from": "manual"})

    if not args.no_discover:
        candidates += discover(cfg.get("discover_sources", []), cfg["official_domains"])

    # 只保留目标频道（央视 / 卫视 / 4K），地方台在公开 CDN 上一大堆，会把列表淹掉
    uniq = list(candidates)
    nf = cfg.get("name_filter")
    if nf:
        import re as _re
        pat = _re.compile(nf)
        before = len(uniq)
        uniq = [c for c in uniq if pat.search(c["name"])]
        print(f"按频道白名单过滤：{before} → {len(uniq)} 条")

    # 去重
    seen, uniq2 = set(), []
    for c in uniq:
        if c["url"] not in seen:
            seen.add(c["url"])
            uniq2.append(c)
    uniq = uniq2
    print(f"待校验 {len(uniq)} 条（手工 {len(cfg.get('manual', {}))} 个频道 + 自动发现）")

    results = []
    t0 = time.time()
    with ThreadPoolExecutor(max_workers=args.workers) as ex:
        futs = {ex.submit(verify, c["url"], _want(c["name"]), args.timeout): c for c in uniq}
        for i, fu in enumerate(as_completed(futs), 1):
            c = futs[fu]
            v = fu.result()
            results.append({**c, **v})
            if i % 10 == 0 or i == len(uniq):
                print(f"  校验 {i}/{len(uniq)}")
    print(f"校验完成，用时 {time.time() - t0:.1f}s")

    ok = [r for r in results if r["ok"]]
    print(f"\n通过三级校验: {len(ok)} / {len(results)}")
    for r in sorted(ok, key=lambda x: -x["bps"])[:25]:
        print(f"  {r['name']:<22} {r['bps'] / 1e6:>6.1f} Mbps  {r['proto']:<5} "
              f"分片 {r['seg_bytes'] / 1024:.0f}KB/{r['seg_ms']}ms  [{r['from']}]")

    # 输出产物
    out_dir = os.path.join(args.root, "output")
    os.makedirs(out_dir, exist_ok=True)
    stamp = time.strftime("%Y-%m-%d %H:%M", time.localtime())

    # 同一频道可能被多个上游重复收录，按码率取前 2 条做回退，其余丢弃
    by_name: dict[str, list[dict]] = {}
    for r in sorted(ok, key=lambda x: -x["bps"]):
        bucket = by_name.setdefault(r["name"], [])
        if len(bucket) < 2 and all(b["url"] != r["url"] for b in bucket):
            bucket.append(r)

    def _group(name: str) -> str:
        if _want(name) == "4k":
            return "4K·官方CDN"
        return "央视频道" if name.upper().startswith("CCTV") else "卫视频道"

    lines = [f'#EXTM3U x-tvg-url="https://epg.112114.xyz/pp.xml"',
             f"# 官方 CDN 轨 · 三级校验通过 {len(ok)} 条 / 去重后 {sum(len(v) for v in by_name.values())} 条 · 生成 {stamp}",
             "# 校验：主列表 200 → 节目单含 EXTINF → 真实分片为 TS/fMP4 且码率达标（4K ≥5Mbps）"]
    for name, items in sorted(by_name.items()):
        for it in items:
            lines.append(
                f'#EXTINF:-1 tvg-name="{name}" group-title="{_group(name)}",{name}')
            lines.append(it["url"])
    playlist_path = os.path.join(out_dir, "official-4k.m3u")
    with open(playlist_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")

    with open(os.path.join(out_dir, "official-verify.json"), "w", encoding="utf-8") as f:
        json.dump({"generated_at": stamp, "total": len(results),
                   "passed": len(ok), "items": results}, f, ensure_ascii=False, indent=1)

    print(f"\n已写出: {playlist_path}")
    print(f"已写出: {os.path.join(out_dir, 'official-verify.json')}")
    return 0


def _want(name: str) -> str:
    n = name.upper()
    if "4K" in n or "8K" in n or "2160" in n:
        return "4k"
    if "高清" in n or "1080" in n:
        return "1080p"
    return "any"


if __name__ == "__main__":
    sys.exit(main())

