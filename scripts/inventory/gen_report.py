#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把扫描结果整理成「每频道几条高清线」的清单 + 一条全高清播放列表。"""
import json
import os
import re
import sys
from collections import defaultdict

sys.stdout.reconfigure(encoding="utf-8")
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
MEAS = os.path.join(ROOT, ".cache", "scanall", "meas.jsonl")


def load_names():
    names = {}
    for fn in os.listdir(os.path.join(ROOT, "config")):
        if not fn.endswith((".m3u", ".m3u8")):
            continue
        nm = None
        for line in open(os.path.join(ROOT, "config", fn), encoding="utf-8", errors="ignore"):
            line = line.strip()
            if line.startswith("#EXTINF"):
                m = re.search(r",([^,]*)$", line)
                nm = m.group(1).strip() if m else None
                continue
            if not line.startswith("http"):
                continue
            m = re.search(r"/224/(\d+)/", line)
            if m:
                names.setdefault(("A", m.group(1)), set()).add(nm)
                continue
            m = re.search(r"/PLTV(\d)/(\d+)/", line)
            if m:
                names.setdefault(("B", m.group(2)), set()).add(nm)
            if m:
                names.setdefault(("B%d" % int(m.group(1)), m.group(2)), set()).add(nm)
    return names


def load_p2():
    p = os.path.join(ROOT, "config", "p2-names.json")
    try:
        d = json.load(open(p, encoding="utf-8"))
    except Exception:
        return {}
    return {k: v for k, v in d.items() if not k.startswith("_")}


def host_tag(r):
    if r["host"] == "A":
        return "69.6"
    return "81.15-P%d" % r["prefix"]


