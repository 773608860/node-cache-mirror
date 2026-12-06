"""构建主流程：聚合上游 → 频道归位 → 并发探活 → 排线路 → 产出两条轨。

设计原则：
1. 只有「探活通过」的地址才会写进产物，宁可少一个频道，也不给用户一堆死链。
2. 判定标准只有一个：**用本机（河南电信）实际探活能不能通**。不按 ASN 猜归属，
   不按「这是移动源 / 这是联通源」预先排除——外省电信机顶盒源、甚至标着别的运营商的源，
   只要在电信线上真能播，就有资格进列表。
3. 专网源（PLTV / 机顶盒 tsfile 这类走本省 IPTV 分发节点的地址）排在所有公网源前面：
   它们走的是城域网内网链路，切台快、无缓存拖尾，是「主路线」。
4. 每个产物写盘前统一校验，不达标直接让 CI 变红，绝不静默写坏文件。
"""
from __future__ import annotations

import json
import os
import re
import socket
import time
import urllib.parse
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone, timedelta

import measure
import speedpage
from naming import Matcher
from net import fetch, fetch_text

CST = timezone(timedelta(hours=8))

# 自建节目单的公网地址（scripts/epg_build.py 产出 output/epg.xml）。
# jsDelivr 在国内比 raw.githubusercontent.com 稳，路径格式 gh/{user}/{repo}@{branch}/{path}。
EPG_PUBLIC = "https://cdn.jsdelivr.net/gh/773608860/node-cache-mirror@main/output/epg.xml"

ATTR = re.compile(r'([A-Za-z0-9\-_]+)="([^"]*)"')

# 内网组播转单播（udpxy/igmp）地址：本进程没有 IGMP 能力，直接排除。
UNUSABLE_PATTERNS = ("/udp/", "/rtp/", "igmp://", "rtsp://")

# 省专网 / 运营商机顶盒分发地址的特征。命中即视为「专网轨」优先线路。
# 这些地址走本省 IPTV 城域网的 HMSS 分发节点，典型端口 80/808，路径带 PLTV 或 tsfile。
PLTV_PATTERNS = ("/pltv/", "/tvod/", "tsfile/live", "txiptv", "icpid=", "aptv.app")

# 本省节点的网段。河南电信这两台分发机是 222.85.69.6 与 222.85.81.15。
#
# 为什么光看 URL 形态不够：外省的机顶盒地址长得一模一样（同样是 /tsfile/live + txiptv），
# 会被误判成省专网。实测这 7 条跨省源里，浙江 223.78.65.165 已经打不开，
# 山西 124.165 / 湖南 112.27 / 甘肃 221.7 这几条时通时断；而且它们多半不写分辨率、
# 码率却偏高（8-13 Mbps），按画质排序会直接抢走主线路，把稳的省网线路挤成备用。
# 用户要的是「河南电信本网能稳播」，跨省链路不在这个范围内，一律不算专网。
LOCAL_NETS = ("222.85.",)


def is_pltv(url: str) -> bool:
    low = url.lower()
    if not any(p in low for p in PLTV_PATTERNS):
        return False
    host = (urllib.parse.urlsplit(url).hostname or "")
    return host.startswith(LOCAL_NETS)




# ---------------------------------------------------------------- 解析


def clean_url(url: str) -> str:
    url = (url or "").strip()
    # wwb521 的地址尾部带 `$LR•IPV4『线路156』` 这类标记，属于非标准写法，必须剥掉
    if "$" in url:
        url = url.split("$", 1)[0]
    return url.strip()


def parse_extinf(line: str) -> dict:
    attrs = dict(ATTR.findall(line))
    title = line.rsplit(",", 1)[-1].strip() if "," in line else ""
    return {
        "title": title,
        "tvg_id": attrs.get("tvg-id", ""),
        "tvg_name": attrs.get("tvg-name", ""),
        "group": attrs.get("group-title", ""),
    }


def parse_m3u(text: str) -> list[dict]:
    items, meta = [], None
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("#EXTINF"):
            meta = parse_extinf(line)
            continue
        if line.startswith("#"):
            continue
        if meta is not None:
            items.append({**meta, "url": clean_url(line)})
            meta = None
    return items


def parse_txt(text: str) -> list[dict]:
    """兼容 TVBox 的 `频道名,地址` / `频道名#地址` / `分组,#genre#` 写法。"""
    items = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or "#genre#" in line or line.startswith("#"):
            continue
        sep = "," if "," in line else ("#" if "#" in line else None)
        if not sep:
            continue
        name, url = line.split(sep, 1)
        url = clean_url(url)
        if url.startswith(("http://", "https://")):
            items.append({"title": name.strip(), "tvg_name": "", "group": "", "url": url})
    return items


# ---------------------------------------------------------------- 探活


def _first_ref(playlist_text: str) -> str | None:
    for raw in playlist_text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        return line
    return None


