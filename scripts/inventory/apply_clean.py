#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""按用户圈定结果清洗：删 51 个台，4 个台砍到 2 条线，其余不动。

输出：
  output/clean-list.md   清洗后频道 / 条数 / 号
  output/clean.m3u       清洗后的 1080p+ 播放列表
"""
import json
import os
import re
import sys
from collections import defaultdict

sys.stdout.reconfigure(encoding="utf-8")
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from gen_report import load_names, load_p2  # noqa: E402

MEAS = os.path.join(ROOT, ".cache", "scanall", "meas.jsonl")

DROP = {
    # 县级台，除叶县
    "义马电视台", "兰考电视台", "内黄综合", "原阳电视台", "太康电视台", "巩义电视台",
    "延津电视台", "新密电视台", "新蔡一套", "新郑电视台", "林州电视台", "永城电视台",
    "汤阴电视台", "滑县TV1", "登封电视台", "祥符电视台", "禹州电视台", "获嘉电视台",
    "襄城电视台", "西华电视台", "邓州电视台", "长垣综合频道",
    # 健康
    "健康河南融媒", "大象健康河南",
    # 付费专业
    "东方财经", "中国天气", "动漫秀场", "四海钓鱼", "快乐垂钓", "法治天地", "游戏风云",
    "生活时尚", "财富天下", "都市剧场", "金色学堂", "金鹰卡通", "金鹰纪实", "乐游",
    "乐游频道", "北京纪实科教", "国学", "国学频道", "收藏天下", "文物宝库", "纪实科教",
    "NEWTV超级电视剧",
    # 代号台
    "PYXTV综合", "TV-1", "XATV综合频道", "新闻", "新闻综合1", "新闻综合2",
}

TRIM2 = {"大美河南", "新闻综合", "郑州新闻综合", "综合"}
KEEP4 = {"CCTV-1 综合", "CCTV-5+ 体育赛事"}

ALIAS = {"CCTV-1": "CCTV-1 综合", "CCTV1": "CCTV-1 综合", "CCTV5+": "CCTV-5+ 体育赛事",
         "CCTV16 4K": "CCTV-16 奥林匹克4K", "CCTV-4K": "CCTV-4K 超高清"}


def main():
    names = load_names()
    p2 = load_p2()
    alias = {}
    try:
        cj = json.load(open(os.path.join(ROOT, "config", "channels.json"), encoding="utf-8"))
        for c in cj.get("channels", []):
            if c.get("name") and c.get("title"):
                alias[c["name"]] = c["title"]
    except Exception:
        pass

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

    def canon(nm):
        parts = [p for p in nm.split("/") if p]
        cand = []
        for p in parts:
            q = ALIAS.get(p) or alias.get(p, p)
            if q not in cand:
                cand.append(q)
        return max(cand, key=len) if cand else nm

    rows = [json.loads(l) for l in open(MEAS, encoding="utf-8", errors="ignore") if l.strip()]
    hd = [r for r in rows if r.get("ok") and (r.get("h") or 0) >= 1000]

    by, dropped = defaultdict(list), 0
    for r in hd:
        nm = name_of(r)
        if not nm:
            continue
        nm = canon(nm)
        if nm in DROP:
            dropped += 1
            continue
        by[nm].append(r)

    def pick2(ls):
        """保留 1 条 69.6（能回看）+ 1 条画质最好的备线。"""
        a = [x for x in ls if x["host"] == "A"]
        b = [x for x in ls if x["host"] != "A"]
        out = []
        if a:
            out.append(max(a, key=lambda x: ((x.get("h") or 0), (x.get("bps") or 0))))
        if b:
            out.append(max(b, key=lambda x: ((x.get("h") or 0), (x.get("bps") or 0))))
        if len(out) < 2:
            for x in sorted(ls, key=lambda x: ((x.get("h") or 0), (x.get("bps") or 0)), reverse=True):
                if x not in out:
                    out.append(x)
                if len(out) == 2:
                    break
        return out

    for nm in list(by):
        if nm in TRIM2:
            by[nm] = pick2(by[nm])

    total = sum(len(v) for v in by.values())
    lines = ["# 清洗后清单", "",
             "删除 %d 个台 / %d 条线路；%s 各砍到 2 条；%s 保留 4 条。" % (
                 len(DROP), dropped, "、".join(sorted(TRIM2)), "、".join(sorted(KEEP4))),
             "", "共 %d 个频道、%d 条 1080p 及以上线路。" % (len(by), total), "",
             "| 频道名 | 条数 | 号 |", "|---|---|---|"]
    for nm in sorted(by, key=lambda x: (-len(by[x]), x)):
        lines.append("| %s | %d | %s |" % (nm, len(by[nm]), "、".join(sorted(str(r["id"]) for r in by[nm]))))
    open(os.path.join(ROOT, "output", "clean-list.md"), "w", encoding="utf-8", newline="\n").write("\n".join(lines) + "\n")

    m3u = ["#EXTM3U"]
    for nm in sorted(by, key=lambda x: (-len(by[x]), x)):
        for i, r in enumerate(sorted(by[nm], key=lambda x: ((x.get("h") or 0), (x.get("bps") or 0)), reverse=True)):
            extra = ""
            if r["host"] == "A":
                extra = ' catchup="append" catchup-days="7" catchup-source="?playseek=${(b)yyyyMMddHHmmss}-${(e)yyyyMMddHHmmss}"'
            label = nm if i == 0 else "%s 线路%d" % (nm, i + 1)
            m3u.append('#EXTINF:-1 tvg-name="%s" group-title="高清扫源"%s,%s' % (nm, extra, label))
            m3u.append(r["url"])
    open(os.path.join(ROOT, "output", "clean.m3u"), "w", encoding="utf-8", newline="\n").write("\n".join(m3u) + "\n")

    print("删除 %d 台 / %d 条；剩余 %d 个频道 / %d 条" % (len(DROP), dropped, len(by), total))
    for nm in sorted(by, key=lambda x: -len(by[x]))[:8]:
        print("   %-14s %d" % (nm, len(by[nm])))


if __name__ == "__main__":
    main()