def main():
    rows = [json.loads(l) for l in open(MEAS, encoding="utf-8", errors="ignore") if l.strip()]
    names = load_names()
    p2 = load_p2()
    live = [r for r in rows if r.get("ok")]
    hd = [r for r in live if (r.get("h") or 0) >= 1000]

    def name_of(r):
        if r["host"] == "B" and r.get("prefix") == 2 and p2.get(str(r["id"])):
            return p2[str(r["id"])]
        if r["host"] == "A":
            s = names.get(("A", str(r["id"])))
        else:
            s = names.get(("B%d" % r["prefix"], str(r["id"]))) or names.get(("B", str(r["id"])))
        if not s:
            return None
        s = sorted(x for x in s if x)
        return "/".join(s) if s else None

    subscribed = set()
    a3 = os.path.join(ROOT, "output", "a.m3u")
    if os.path.exists(a3):
        for line in open(a3, encoding="utf-8", errors="ignore"):
            if line.startswith("#EXTINF"):
                m = re.search(r",([^,]*)$", line.strip())
                if m:
                    subscribed.add(m.group(1).strip())
    # channels.json 里 name 是内部短名、title 是订阅里的显示名，两边要对上
    alias, titles = {}, set()
    try:
        cj = json.load(open(os.path.join(ROOT, "config", "channels.json"), encoding="utf-8"))
        for c in cj.get("channels", []):
            if c.get("name") and c.get("title"):
                alias[c["name"]] = c["title"]
                titles.add(c["title"])
    except Exception:
        pass
    # 清单里各文件叫法不统一，这几组手工并一下
    manual = {
        "CCTV-1": "CCTV-1 综合",
        "CCTV1": "CCTV-1 综合",
        "CCTV5+": "CCTV-5+ 体育赛事",
        "CCTV16 4K": "CCTV-16 奥林匹克4K",
        "CCTV-4K": "CCTV-4K 超高清",
        "CCTV-16 奥林匹克4K": "CCTV-16 奥林匹克4K",
    }

    def in_sub(nm: str) -> bool:
        for part in nm.split("/"):
            if part in subscribed or alias.get(part) in subscribed:
                return True
        return False

    def canon(nm: str) -> str:
        """把 CCTV1 / CCTV-1 / CCTV-1 综合 这类同台不同写法并成一个名字。"""
        parts = [p for p in nm.split("/") if p]
        cand = []
        for p in parts:
            q = manual.get(p) or alias.get(p, p)
            if q not in cand:
                cand.append(q)
        if not cand:
            return nm
        hit = [c for c in cand if c in titles]
        if hit:
            return max(hit, key=len)
        return max(cand, key=len)

    by = defaultdict(list)
    unknown = []
    for r in hd:
        nm = name_of(r)
        if nm:
            by[canon(nm)].append(r)
        else:
            unknown.append(r)

    def best(ls):
        return max(ls, key=lambda x: ((x.get("h") or 0), (x.get("bps") or 0)))

    out = ["# 河南电信专网 1080p 以上线路全量清单", "",
           "扫描时间：2026-12-06　平台：222.85.69.6（PLTV 回看节点）、222.85.81.15:6060（PLTV1/PLTV2）",
           "",
           "| 项 | 数 |", "|---|---|",
           "| 号段探测命中（返回有效 master） | %d |" % len(rows),
           "| 真实可播 | %d |" % len(live),
           "| 1080p 及以上 | %d |" % len(hd),
           "| 其中 4K | %d |" % sum(1 for r in hd if (r.get("h") or 0) >= 2000),
           "| 涉及已识别频道 | %d |" % len(by),
           "| 新发现未识别号 | %d |" % len(unknown),
           ""]

    # 概览表
    out += ["## 一、每频道高清线路条数", "",
            "| 频道 | 1080p+ 条数 | 4K 条数 | 最高画质 | 最高码率 | 在当前订阅 |",
            "|---|---|---|---|---|---|"]
    for nm in sorted(by, key=lambda x: (-len(by[x]), x)):
        ls = by[nm]
        b = best(ls)
        out.append("| %s | %d | %d | %dx%d | %.1f Mbps | %s |" % (
            nm, len(ls), sum(1 for r in ls if (r.get("h") or 0) >= 2000),
            b.get("w") or 0, b.get("h") or 0, (b.get("bps") or 0) / 1e6,
            "是" if in_sub(nm) else "否"))
    out.append("")

    # 明细
    out += ["## 二、逐条明细", "", "标记说明：`69.6` 支持 7 天回看；`81.15-P1/P2` 不支持回看。", ""]
    for nm in sorted(by, key=lambda x: (-len(by[x]), x)):
        out.append("### %s（%d 条）" % (nm, len(by[nm])))
        out.append("")
        for r in sorted(by[nm], key=lambda x: (-(x.get("h") or 0), -(x.get("bps") or 0))):
            out.append("- `%s` %dx%d %s %.1f Mbps %s ms — %s" % (
                host_tag(r), r.get("w") or 0, r.get("h") or 0, r.get("codec") or "-",
                (r.get("bps") or 0) / 1e6, r.get("ms") or 0, r["url"]))
        out.append("")

    if unknown:
        p1 = {r["id"]: r for r in rows if r["host"] == "B" and r.get("prefix") == 1}
        out += ["## 三、新发现未识别号（%d 条）" % len(unknown), "",
                "这些号在现有清单里没有对应台名，能播且是高清，需人工认台。", ""]
        for r in sorted(unknown, key=lambda x: (-(x.get("h") or 0), -(x.get("bps") or 0))):
            guess = "-"
            out.append("- `%s` #%s %dx%d %s %.1f Mbps %s — %s" % (
                host_tag(r), r["id"], r.get("w") or 0, r.get("h") or 0,
                r.get("codec") or "-", (r.get("bps") or 0) / 1e6, guess, r["url"]))
        out.append("")

    p = os.path.join(ROOT, "output", "hd-inventory.md")
    open(p, "w", encoding="utf-8", newline="\n").write("\n".join(out))

    # 全高清播放列表
    m3u = ["#EXTM3U"]
    for nm in sorted(by, key=lambda x: (-len(by[x]), x)):
        for i, r in enumerate(sorted(by[nm], key=lambda x: (-(x.get("h") or 0), -(x.get("bps") or 0)))):
            label = nm if i == 0 else "%s 线路%d" % (nm, i + 1)
            extra = ""
            if r["host"] == "A":
                extra = ' catchup="append" catchup-days="7" catchup-source="?playseek=${(b)yyyyMMddHHmmss}-${(e)yyyyMMddHHmmss}"'
            m3u.append('#EXTINF:-1 tvg-name="%s" group-title="高清扫源"%s,%s' % (nm, extra, label))
            m3u.append(r["url"])
    pm = os.path.join(ROOT, "output", "hd-all.m3u")
    open(pm, "w", encoding="utf-8", newline="\n").write("\n".join(m3u) + "\n")

    print("频道 %d 个 / 线路 %d 条 / 未识别 %d 条" % (len(by), len(hd), len(unknown)))
    print("→", p)
    print("→", pm)

    # 纯清单：频道名 / 1080p 以上线路数
    cnt = ["# 频道 · 1080p 以上线路数", "",
           "共 %d 个频道、%d 条 1080p 及以上线路。" % (len(by), len(hd)), "",
           "| 频道名 | 1080p+ 条数 | 其中 4K | 号 |", "|---|---|---|---|"]
    for nm in sorted(by, key=lambda x: (-len(by[x]), x)):
        ls = by[nm]
        nos = "、".join(sorted(str(r["id"]) for r in ls))
        cnt.append("| %s | %d | %d | %s |" % (nm, len(ls), sum(1 for r in ls if (r.get("h") or 0) >= 2000), nos))
    pc = os.path.join(ROOT, "output", "channel-hd-count.md")
    open(pc, "w", encoding="utf-8", newline="\n").write("\n".join(cnt) + "\n")
    print("→", pc)


if __name__ == "__main__":
    main()