def probe(url: str, timeout: float = 3.5, deadline: float = 16.0) -> dict:
    """真实可播性探测：跟随 m3u8 索引确认拿到分片地址，而不是只看 HTTP 200。

    两个约束：
    - 最多两跳（master → variant），第三跳留给播放器自己，探测不必读完整分片；
    - 单地址总耗时硬截止 deadline，防止某些源「慢速滴流」把整个构建拖死。
    """
    start = time.perf_counter()
    current = url
    for _ in range(2):
        if time.perf_counter() - start > deadline:
            return {"ok": False, "ms": int((time.perf_counter() - start) * 1000), "error": "超时预算耗尽", "final": current}
        res = fetch(current, timeout=timeout, max_bytes=8000, budget=timeout * 1.5)
        if not res.ok:
            return {"ok": False, "ms": res.ms, "error": res.error or f"HTTP {res.status}", "final": current}
        head = res.text.lstrip()[:200]
        if "#EXTM3U" in head or "#EXT-X-" in head:
            ref = _first_ref(res.text)
            if not ref:
                return {"ok": False, "ms": res.ms, "error": "空索引", "final": current}
            # 索引里已经出现分片（#EXTINF 后紧跟地址）说明这层本身就是可播的媒体列表
            if "#EXTINF" in res.text:
                return {"ok": True, "ms": int((time.perf_counter() - start) * 1000), "final": current}
            current = urllib.parse.urljoin(current, ref)
            continue
        return {"ok": True, "ms": int((time.perf_counter() - start) * 1000), "final": current}
    # 两跳后仍未拿到媒体列表，取最后一层做一次可用性确认
    res = fetch(current, timeout=timeout, max_bytes=20000)
    ok = res.ok and ("#EXT" in res.text or bool(res.body))
    return {"ok": ok, "ms": int((time.perf_counter() - start) * 1000),
            "error": "" if ok else (res.error or "无法确认"), "final": current}


def probe_many(urls: list[str], workers: int = 40, timeout: float = 3.5,
               log=None, batch: int = 150) -> dict[str, dict]:
    """分批并发探测：既能打印进度，也能避免一次性堆积上千个待办任务。"""
    results: dict[str, dict] = {}
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for start in range(0, len(urls), batch):
            chunk = urls[start:start + batch]
            futures = {pool.submit(probe, url, timeout): url for url in chunk}
            for fut in as_completed(futures):
                url = futures[fut]
                try:
                    results[url] = fut.result()
                except Exception as exc:  # 单条出错不影响整体
                    results[url] = {"ok": False, "ms": 0, "error": str(exc), "final": url}
            if log:
                log(f"  探测 {min(start + batch, len(urls))}/{len(urls)}")
    return results


# ---------------------------------------------------------------- 聚合


def aggregate(sources: list[dict], matcher: Matcher, log, cache_dir: str | None = None,
              use_network: bool = True) -> tuple[dict, int]:
    """返回 {频道: [候选线]}, 以及上游读取到的总条目数。

    支持本地缓存：网络被阻断时用上次抓到的副本继续构建，避免整个流程失败。
    """
    per_channel: dict[str, list[dict]] = defaultdict(list)
    seen: set[tuple[str, str]] = set()
    total = 0
    skipped_internal = 0
    src_cache = os.path.join(cache_dir, "sources") if cache_dir else None
    if src_cache:
        os.makedirs(src_cache, exist_ok=True)

    for src in sources:
        text = None
        # 本地文件源（省专网清单）：直接读盘，不走网络，也不做「内网地址过滤」——
        # 这些地址本来就只有本网能播，那是它们的属性，不是缺陷。
        if src.get("path"):
            p = src["path"] if os.path.isabs(src["path"]) else os.path.join(os.path.dirname(cache_dir) if cache_dir else ".", src["path"])
            if os.path.exists(p):
                text = open(p, encoding="utf-8", errors="ignore").read()
                log(f"[本地] {src['name']}: 读取 {os.path.basename(p)}")
            else:
                log(f"[跳过] {src['name']}: 文件不存在 {p}")
        if text is None:
            cache_path = os.path.join(src_cache, f"{src['id']}.{src.get('format', 'm3u')}") if src_cache else None
            if use_network and src.get("url"):
                text = fetch_text(src["url"], timeout=45, max_bytes=16 * 1024 * 1024)
            if text and cache_path:
                try:
                    with open(cache_path, "w", encoding="utf-8") as fh:
                        fh.write(text)
                except OSError:
                    pass
            if not text and cache_path and os.path.exists(cache_path):
                text = open(cache_path, encoding="utf-8", errors="ignore").read()
                log(f"[缓存] {src['name']} 使用本地副本")
        if not text:
            log(f"[跳过] {src['name']} 读取失败")
            continue
        items = parse_m3u(text) if src.get("format", "m3u") == "m3u" else parse_txt(text)
        if not items and "genre#" in text:
            items = parse_txt(text)
        log(f"[抓取] {src['name']}: {len(items)} 条")
        total += len(items)
        allow_internal = bool(src.get("allow_internal"))
        for item in items:
            url = item["url"]
            if not url.startswith(("http://", "https://")):
                continue
            if not allow_internal and any(p in url.lower() for p in UNUSABLE_PATTERNS):
                skipped_internal += 1
                continue
            channel = matcher.match(item.get("tvg_name") or item.get("tvg_id") or item["title"])
            if not channel:
                continue
            key = (channel, url)
            if key in seen:
                continue
            seen.add(key)
            raw_name = " ".join(filter(None, [item.get("tvg_name"), item["title"]]))
            per_channel[channel].append({
                "url": url,
                "source": src["id"],
                "weight": src["weight"],
                "quality": matcher.quality(raw_name),
                "group_raw": item.get("group", ""),
                "scope": src.get("scope", "public"),
                "kind": "local" if (src.get("scope") == "local" or is_pltv(url)) else "public",
                "op_fixed": src.get("op"),
                "no_probe": src.get("probe") is False,
            })
    if skipped_internal:
        log(f"[过滤] 跳过 udpxy/IGMP 类地址 {skipped_internal} 条（本进程无法解组播）")
    return per_channel, total

