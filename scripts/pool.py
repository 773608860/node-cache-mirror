"""多运营商池构建器：把各家运营商给的原始清单，整成标准 m3u + manifest。

为什么不塞进 pipeline.py
------------------------
pipeline 是给电信专网设计的：探活、验分片、排线路、算码率，全都要能真实连上。
但移动/联通的地址只在各自网内可达，本机（电信）一条都测不了，走 pipeline 只会
把整池判成死链。所以这两池是「零验证」的候选池，逻辑完全不同，单独放一个文件。

职责边界
--------
  电信池  → pipeline.py 产出，实测验证，标 verified=true
  移动池  → 本脚本产出，服务端无法验证，标 verified=false，靠客户端首测筛
  联通池  → 仅记录元信息（当前是 RTSP，App 播不了），标 supported=false

用法
----
  python scripts/pool.py import cmcc  C:\\path\\mobile.txt     # 导入/刷新源清单
  python scripts/pool.py build                                # 全部池 → output + manifest
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from datetime import datetime, timezone, timedelta

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONFIG = os.path.join(ROOT, "config")
OUTPUT = os.path.join(ROOT, "output")

# 自建节目单地址，和 pipeline.EPG_PUBLIC 保持一致
EPG_PUBLIC = "https://cdn.jsdelivr.net/gh/773608860/node-cache-mirror@main/output/epg.xml"

# 四家池的固定元信息。verified 表示「服务端是否实测过」，
# supported 表示「现有 App 不改造能不能播」。
CARRIERS = {
    "ct": {"name": "河南电信", "file": "a.m3u", "verified": True, "supported": True,
           "note": "省专网 HTTP HLS，本机实测验证，含 7 天时移回看"},
    "cmcc": {"name": "河南移动", "file": "cmcc.m3u", "verified": False, "supported": True,
             "note": "移动 CDN HTTP HLS，跨网不可达，服务端无法验证，靠客户端首测筛"},
    "cu": {"name": "河南联通", "file": None, "verified": False, "supported": False,
           "note": "仅 RTSP（10.254.199.130 内网），无 HTTP 入口，当前 App 不支持"},
}

# 台名归一：移动/联通的写法 → 本项目 channels.json 的 name
# 注意 key 已经去掉空格（norm_name 里会先 replace(" ", "")），所以这里也不要带空格
NAME_FIX = {
    "CCTV5+": "CCTV5P",
    "CCTV164K": "CCTV16-4K",
    "CCTV4K超": "CCTV4K",
    "CCTV4K": "CCTV4K",
    "北京卫视4K超": "北京卫视4K",
}

# 本地与增值：河南本地台 + 运营商打包的付费/增值频道，统一归一组
LOCAL_HINTS = ("河南", "大象", "移动", "健康中原", "睛彩中原", "中华特产", "国学", "茶",
               "欢笑剧场", "都市剧场", "法治天地", "动漫秀场", "金色学堂", "快乐垂钓",
               "魅力足球", "咪咕", "上海纪实", "生活时尚", "游戏风云", "CHC", "SITV",
               "金鹰卡通", "湖南金鹰纪实", "多彩文体")


def norm_name(raw: str) -> str:
    key = raw.replace(" ", "").strip()
    return NAME_FIX.get(key, raw.strip())


def pick_group(name: str, raw_group: str) -> str:
    """按台名判定归属，比按原始分组可靠——同一家在「地方」和「其它」里混着放。"""
    if "4K" in name.upper() or "8K" in name.upper():
        return "4K/8K"
    if name.endswith("卫视"):
        return "卫视"
    if re.match(r"^(CCTV|CGTN|CETV)", name, re.I):
        return "央视"
    if any(h in name for h in LOCAL_HINTS):
        return "本地与增值"
    # 兜底：原分组是央视/卫视就跟随，否则落到本地与增值
    return raw_group if raw_group in ("央视", "卫视") else "本地与增值"


def parse_txt(path: str) -> list[tuple[str, str, str]]:
    """解析 `分组,#genre#` + `台名,URL` 格式（河南移动给的就是这个）。"""
    rows: list[tuple[str, str, str]] = []
    cur = "未分组"
    with open(path, encoding="utf-8-sig") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            if "#genre#" in line:
                cur = line.split("#genre#")[0].strip().strip(",")
                continue
            if "," not in line:
                continue
            name, url = line.split(",", 1)
            name, url = name.strip(), url.strip()
            if name and url.startswith(("http://", "https://", "rtsp://", "rtp://", "udp://")):
                rows.append((cur, name, url))
    return rows


def parse_m3u(path: str) -> list[tuple[str, str, str]]:
    """解析标准 m3u（联通那份是 EXTINF + rtsp 行）。"""
    rows: list[tuple[str, str, str]] = []
    name = ""
    with open(path, encoding="utf-8-sig") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            if line.startswith("#EXTINF"):
                name = line.split(",")[-1].strip()
                continue
            if line.startswith("#"):
                continue
            if name:
                rows.append(("未分组", name, line))
                name = ""
    return rows


def load_channel_meta() -> dict[str, dict]:
    with open(os.path.join(CONFIG, "channels.json"), encoding="utf-8") as fh:
        data = json.load(fh)
    return {c["name"]: c for c in data["channels"]}, data


def cmd_import(carrier: str, path: str) -> int:
    if carrier not in CARRIERS:
        print(f"未知运营商 {carrier}，可选：{'/'.join(CARRIERS)}", file=sys.stderr)
        return 2

    raw = parse_m3u(path) if path.lower().endswith(".m3u") else parse_txt(path)
    if not raw:
        print("没解析出任何条目，检查文件格式", file=sys.stderr)
        return 2

    meta, cfg = load_channel_meta()
    merged: dict[str, dict] = {}
    order: list[str] = []

    for raw_group, raw_name, url in raw:
        name = norm_name(raw_name)
        if name not in merged:
            src = meta.get(name)
            merged[name] = {
                "name": name,
                "title": src["title"] if src else raw_name,
                "group": pick_group(name, raw_group),
                "logo": src["logo"] if src else "",
                "aliases": sorted({raw_name} | set(src.get("aliases", []) if src else [])),
                "streams": [],
            }
            order.append(name)
        if url not in merged[name]["streams"]:
            merged[name]["streams"].append(url)

    channels = [merged[n] for n in order]
    group_order = ["央视", "4K/8K", "卫视", "本地与增值"]
    channels.sort(key=lambda c: (group_order.index(c["group"]) if c["group"] in group_order else 99,
                                 order.index(c["name"])))

    payload = {
        "carrier": carrier,
        "carrier_name": CARRIERS[carrier]["name"],
        "verified": CARRIERS[carrier]["verified"],
        "supported": CARRIERS[carrier]["supported"],
        "source": os.path.basename(path),
        "imported": datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M"),
        "groups": [g for g in group_order if any(c["group"] == g for c in channels)],
        "channels": channels,
    }
    dst = os.path.join(CONFIG, f"pool-{carrier}.json")
    with open(dst, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2)

    total = sum(len(c["streams"]) for c in channels)
    print(f"导入 {CARRIERS[carrier]['name']}：{len(channels)} 台 / {total} 条地址 → {os.path.relpath(dst, ROOT)}")
    from collections import Counter
    print("分组：" + "  ".join(f"{g} {Counter(c['group'] for c in channels)[g]}" for g in payload["groups"]))
    return 0


def render_m3u(pool: dict, logo_base: str) -> str:
    # 同 pipeline.render_m3u：指向我们自己的裁剪版节目单
    out = [f'#EXTM3U x-tvg-url="{EPG_PUBLIC}"']
    for group in pool["groups"]:
        for ch in pool["channels"]:
            if ch["group"] != group:
                continue
            logo = (logo_base + ch["logo"]) if ch.get("logo") else ""
            for url in ch["streams"]:
                eid = ch["name"]
                out.append(
                    f'#EXTINF:-1 tvg-id="{eid}" tvg-name="{ch["name"]}" '
                    f'tvg-logo="{logo}" group-title="{group}",{ch["title"]}'
                )
                out.append(url)
    return "\n".join(out) + "\n"


def cmd_build() -> int:
    _, cfg = load_channel_meta()
    logo_base = cfg.get("logo_base", "")
    pools_meta = []

    # 电信池由 pipeline 产出，这里只读取统计，不重写文件
    a_path = os.path.join(OUTPUT, "a.m3u")
    if os.path.exists(a_path):
        with open(a_path, encoding="utf-8") as fh:
            lines = fh.read().splitlines()
        n = sum(1 for l in lines if l.startswith("#EXTINF"))
        pools_meta.append({
            "carrier": "ct", "name": CARRIERS["ct"]["name"], "file": "a.m3u",
            "channels": n, "streams": n, "verified": True, "supported": True,
            "note": CARRIERS["ct"]["note"],
        })

    for carrier, info in CARRIERS.items():
        if carrier == "ct":
            continue
        src = os.path.join(CONFIG, f"pool-{carrier}.json")
        if not os.path.exists(src):
            pools_meta.append({
                "carrier": carrier, "name": info["name"], "file": None,
                "channels": 0, "streams": 0, "verified": info["verified"],
                "supported": info["supported"], "note": info["note"] + "（尚未导入清单）",
            })
            continue
        with open(src, encoding="utf-8") as fh:
            pool = json.load(fh)
        streams = sum(len(c["streams"]) for c in pool["channels"])
        entry = {
            "carrier": carrier, "name": info["name"], "file": info["file"],
            "channels": len(pool["channels"]), "streams": streams,
            "verified": info["verified"], "supported": info["supported"],
            "note": info["note"], "groups": pool["groups"],
        }
        if info["supported"]:
            text = render_m3u(pool, logo_base)
            dst = os.path.join(OUTPUT, info["file"])
            with open(dst, "w", encoding="utf-8", newline="\n") as fh:
                fh.write(text)
            entry["bytes"] = len(text.encode("utf-8"))
            print(f"{info['name']}：{entry['channels']} 台 / {streams} 条 → output/{info['file']}")
        else:
            print(f"{info['name']}：{entry['channels']} 台 / {streams} 条，协议不支持，只登记不产出")
        pools_meta.append(entry)

    # 独立文件，不要和 pipeline 写的 manifest.json 混在一起：那份是电信构建的元数据，
    # 每次 CI 重建都会覆盖它；这份是「有哪几个池」，给客户端选源用，两边互不干扰。
    manifest = {
        "updated": datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M"),
        "pools": pools_meta,
    }
    dst = os.path.join(OUTPUT, "pools.json")
    with open(dst, "w", encoding="utf-8", newline="\n") as fh:
        json.dump(manifest, fh, ensure_ascii=False, indent=2)
    print(f"池清单 → output/pools.json（{len(pools_meta)} 个）")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="多运营商池构建")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p_imp = sub.add_parser("import", help="导入原始清单到 config/pool-*.json")
    p_imp.add_argument("carrier", choices=list(CARRIERS))
    p_imp.add_argument("path")
    sub.add_parser("build", help="由 config/pool-*.json 产出 m3u 与 manifest")
    args = ap.parse_args()

    if args.cmd == "import":
        return cmd_import(args.carrier, args.path)
    return cmd_build()


if __name__ == "__main__":
    sys.exit(main())
