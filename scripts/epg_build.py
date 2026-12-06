"""自建 EPG：从公开 XMLTV 里挑出我们清单用得到的频道，裁成一份小文件。

设计要点：
1. 输出的 <channel id> 直接用我们 config/channels.json 里的 name（CCTV1 / CCTV5P / 北京卫视4K），
   和 m3u 里的 tvg-id 严格一致，播放器才能对上；
2. 只保留能匹配上、且上游确实有节目数据的台，空壳一律不写，免得界面显示一排空白；
3. 上游没有的台（河南地市台为主）不生成占位——按第一期的口径，宁可空白也不放假数据；
4. 节目只保留 [-1 天, +3 天] 窗口，控制体积。
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from xml.sax.saxutils import escape

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))
import net  # noqa: E402

CFG = os.path.join(ROOT, "config", "channels.json")
OUT = os.path.join(ROOT, "output")
CACHE = os.path.join(ROOT, ".cache", "epg_source.xml")

# 主源 + 镜像；jsDelivr 国内直连快，raw 兜底
SOURCES = [
    "https://cdn.jsdelivr.net/gh/fanmingming/live@main/e.xml",
    "https://raw.githubusercontent.com/fanmingming/live/main/e.xml",
]

DASH = re.compile(r"[\s\-_·•\.]+")
SUFFIX = re.compile(r"(高清|超清|标清|蓝光|hd|fhd|4k|8k|超|plus)$")
KEEP_DAYS_BEFORE = 1
KEEP_DAYS_AFTER = 3

CST = timezone(timedelta(hours=8))


def norm(s: str) -> str:
    return DASH.sub("", (s or "").strip().lower())


def norm2(s: str) -> str:
    n = norm(s)
    prev = None
    while n != prev:
        prev = n
        n = SUFFIX.sub("", n)
    return n


def load_source(force: bool = False) -> bytes:
    """优先用 12 小时内的本地缓存，避免每次构建都下 6MB。"""
    if not force and os.path.exists(CACHE):
        age = time.time() - os.path.getmtime(CACHE)
        if age < 12 * 3600:
            print("用本地缓存的节目单源（%.1f 小时前）" % (age / 3600))
            return open(CACHE, "rb").read()
    last = ""
    for u in SOURCES:
        r = net.fetch(u, timeout=90, max_bytes=40 * 1024 * 1024)
        if r.ok and len(r.body) > 1024 * 1024:
            print("拉到 %s（%d KB）" % (u.split("/")[2], len(r.body) // 1024))
            os.makedirs(os.path.dirname(CACHE), exist_ok=True)
            open(CACHE, "wb").write(r.body)
            return r.body
        last = r.error or ("HTTP %s" % r.status)
        print("  失败 %s: %s" % (u.split("/")[2], last))
    if os.path.exists(CACHE):
        print("在线源全失败，退回旧缓存")
        return open(CACHE, "rb").read()
    raise SystemExit("拿不到节目单源：" + last)


def parse_channels(raw: bytes):
    """返回 {channel id: [display names]}"""
    out = {}
    for ev, el in ET.iterparse(_BytesIO(raw), events=("end",)):
        if el.tag == "channel":
            cid = el.get("id", "")
            if cid:
                out[cid] = [(d.text or "").strip() for d in el.findall("display-name")]
            el.clear()
    return out


def _BytesIO(raw: bytes):
    from io import BytesIO
    return BytesIO(raw)


def build_index(chan_names: dict) -> dict:
    """归一化名 -> channel id 集合；一级精确、二级去画质后缀。"""
    idx, idx2 = {}, {}
    for cid, names in chan_names.items():
        for n in [cid] + names:
            k = norm(n)
            if k:
                idx.setdefault(k, set()).add(cid)
            k2 = norm2(n)
            if k2:
                idx2.setdefault(k2, set()).add(cid)
    return {"exact": idx, "loose": idx2}


def match(cfg: dict, idx: dict) -> dict:
    """我们的频道名 -> 上游 channel id。同名多指向时不收，避免串台。"""
    result, conflicts = {}, []
    for ch in cfg["channels"]:
        cands = [ch["name"], ch.get("title", "")] + list(ch.get("aliases") or [])
        got = None
        for c in cands:
            for lookup in ("exact", "loose"):
                for k in (norm(c), norm2(c)):
                    if not k:
                        continue
                    ids = idx[lookup].get(k)
                    if ids:
                        got = sorted(ids)
                        break
                if got:
                    break
            if got:
                break
        if not got:
            continue
        if len(got) > 1:
            conflicts.append((ch["name"], got))
        result[ch["name"]] = got[0]
    return {"map": result, "conflicts": conflicts}


def main() -> int:
    cfg = json.load(open(CFG, encoding="utf-8"))
    raw = load_source()
    chan_names = parse_channels(raw)
    print("上游频道 %d 个" % len(chan_names))

    idx = build_index(chan_names)
    m = match(cfg, idx)
    mapping = m["map"]
    print("名字匹配上 %d 个" % len(mapping))
    for n, ids in m["conflicts"][:5]:
        print("  多义 %s -> %s（取第一个）" % (n, ids))

    # 反向：上游 id -> 我们的频道名（一个 id 可能被多个台共用，如 4K 与普通版）
    id_to_ours = {}
    for ours, cid in mapping.items():
        id_to_ours.setdefault(cid, []).append(ours)

    now = datetime.now(CST)
    lo = (now - timedelta(days=KEEP_DAYS_BEFORE)).strftime("%Y%m%d%H%M%S")
    hi = (now + timedelta(days=KEEP_DAYS_AFTER)).strftime("%Y%m%d%H%M%S")

    programmes = {cid: [] for cid in id_to_ours}
    total = 0
    for ev, el in ET.iterparse(_BytesIO(raw), events=("end",)):
        if el.tag != "programme":
            continue
        cid = el.get("channel", "")
        if cid in programmes:
            s = (el.get("start") or "")[:14]
            if lo <= s <= hi:
                title = (el.findtext("title") or "").strip()
                desc = (el.findtext("desc") or "").strip()
                programmes[cid].append((el.get("start", ""), el.get("stop", ""), title, desc))
                total += 1
        el.clear()

    # 只留下真有节目的；上游同一档偶尔会重复出现（实测 CCTV1 的 00:58 生活圈有两条），
    # 按开始时间去重，否则播放器列表里会出现两个一模一样的条目
    alive = {}
    for cid, v in programmes.items():
        if not v:
            continue
        seen, uniq = set(), []
        for row in sorted(v, key=lambda x: x[0]):
            if row[0] in seen:
                continue
            seen.add(row[0])
            uniq.append(row)
        alive[cid] = uniq
        total -= len(v) - len(uniq)
    dead = [cid for cid in programmes if not programmes[cid]]

    logo_base = cfg.get("logo_base", "")
    ch_by_name = {c["name"]: c for c in cfg["channels"]}

    out = ['<?xml version="1.0" encoding="UTF-8"?>',
           '<tv generator-info-name="henan-iptv-epg">']

    # 我们的台 -> 节目；同一个上游 id 被多个台共用时，各写一份 channel 声明
    written = 0
    for cid, ours_list in id_to_ours.items():
        if cid not in alive:
            continue
        for ours in ours_list:
            ch = ch_by_name.get(ours, {})
            out.append('  <channel id="%s">' % escape(ours))
            out.append('    <display-name>%s</display-name>' % escape(ch.get("title") or ours))
            if ch.get("logo") and logo_base:
                out.append('    <icon src="%s"/>' % escape(logo_base + ch["logo"]))
            out.append('  </channel>')
            written += 1

    for cid, ours_list in id_to_ours.items():
        if cid not in alive:
            continue
        for start, stop, title, desc in sorted(alive[cid]):
            for ours in ours_list:
                out.append('  <programme start="%s" stop="%s" channel="%s">' % (start, stop, escape(ours)))
                out.append('    <title lang="zh">%s</title>' % escape(title or "节目"))
                if desc:
                    out.append('    <desc lang="zh">%s</desc>' % escape(desc[:200]))
                out.append('  </programme>')
    out.append("</tv>")

    os.makedirs(OUT, exist_ok=True)
    dst = os.path.join(OUT, "epg.xml")
    text = "\n".join(out) + "\n"
    open(dst, "w", encoding="utf-8", newline="\n").write(text)

    size = len(text.encode("utf-8"))
    print("\n产物 output/epg.xml  %.2f MB" % (size / 1024 / 1024))
    print("覆盖频道 %d 个（占我们 %d 台的 %.0f%%），节目 %d 条，时间窗 %s ~ %s"
          % (written, len(cfg["channels"]), written / len(cfg["channels"]) * 100, total,
             now.strftime("%m-%d"), (now + timedelta(days=KEEP_DAYS_AFTER)).strftime("%m-%d")))
    if dead:
        print("上游有声明但没节目、已跳过：%s" % ", ".join(dead[:8]))
    unmatched = [c["name"] for c in cfg["channels"] if c["name"] not in mapping]
    print("上游没有的台：%d 个（河南地市台为主，按第一期口径留空）" % len(unmatched))

    # 统计文件给 CI 和排查用
    stat = {
        "updated": now.strftime("%Y-%m-%d %H:%M"),
        "channels": written,
        "programmes": total,
        "bytes": size,
        "window": [now.strftime("%Y-%m-%d"), (now + timedelta(days=KEEP_DAYS_AFTER)).strftime("%Y-%m-%d")],
        "unmatched": len(unmatched),
    }
    json.dump(stat, open(os.path.join(OUT, "epg.json"), "w", encoding="utf-8"),
              ensure_ascii=False, indent=2)
    return 0


if __name__ == "__main__":
    sys.exit(main())