def build_records(candidates: list[dict], cap: int, per_host: int = 3) -> list[dict]:
    """按可信度 + 画质预排序并截断，同时限制同一域名最多几条。

    为什么要限同一域名：某些上游会塞几十条同一个 CDN 的地址，
    一旦这家 CDN 在本地不通，整个探测额度就被它占满，好源反而轮不到。
    """
    ordered = sorted(candidates, key=lambda c: (-c["weight"], -c["quality"]))
    picked: list[dict] = []
    host_count: dict[str, int] = defaultdict(int)
    for cand in ordered:
        host = urllib.parse.urlsplit(cand["url"]).hostname or ""
        if host_count[host] >= per_host:
            continue
        host_count[host] += 1
        picked.append(cand)
        if len(picked) >= cap:
            break
    return picked


# ---------------------------------------------------------------- 产出


KIND_RANK = {"local": 0, "official": 1, "public": 2}


def res_rank(rec: dict) -> int:
    """画质档位。数字越小画质越高。

    专网里大半线路不写 RESOLUTION，没法直接读高度，只能按实测码率落档——
    1080p 的 H.264 通常在 7-12 Mbps，720p 在 4-5 Mbps，4K 在 20 Mbps 以上。
    以前的实现把「未知」当成跟 4K 同档（返回 0），结果一条 0x0 的线
    会排在真 1080p 前面，主线路就落到画质更差的那条上——CCTV-1 之前就是这样。
    """
    h = rec.get("height") or rec.get("h") or 0
    if h >= 2000:
        return 0     # 4K
    if h >= 1000:
        return 1     # 1080p
    if h >= 700:
        return 2     # 720p
    if h > 0:
        return 3     # 更低
    # 以下为「上游没声明分辨率」的兜底：按实测码率猜档
    bps = rec.get("seg_bps") or rec.get("bps") or 0
    if bps >= 15_000_000:
        return 0
    if bps >= 7_000_000:
        return 1
    return 2


