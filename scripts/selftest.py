"""离线自检：不联网，只验产物结构与几条硬规则。

为什么需要：CI 现在只在改配置时才构建，构建完只是「跑通了」，没人检查产物本身对不对。
这个脚本把「肉眼检查」固化成断言，改完配置跑一遍就知道有没有把订阅改坏。

用法：python scripts/selftest.py
退出码 0 = 全过；1 = 有问题（问题逐条打印）。
"""
from __future__ import annotations

import json
import os
import re
import sys
import urllib.parse

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUTPUT = os.path.join(ROOT, "output")
CATCHUP_HOST = "222.85.69.6"
ATTR = re.compile(r'([A-Za-z0-9\-_]+)="([^"]*)"')


def parse_m3u(path: str) -> list[dict]:
    items, meta = [], None
    for raw in open(path, encoding="utf-8"):
        line = raw.strip()
        if not line:
            continue
        if line.startswith("#EXTINF"):
            meta = dict(ATTR.findall(line))
        elif not line.startswith("#") and meta is not None:
            items.append({"url": line, **meta})
            meta = None
    return items


def sig(url: str) -> tuple:
    p = urllib.parse.urlsplit(url)
    return (p.netloc, p.path)


def main() -> int:
    problems: list[str] = []
    channels = json.load(open(os.path.join(ROOT, "config", "channels.json"),
                              encoding="utf-8"))["channels"]
    want = [c["name"] for c in channels]

    tracks = {}
    for name in ("a", "c", "d", "g", "f"):
        path = os.path.join(OUTPUT, f"{name}.m3u")
        if not os.path.exists(path):
            problems.append(f"{name}.m3u 不存在")
            continue
        tracks[name] = parse_m3u(path)

    if problems:
        print("\n".join("  ✗ " + p for p in problems))
        return 1

    # 1. 频道表与主轨一一对应
    a_ids = {i.get("tvg-id") for i in tracks["a"]}
    missing = [n for n in want if n not in a_ids]
    extra = [i for i in a_ids if i not in want]
    if missing:
        problems.append(f"a.m3u 缺频道 {len(missing)} 个：{'、'.join(missing[:8])}")
    if extra:
        problems.append(f"a.m3u 出现频道表之外的 tvg-id：{'、'.join(extra[:8])}")
    if len(tracks["a"]) != len(want):
        problems.append(f"a.m3u 条目 {len(tracks['a'])} ≠ 频道表 {len(want)}")

    # 2. a + c + d + g 的线路并集必须等于 f
    split = {sig(i["url"]) for k in ("a", "c", "d", "g") for i in tracks[k]}
    multi = {sig(i["url"]) for i in tracks["f"]}
    if split - multi:
        problems.append(f"只有分轨有、f 里没有的线路 {len(split - multi)} 条")
    if multi - split:
        problems.append(f"只有 f 有、分轨没有的线路 {len(multi - split)} 条")

    # 3. 线路不重复：同一路流（host+path）在任何一轨里只能出现一次
    seen, dup = set(), []
    for k in ("a", "c", "d", "g", "f"):
        for i in tracks[k]:
            if k == "f":
                continue
            s = sig(i["url"])
            if s in seen:
                dup.append(i["url"])
            seen.add(s)
    if dup:
        problems.append(f"分轨里重复出现同一路流 {len(dup)} 条，例如 {dup[0]}")

    # 4. 回看参数只能出现在支持时移的节点上，且那边的线路必须带
    for k in ("a", "c", "d", "g", "f"):
        for i in tracks[k]:
            has = "catchup-source" in i
            should = CATCHUP_HOST in i["url"]
            if has and not should:
                problems.append(f"{k}.m3u 给不支持的节点挂了回看：{i['url']}")
            if should and not has:
                problems.append(f"{k}.m3u 漏挂回看：{i['url']}")

    # 5. 第 N 条轨的频道必须是第 N-1 条轨的子集（否则播放器里会只有 3/4 没有 1/4）
    for prev, cur in (("a", "c"), ("c", "d"), ("d", "g")):
        p_ids = {i.get("tvg-id") for i in tracks[prev]}
        c_ids = {i.get("tvg-id") for i in tracks[cur]}
        if not c_ids <= p_ids:
            problems.append(f"{cur}.m3u 有 {prev}.m3u 没有的频道：{'、'.join(sorted(c_ids - p_ids)[:5])}")

    # 6. 节目单里的 channel id 必须在主轨里出现，否则是一份没人用的孤儿节目单
    epg_path = os.path.join(OUTPUT, "epg.xml")
    if os.path.exists(epg_path):
        ids = set(re.findall(r'<channel id="([^"]+)"', open(epg_path, encoding="utf-8").read()))
        orphan = sorted(ids - a_ids)
        if orphan:
            problems.append(f"epg.xml 有 {len(orphan)} 个频道不在订阅里：{'、'.join(orphan[:5])}")

    counts = "  ".join(f"{k}:{len(v)}" for k, v in tracks.items())
    if problems:
        print(f"自检未通过（{counts}）")
        for p in problems:
            print("  ✗ " + p)
        return 1
    print(f"自检通过（{counts}）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