def sort_key(rec: dict):
    """本网视角的排序：专网 → 官方 CDN → 公网，然后严格按画质排。

    现在池子里全是专网，彼此延迟都在 100ms 上下，差个几十毫秒人眼根本分不出来，
    所以延迟不该排在画质前面——先比画质档位，同档再比实测码率（同样是 1080p，
    8 Mbps 和 4 Mbps 是两个观感），最后才看延迟。
    延迟按 150ms 分桶再比：186 和 199 这种差距纯属抖动，不该让主线路来回换；
    95 和 500 这种才值得换。

    码率也按 0.5 Mbps 分桶，否则 4.7 和 4.6 的测量误差就能把主线路从
    69.6 挤到 81.15 上，而 81.15 是不支持回看的那台——CCTV-1 就踩过这个坑。
    再往上一档，同一个画质档位内先选能回看的节点：都是 1080p 时，
    69.6 的 7 天回看比多出的一两 Mbps 码率对实际使用更有价值。
    """
    ms = rec.get("ms", 99999)
    bucket = 0 if ms is None else min(int(ms // 150), 9)
    bps = rec.get("seg_bps") or rec.get("bps") or 0
    bps_bucket = int(bps // 500_000)
    catch = 0 if CATCHUP_HOST in (rec.get("url") or "") else 1
    return (KIND_RANK.get(rec.get("kind"), 9),
            res_rank(rec),
            catch,
            -bps_bucket,
            bucket,
            -rec.get("weight", 0),
            -rec.get("quality", 0),
            ms)


CATCHUP_HOST = "222.85.69.6"


def line_key(url: str) -> tuple:
    """同一路流的两种写法要算同一条。

    69.6 上同一个节目常有 `...3221227024/index.m3u8?icpid=88888888&servicetype=1`
    和 `...3221227024/index.m3u8` 两种地址，只查 query 不同。以前只按完整 URL 去重，
    结果「1 主 1 备」里的备其实是主自己，主线路一挂两条一起挂。
    """
    p = urllib.parse.urlsplit(url)
    return (p.netloc, p.path)


def catchup_attrs(url: str, style: str = "aptv") -> str:
    """给支持时移的线路挂上回看参数。

    只有 69.6 这台分发节点开了时移：在地址后加 playseek=起-止 会返回该时段的
    录像分片（实测 7 天前仍能拉到 60 多片，首个分片时间戳跟请求时刻对得上）。
    参数按北京时间解释，所以必须是本地时间，不能用 UTC，否则整整错 8 小时。

    两个客户端认的占位符不一样，只能按文件分开发：
      APTV     ${(b)yyyyMMddHHmmss} / ${(e)yyyyMMddHHmmss}  （官方文档「回看参数」页）
      LiveTV   {start} / {end}

    特别注意 {lutc}：APTV 不认这个写法；LiveTV 里它代表「当前时刻」而不是节目时刻，
    两边都拿不到正确时段——之前所有回看失败就是因为踩了这个。

    81.15 那台只是把 playseek 透传下去，返回的仍是实时流，所以不给它写，
    免得播放器显示一个点了没反应的「回看」按钮。
    """
    if CATCHUP_HOST not in url:
        return ""
    if style == "app":
        return ' catchup="append" catchup-source="&playseek={start}-{end}"'
    return (' catchup="append" catchup-days="7"'
            ' catchup-source="&playseek=${(b)yyyyMMddHHmmss}-${(e)yyyyMMddHHmmss}"')


def render_m3u(channels: list[dict], lines: dict[str, list[dict]],
               logo_base: str, per_channel: int, style: str = "aptv") -> str:
    # x-tvg-url 指向我们自建的裁剪版节目单（scripts/epg_build.py 产出）。
    # 历史那个 epg.112114.xyz 已停服，拉它只会白等超时。
    out = [f'#EXTM3U x-tvg-url="{EPG_PUBLIC}"']
    # 末尾那组是守望扫出来的未知台，播一下报台名后归位到正式分组
    for group in ("央视", "4K/8K", "卫视", "河南地市", "新增待认领"):
        for ch in channels:
            if ch["group"] != group:
                continue
            recs = lines.get(ch["name"], [])[:per_channel]
            if not recs:
                continue
            logo = (logo_base + ch["logo"]) if ch.get("logo") else ""
            # tvg-id 恒等于频道规范名，必须和 epg.xml 里的 <channel id> 一模一样
            eid = ch["name"]
            for rec in recs:
                out.append(
                    f'#EXTINF:-1 tvg-id="{eid}" tvg-name="{ch["name"]}" '
                    f'tvg-logo="{logo}" group-title="{group}"{catchup_attrs(rec["url"], style)},'
                    f'{ch["title"]}'
                )
                out.append(rec["url"])
    return "\n".join(out) + "\n"


def render_txt(channels: list[dict], lines: dict[str, list[dict]], per_channel: int) -> str:
    out = []
    # 末尾那组是守望扫出来的未知台，播一下报台名后归位到正式分组
    for group in ("央视", "4K/8K", "卫视", "河南地市", "新增待认领"):
        block = []
        for ch in channels:
            if ch["group"] != group:
                continue
            for rec in lines.get(ch["name"], [])[:per_channel]:
                block.append(f"{ch['title']},{rec['url']}")
        if block:
            out.append(f"{group},#genre#")
            out.extend(block)
    return "\n".join(out) + "\n"


def render_report(meta: dict, channels: list[dict], lines: dict[str, list[dict]]) -> str:
    rows = ["| 频道 | 分组 | 可用线路 | 专网 | 官方 | 公网 | 首选线路 | 首字节 |",
            "|---|---|---|---|---|---|---|---|"]
    kind_label = {"local": "专网", "official": "官方CDN", "public": "公网"}
    for ch in channels:
        recs = lines.get(ch["name"], [])
        if not recs:
            rows.append(f"| {ch['title']} | {ch['group']} | 0 | 0 | 0 | 0 | 无可用源 | - |")
            continue
        counts = Counter(r.get("kind", "public") for r in recs)
        first = recs[0]
        rows.append(
            f"| {ch['title']} | {ch['group']} | {len(recs)} | {counts.get('local', 0)} | "
            f"{counts.get('official', 0)} | {counts.get('public', 0)} | "
            f"{kind_label.get(first.get('kind'), '公网')} | {first.get('ms', 0)} ms |"
        )
    body = "\n".join(rows)
    return f"""# 构建报告

- 构建时间：{meta['built_at']}（北京时间）
- 上游读取条目：{meta['upstream_items']}
- 去重后候选：{meta['candidates']}
- 实际探测：{meta['probed']}，通过：{meta['passed']}（通过率 {meta['pass_rate']}）
- 收录频道：{meta['channels_live']} / {len(channels)}
- 线路构成：专网 {meta.get('kind_local', 0)} 条 / 官方 CDN {meta.get('kind_official', 0)} 条 / 公网 {meta.get('kind_public', 0)} 条
- 探测机器：{meta['probe_host']}（河南电信出口，延迟数值即用户侧体感参考）
- 探测并发：{meta['workers']}，单地址超时：{meta['timeout']}s

## 频道明细

{body}

## 缺源频道

{('、'.join(meta['missing']) if meta['missing'] else '无，全部频道至少有一条可用线路。')}

## 关于 4K/8K

4K 不再按码率门槛剔除。上游标 4K 就归到 4K 分组，能不能用只看实测通不通，
实际分辨率与码率写在 `output/lines.json` 与测速页里，由你自己按延迟挑线路。
"""


def validate_outputs(output_dir: str, channels: list[dict]) -> list[str]:
    """产物自检，返回问题列表（空列表表示通过）。

    只对「必须稳定」的央视/卫视设硬门槛；4K/8K 的公开源本来就稀缺，
    没有就只记录不报错，避免每天红了却无能为力。
    """
    problems = []
    min_channels = {"央视": 15, "卫视": 22}
    for fname in ("a.m3u", "e.m3u"):
        path = os.path.join(output_dir, fname)
        if not os.path.exists(path):
            problems.append(f"{fname} 缺失")
            continue
        text = open(path, encoding="utf-8").read()
        if not text.startswith("#EXTM3U"):
            problems.append(f"{fname} 首行不是 #EXTM3U")
        entries = text.count("#EXTINF")
        # 跨网轨的门槛单独放宽：公网源本身就在大面积失效（2026-12 实测 CCTV-2 的 8 条公网候选全挂），
        # 它的定位是「给别人家/手机流量兜个底」，不该用主轨的标准去卡它。
        floor = 15 if fname == "e.m3u" else 30
        if entries < floor:
            problems.append(f"{fname} 条目过少（{entries}）")
        counts = Counter()
        for ch in channels:
            if f'group-title="{ch["group"]}"' in text and ch["title"] in text:
                counts[ch["group"]] += 1
        if fname == "a.m3u":
            for group, minimum in min_channels.items():
                if counts.get(group, 0) < minimum:
                    problems.append(f"分组 {group} 覆盖不足：{counts.get(group, 0)} < {minimum}")
    for fname in ("lines.json", "speedtest.html"):
        if not os.path.exists(os.path.join(output_dir, fname)):
            problems.append(f"{fname} 缺失")
    return problems


# ---------------------------------------------------------------- 主入口


def load_official(root: str, max_age_hours: float = 36) -> list[dict]:
    """读取 verify3 产出的官方 CDN 校验结果，只收通过三级校验的条目。

    为什么单独加载而不是并进上游：官方 CDN 的判据是「拉到一个真 TS 分片 + 码率达标」，
    跟公网源「HTTP 200」的标准不同。并进来会把两种标准的可信度混在一张排序表里。
    """
    path = os.path.join(root, "output", "official-verify.json")
    if not os.path.exists(path):
        return []
    age_h = (time.time() - os.path.getmtime(path)) / 3600
    if age_h > max_age_hours:
        return []
    try:
        data = json.load(open(path, encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return [{"name": it["name"], "url": it["url"], "bps": it.get("bps", 0)}
            for it in data.get("items", []) if it.get("ok")]


KIND_FROM_LABEL = {"省专网": "local", "专网": "local", "官方CDN": "official", "公网": "public"}


def load_prev_lines(output_dir: str, channels: list[dict], max_age_days: float = 4.0
                    ) -> dict[str, list[dict]]:
    """把上一次产物里的线路原样读回来（保留顺序、分辨率、码率）。

    用途有两个：
    1. 云端构建沿用专网轨——runner 在境外，探河南电信省网必然全超时，重探会把主轨误杀成空
       （实测：不加这层，云端产物里 `/PLTV/` 一条不剩，正好踩中用户最在意的「主路线不能丢」）。
    2. 本次可用线路不足 3 条时，用上次还没被判死的公网线路补足，保证手机上始终有 3 条可切。
    """
    title_to_name = {ch["title"]: ch["name"] for ch in channels}
    out: dict[str, list[dict]] = {}

    lines_path = os.path.join(output_dir, "lines.json")
    if os.path.exists(lines_path):
        age_days = (time.time() - os.path.getmtime(lines_path)) / 86400
        if age_days > max_age_days:
            return out  # 太久没跑过，旧线路基本都死了，宁可少几条也不固化死链
        try:
            data = json.load(open(lines_path, encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        for entry in data.get("channels", []):
            name = title_to_name.get(entry.get("name"))
            if not name:
                continue
            for item in entry.get("lines", []):
                url = item.get("url")
                if not url:
                    continue
                kind = KIND_FROM_LABEL.get(item.get("kind"), "public")
                out.setdefault(name, []).append({
                    "url": url,
                    "source": item.get("source") or "上次产物",
                    "weight": 9 if kind == "local" else 4,
                    "quality": 3, "kind": kind,
                    "ms": item.get("ms", 0), "verified": True,
                    "unprobed": bool(item.get("unprobed", True)), "carried": True,
                    "w": item.get("width", 0), "h": item.get("height", 0),
                    "seg_bps": item.get("bps", 0),
                    "res_declared": bool(item.get("declared")),
                })
    if out:
        return out

    # 极端情况：lines.json 不存在（首次迁移），退回解析现有 m3u，顺序按 l1 → l2 → l3
    for suffix in ("local", "local-l2", "local-l3"):
        path = os.path.join(output_dir, f"playlist-{suffix}.m3u")
        if not os.path.exists(path):
            continue
        name = None
        for raw in open(path, encoding="utf-8"):
            line = raw.strip()
            if line.startswith("#EXTINF"):
                m = re.search(r'tvg-name="([^"]+)"', line)
                name = m.group(1) if m else None
            elif line and not line.startswith("#") and name:
                if is_pltv(line):
                    out.setdefault(name, []).append({
                        "url": line, "source": "省专网", "weight": 9, "quality": 3,
                        "kind": "local", "ms": 0, "verified": True,
                        "unprobed": True, "carried": True,
                        "w": 0, "h": 0, "seg_bps": 0, "res_declared": False,
                    })
                name = None
    return out


def verify_lines(kept: dict[str, list[dict]], log, workers: int = 24,
                 per_channel: int = 3, max_try: int = 12
                 ) -> tuple[dict[str, list[dict]], dict[str, list[dict]]]:
    """第三级校验：列表 200 不算通，必须能拉到真实分片。

    为什么必须做：公网上一大批地址「m3u8 返回 200、分片 404」，探活全过，进列表就是黑屏。
    这一步按频道挑出「真能播」的前 3 条；整台都没真分片的，保留 HTTP 可通的线路并排在后面
    由人工判断，而不是把整台删掉。

    返回两份：主轨（每台 ≤3 条，专网优先）和跨网轨的候选池（每台的非专网线路）。
    必须分开算——专网线路多到占满 3 个名额时，跨网轨会一条不剩，playlist-public.m3u 就成了空壳。
    """
    def pick_verify(recs: list[dict], local_n: int = 8, pub_n: int = 6) -> list[dict]:
        """验分片的候选要分轨取：专网最多 8 条、非专网最多 6 条。

        不分轨的话，专网源一多就会把 max_try 全占满，公网线路一条都验不到，
        playlist-public.m3u 直接变成空壳（实测过：188 频道时跨网轨只剩 14 条）。
        """
        loc = [r for r in recs if r.get("kind") == "local"][:local_n]
        rest = [r for r in recs if r.get("kind") != "local"][:pub_n]
        return loc + rest

    urls = sorted({r["url"] for recs in kept.values() for r in pick_verify(recs)})
    log(f"→ 验分片：{len(urls)} 条候选（列表 200 ≠ 能播，要拉到真分片才收）")

    def work(u: str) -> tuple[str, dict]:
        return u, measure.segment_check(u)

    results: dict[str, dict] = {}
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for url, res in pool.map(work, urls):
            results[url] = res
    # 失败的重试一次：上游 CDN 常有一瞬间 502/404，一次就判死会白白丢掉好线路
    retry = [u for u, r in results.items() if not r.get("ok")]
    if retry:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            for url, res in pool.map(work, retry):
                if res.get("ok"):
                    results[url] = res
    ok_n = sum(1 for v in results.values() if v.get("ok"))
    log(f"→ 验分片通过 {ok_n} / {len(urls)}")

    out: dict[str, list[dict]] = {}
    public_pool: dict[str, list[dict]] = {}
    for name, recs in kept.items():
        good, bad = [], []
        for rec in pick_verify(recs):
            res = results.get(rec["url"], {})
            rec["verified"] = bool(res.get("ok"))
            rec["seg_bps"] = res.get("bps", 0) or 0
            rec["w"] = res.get("w") or 0
            rec["h"] = res.get("h") or 0
            rec["res_declared"] = bool(res.get("declared"))
            (good if rec["verified"] else bad).append(rec)
        # 上面探活阶段的排序还拿不到实测分辨率，这里拿到 w/h 之后重排一次，
        # 让「北京卫视4K」这类同时存在 720p 与真 4K 的台，默认线路落在真 4K 上。
        good.sort(key=sort_key)
        # 按「流」去重后再取名额：同一路流的带参/不带参两种写法只算一条，
        # 否则备份形同虚设。去重后不够数的，才从 bad 里补。
        chosen, seen = [], set()
        for r in good:
            k = line_key(r.get("url") or "")
            if k in seen:
                continue
            seen.add(k)
            chosen.append(r)
            if len(chosen) >= per_channel:
                break
        if not chosen:
            chosen = bad[:1]  # 整台都拉不到分片：留一条给人试，别让频道凭空消失
        elif len(chosen) < per_channel:
            chosen += bad[:per_channel - len(chosen)]
        out[name] = chosen
        # 跨网轨单独留一份非专网的最优线路，不受上面 3 个名额被专网占满的影响
        pub = [r for r in good if r.get("kind") != "local"][:per_channel]
        if pub:
            public_pool[name] = pub
    return out, public_pool


def build(root: str, sources: list[dict], channels: list[dict], log,
          workers: int = 40, timeout: float = 3.5, probe_cap: int = 24,
          out_cap: int = 5, do_probe: bool = True, refresh_refs: bool = True,
          pinned: dict[str, list[str]] | None = None,
          official: list[dict] | None = None,
          do_verify: bool = True, verify_workers: int = 24,
          carry_local: bool = False) -> dict:
    cache = os.path.join(root, ".cache")
    output_dir = os.path.join(root, "output")
    os.makedirs(output_dir, exist_ok=True)
    matcher = Matcher(channels)

    # 必须在上一次产物被覆盖之前读出来
    #
    # carry_local 时把「过期天数」放宽到一年：定时构建已经取消，两次构建之间可能隔几周，
    # 而专网线路不会因为放了几天就失效。按原来的 4 天判，隔了 4 天再推一次配置，
    # carried 会是空的，而专网候选在 carry_local 下又被整批跳过，结果就是一份空 a.m3u。
    prev_all = (load_prev_lines(output_dir, channels, max_age_days=365.0)
                if carry_local else {})
    if carry_local and prev_all:
        lp = os.path.join(output_dir, "lines.json")
        age = (time.time() - os.path.getmtime(lp)) / 86400 if os.path.exists(lp) else 0
        if age > 7:
            log(f"[专网] 线路表已经 {age:.0f} 天没实测过了；若某些台黑屏，"
                f"本机跑一次 run.py --force 重新验一遍")
    carried = {name: [r for r in recs if r.get("kind") == "local"]
               for name, recs in prev_all.items()}
    carried = {k: v for k, v in carried.items() if v}
    if carry_local:
        n_carried = sum(len(v) for v in carried.values())
        log(f"[专网] 沿用上次已验证的专网线路 {n_carried} 条，覆盖 {len(carried)} 个频道"
            f"（云端探不到省网，重探必全灭，故只刷新公网/官方轨）")

    t_start = time.time()
    log("→ 聚合上游")
    per_channel, upstream_items = aggregate(sources, matcher, log, cache_dir=cache, use_network=refresh_refs)

    # 手工兜底源：优先级最高，专门救那些自动聚合救不回来的频道（典型是 4K/8K）
    if pinned:
        added = 0
        for channel, urls in pinned.items():
            if channel not in matcher.config:
                log(f"[兜底] 忽略未登记频道 {channel}")
                continue
            for url in urls or []:
                if any(p in url.lower() for p in UNUSABLE_PATTERNS):
                    continue
                per_channel[channel].append({
                    "url": url, "source": "pinned", "weight": 6, "quality": 3, "group_raw": "",
                })
                added += 1
        log(f"[兜底] 注入手工指定源 {added} 条")

    # 官方 CDN 轨：已通过三级校验（真 TS 分片 + 码率达标），权重最高，排在所有公网线前面。
    # 这批源的定位是「全国可达、寿命长」，用来兜住公网聚合里那些标称 4K 实为高清的假货。
    official_added = 0
    official_channels: set[str] = set()
    if official:
        for item in official:
            channel = matcher.match(item["name"])
            if not channel:
                continue
            per_channel[channel].append({
                "url": item["url"],
                "source": "official",
                "weight": 9,
                "quality": 3,
                "scope": "public",
                "kind": "official",
                "group_raw": "官方CDN",
            })
            official_added += 1
            official_channels.add(channel)
        log(f"[官方CDN] 注入 {official_added} 条，覆盖 {len(official_channels)} 个频道")

    # 只要省专网：公网与官方 CDN 一律不进列表。
    # 依据是实测——206 个台里非专网只有 16 条，其中 5 台还只能靠公网撑着，而省网 372 条已足够铺满。
    # 留着公网的唯一效果是让默认播放落到跨省链路上（那几个外省 IP 就是靠「未声明分辨率按最高档算」
    # 抢到第 1 位的），延迟和稳定性都吃亏，所以整条轨去掉。
    before_n = sum(len(v) for v in per_channel.values())
    per_channel = {k: [r for r in v if r.get("kind") == "local"] for k, v in per_channel.items()}
    per_channel = {k: v for k, v in per_channel.items() if v}
    dropped_n = before_n - sum(len(v) for v in per_channel.values())
    log(f"[过滤] 仅保留省专网，剔除公网/官方CDN {dropped_n} 条")

    # 云端构建时专网线路已由 carried 接续，这些候选再拿去探只会白白占探测额度并制造假阴性
    if carry_local:
        before = sum(len(v) for v in per_channel.values())
        per_channel = {k: [r for r in v if r.get("kind") != "local"]
                       for k, v in per_channel.items()}
        dropped = before - sum(len(v) for v in per_channel.values())
        if dropped:
            log(f"[专网] 跳过 {dropped} 条专网候选的重复探测")
    candidates = sum(len(v) for v in per_channel.values())
    log(f"→ 命中白名单候选 {candidates} 条（上游共 {upstream_items} 条）")

    # 预排序 + 截断，控制探测量
    trimmed = {k: build_records(v, probe_cap) for k, v in per_channel.items()}
    # no_probe 的源（省专网里非本网的，比如移动清单从电信线探）一律跳过探测，
    # 直接按「本网可用」处理——用别家的探针去测，只会把它们全部误杀。
    urls = sorted({r["url"] for v in trimmed.values() for r in v if not r.get("no_probe")})
    skipped_probe = sum(1 for v in trimmed.values() for r in v if r.get("no_probe"))
    log(f"→ 待探测地址 {len(urls)} 条，并发 {workers}（另有 {skipped_probe} 条本网专用源跳过探测）")

    results: dict[str, dict] = {}
    if do_probe:
        results = probe_many(urls, workers=workers, timeout=timeout, log=log)
    else:
        results = {u: {"ok": True, "ms": 0, "final": u} for u in urls}

    passed = sum(1 for r in results.values() if r["ok"])
    log(f"→ 探活通过 {passed} / {len(urls)}")

    # 合并探测结果。不再做 ASN 运营商归类：判据只有「能不能播」。
    for channel, recs in trimmed.items():
        for rec in recs:
            if rec.get("no_probe"):
                rec.update({"ok": True, "ms": 0, "final": rec["url"], "unprobed": True})
            else:
                rec.update(results.get(rec["url"], {"ok": False, "ms": 0, "error": "未探测"}))

    kept: dict[str, list[dict]] = {}
    for channel, recs in trimmed.items():
        alive = sorted([r for r in recs if r["ok"]], key=sort_key)
        if alive:
            kept[channel] = alive

    public_pool: dict[str, list[dict]] = {}
    if do_verify:
        kept, public_pool = verify_lines(kept, log, workers=verify_workers, per_channel=2)
    else:
        public_pool = {name: [r for r in recs if r.get("kind") != "local"][:3]
                       for name, recs in kept.items()}
        public_pool = {k: v for k, v in public_pool.items() if v}

    # 专网轨接回队首：它们上次已在本机验过分片，云端不再重验，直接当作已验证线路排第一
    if carried:
        for name, recs in carried.items():
            have = kept.get(name, [])
            seen = {r["url"] for r in recs}
            kept[name] = recs + [r for r in have if r["url"] not in seen]

    # 补到 2 条：本轮可用线路不够时，用上次还没被判死的专网线路续上。
    # 只补专网——公网轨已经整条不要了，补回来等于白改。
    topped = 0
    if carry_local and prev_all:
        for name, recs in kept.items():
            if len(recs) >= 2:
                continue
            seen = {r["url"] for r in recs}
            for old in prev_all.get(name, []):
                if len(recs) >= 2:
                    break
                u = old["url"]
                if u in seen or old.get("kind") != "local":
                    continue
                res = results.get(u)
                if res is not None and not res.get("ok"):
                    continue  # 本轮实测已判死，别再塞回去
                recs.append(dict(old))
                seen.add(u)
                topped += 1
            kept[name] = recs
        if topped:
            log(f"[补足] 用上次未判死的专网线路续上 {topped} 条，保证每台最多 2 条可切")

    meta = {
        "built_at": datetime.now(CST).strftime("%Y-%m-%d %H:%M"),
        "upstream_items": upstream_items,
        "candidates": candidates,
        "probed": len(urls),
        "passed": passed,
        "pass_rate": f"{(passed / len(urls) * 100):.1f}%" if urls else "0%",
        "workers": workers,
        "timeout": timeout,
        "probe_host": socket.gethostname(),
        "channels_live": len(kept),
        "missing": [ch["title"] for ch in channels if ch["name"] not in kept],
        "official_injected": official_added,
        "official_channels": len(official_channels),
        "carried_local": sum(len(v) for v in carried.values()),
        "elapsed": round(time.time() - t_start, 1),
    }

    logo_base = json.load(open(os.path.join(root, "config", "channels.json"), encoding="utf-8"))["logo_base"]

    # 三条轨，解决「APTV 里显示 3 个相同频道、线路却只有 1 个」：
    # APTV 是按「订阅源」合并线路的，同一个文件里的重名不会并。所以拆成三份单线源：
    #   playlist-local.m3u    每台只留 1 条最优 → 频道列表干净
    #   playlist-local-l1/l2/l3.m3u 每份只放第 N 条 → 三份都加成源，APTV 里并成 1 个频道、线路 3 条。
    # 本地轨：专网 → 官方 CDN → 公网，给「河南电信本网」用
    # 每台最多 2 条：1 条最优做主线路，1 条备用，够切就行，多余的没意义
    kept_local_track = {}
    for ch in channels:
        recs = kept.get(ch["name"], [])[:4]
        if recs:
            kept_local_track[ch["name"]] = recs
    # 公网轨：专网地址对别人是死链，一律剔除，只留官方 CDN + 公网。
    # 用 verify 阶段单独留出来的候选池，避免专网把主轨 3 个名额占满后这里变成空壳。
    kept_public_track = {}
    for ch in channels:
        recs = public_pool.get(ch["name"], [])
        if recs:
            kept_public_track[ch["name"]] = recs

    kind_counts = Counter(r.get("kind", "public") for recs in kept.values() for r in recs)
    meta["kind_local"] = kind_counts.get("local", 0)
    meta["kind_official"] = kind_counts.get("official", 0)
    meta["kind_public"] = kind_counts.get("public", 0)
    meta["channels_local"] = len(kept_local_track)
    meta["channels_public"] = len(kept_public_track)

    files = {
        "local": render_m3u(channels, kept_local_track, logo_base, 1),
        # e 原本是跨网轨。公网整条去掉后它没有独立内容，仍输出同一份专网列表，
        # 只为不让已经订阅这个地址的设备变成 404。
        "public": render_m3u(channels, kept_local_track, logo_base, 1),
        # f：每台写两行同名条目。自研 App 的 M3uParser 按「分组+台名」合并，
        # 所以在它那里是「1 个频道 + 线路 1/2」，列表只出现一次。
        # 注意这跟 a/c 是两种客户端的两种吃法：APTV 按订阅源合并，同一个文件里
        # 的重名不会并，它必须拆成两份（a 主 + c 备），吃 f 反而会看到两个同名台。
        "multi": render_m3u(channels, kept_local_track, logo_base, 4, style="app"),
    }
    # 单线源：第 N 条线路单独一份，三份一起订阅才有多线路可选
    for n in (1, 2, 3, 4):
        slice_n = {name: [recs[n - 1]] for name, recs in kept_local_track.items() if len(recs) >= n}
        files[f"local-l{n}"] = render_m3u(channels, slice_n, logo_base, 1)
    # 产物文件名用短名，不在公开仓库里暴露用途关键词。
    # local=a 主轨（每台 1 条最优）；b/c/d/g = 第 1/2/3/4 条线路各一份；e = 跨网轨
    NAME_MAP = {"local": "a", "local-l1": "b", "local-l2": "c", "local-l3": "d",
                "local-l4": "g", "public": "e", "multi": "f"}
    for key, text in files.items():
        fname = NAME_MAP.get(key, key) + ".m3u"
        with open(os.path.join(output_dir, fname), "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)

    # 清掉旧版本的产物，避免订阅地址里同时存在已废弃的分运营商轨
    for stale in ("playlist-all.m3u", "playlist-multi.m3u", "playlist-telecom.m3u",
                  "playlist-unicom.m3u", "playlist-mobile.m3u", "playlist-other.m3u",
                  "playlist-official.m3u", "official-4k.m3u"):
        p = os.path.join(output_dir, stale)
        if os.path.exists(p):
            os.remove(p)

    with open(os.path.join(output_dir, "tv.txt"), "w", encoding="utf-8", newline="\n") as fh:
        fh.write(render_txt(channels, kept_local_track, 1))

    # 选源台：分辨率/码率来自「验分片」那一步顺带拿到的东西，不再单独调 ffprobe
    lines_data = speedpage.build_lines(channels, kept_local_track, per_channel=4)
    with open(os.path.join(output_dir, "lines.json"), "w", encoding="utf-8", newline="\n") as fh:
        json.dump({"built_at": meta["built_at"], **lines_data}, fh, ensure_ascii=False, indent=1)
    with open(os.path.join(output_dir, "speedtest.html"), "w", encoding="utf-8", newline="\n") as fh:
        fh.write(speedpage.render_html(lines_data, meta))

    with open(os.path.join(output_dir, "report.md"), "w", encoding="utf-8", newline="\n") as fh:
        fh.write(render_report(meta, channels, kept))

    manifest = {
        "generated_at": datetime.now(CST).isoformat(timespec="seconds"),
        "channels_live": len(kept),
        "channels_local": len(kept_local_track),
        "channels_public": len(kept_public_track),
        "epg": EPG_PUBLIC,
        "files": {
            "local": "output/a.m3u",
            "local_l2": "output/c.m3u",
            "local_l3": "output/d.m3u",
            "local_l4": "output/g.m3u",
            "public": "output/e.m3u",
            "txt": "output/tv.txt",
            "lines": "output/lines.json",
            "speedtest": "output/speedtest.html",
        },
    }
    with open(os.path.join(output_dir, "manifest.json"), "w", encoding="utf-8", newline="\n") as fh:
        json.dump(manifest, fh, ensure_ascii=False, indent=2)

    log(f"→ 构建完成，用时 {meta['elapsed']}s，收录频道 {len(kept)} 个"
        f"（专网 {meta['kind_local']} / 官方 {meta['kind_official']} / 公网 {meta['kind_public']} 条线路）")
    return {"meta": meta, "problems": validate_outputs(output_dir, channels)}


