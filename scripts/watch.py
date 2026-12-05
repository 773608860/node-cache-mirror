"""上游守望：发现新主机 → 反推路径模板 → 定向扫描 → 进「新增待认领」组。

为什么拆成两段跑
  发现（--check）只访问 GitHub，云端 runner 就能做，每天顺带查一次，不占用户机器；
  扫描（--scan）必须从河南电信本网发起，云端探不到 222.85.x，只能在本地开机时跑。
  run.py 启动时会自动调用 scan_if_pending()，所以本地正常构建就顺带完成了，不用记任何事。

判定原则沿用主流程：能不能播只看本机实测，不看主机名字猜。
扫出来的号一律标「待认领-<号>」，用户播一下报台名后再归位，避免频道表被未知台污染。
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone

import net

CST = timezone(timedelta(hours=8))
UA = {"User-Agent": "okhttp/3.12.0"}

# 上游清单：河南电信单播。用 api.github.com 而不是 raw，raw 直连经常 10054/超时。
UPSTREAM_API = ("https://api.github.com/repos/xisohi/CHINA-IPTV/"
                "contents/Unicast/henan/telecom.txt?ref=main")
UPSTREAM_RAW = ("https://raw.githubusercontent.com/xisohi/CHINA-IPTV/"
                "main/Unicast/henan/telecom.txt")

PENDING_GROUP = "新增待认领"
MAX_PENDING_CHANNELS = 80      # 一次最多收多少条，防止频道表被刷爆
MAX_TRIES = 3                  # 同一台主机的扫描重试上限


# ---------------------------------------------------------------- 工具


def now_iso() -> str:
    return datetime.now(CST).strftime("%Y-%m-%dT%H:%M:%S+08:00")


def host_key(url: str) -> str:
    """主机标识，带非默认端口。222.85.81.15:6060 与 222.85.69.6 算两台。"""
    u = urllib.parse.urlsplit(url)
    host = (u.hostname or "").lower()
    port = u.port
    return f"{host}:{port}" if port and port not in (80, 443) else host


def is_private_host(host: str) -> bool:
    """只关心运营商内网 IP，公网 CDN 不是「源池」性质，查了也没意义。"""
    h = host.split(":")[0]
    return bool(re.fullmatch(r"(10|127)\.\d+\.\d+\.\d+", h)
                or re.fullmatch(r"192\.168\.\d+\.\d+", h)
                or re.fullmatch(r"172\.(1[6-9]|2\d|3[01])\.\d+\.\d+", h)
                or re.fullmatch(r"222\.8[0-9]\.\d+\.\d+", h)
                or re.fullmatch(r"\d+\.\d+\.\d+\.\d+", h))


def read_upstream() -> str | None:
    for fetch in (_via_api, _via_raw):
        try:
            text = fetch()
            if text and "http" in text:
                return text
        except Exception:
            continue
    return None


def _via_api() -> str:
    req = urllib.request.Request(UPSTREAM_API, headers={
        "Accept": "application/vnd.github+json", "User-Agent": "watch/1.0"})
    data = json.load(urllib.request.urlopen(req, timeout=30))
    return base64.b64decode(data["content"]).decode("utf-8", "ignore")


def _via_raw() -> str:
    req = urllib.request.Request(UPSTREAM_RAW, headers=UA)
    return urllib.request.urlopen(req, timeout=30).read().decode("utf-8", "ignore")


def urls_in(text: str) -> list[str]:
    return re.findall(r"https?://[^\s,]+", text)


def known_hosts(root: str) -> set[str]:
    """本地四个源里已经用着的主机。不硬编码，以后加源自动跟上。"""
    out = set()
    cfg = os.path.join(root, "config")
    for name in sorted(os.listdir(cfg)):
        if not name.endswith(".m3u"):
            continue
        try:
            text = open(os.path.join(cfg, name), encoding="utf-8", errors="ignore").read()
        except OSError:
            continue
        for u in urls_in(text):
            out.add(host_key(u))
    return out


# ---------------------------------------------------------------- 发现


def load_state(root: str) -> dict:
    p = os.path.join(root, "output", "watchdog.json")
    if os.path.exists(p):
        try:
            return json.load(open(p, encoding="utf-8"))
        except Exception:
            pass
    return {"checked": None, "known": [], "upstream": [], "pending": [],
            "scanned": {}, "note": "上游新主机守望记录"}


def save_state(root: str, st: dict) -> None:
    p = os.path.join(root, "output", "watchdog.json")
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w", encoding="utf-8") as fh:
        json.dump(st, fh, ensure_ascii=False, indent=2)


def check(root: str, log=print) -> dict:
    """查一遍上游，更新 watchdog.json。云端和本地都能跑。"""
    st = load_state(root)
    text = read_upstream()
    if not text:
        log("[守望] 上游读取失败，保留原状态")
        return st

    up_hosts: dict[str, str] = {}
    for u in urls_in(text):
        up_hosts.setdefault(host_key(u), u)     # 每台主机留第一条做样本

    known = known_hosts(root)
    handled = set(st.get("scanned") or {})
    pending = {p["host"]: p for p in st.get("pending") or []}

    fresh = []
    for host, sample in up_hosts.items():
        if not is_private_host(host):
            continue
        if host in known or host in handled or host in pending:
            continue
        pending[host] = {"host": host, "sample": sample, "found": now_iso(), "tries": 0}
        fresh.append(host)

    st.update({
        "checked": now_iso(),
        "known": sorted(known),
        "upstream": sorted(up_hosts),
        "pending": sorted(pending.values(), key=lambda x: x["host"]),
    })
    save_state(root, st)

    if fresh:
        log(f"[守望] 发现上游新主机 {len(fresh)} 台：{', '.join(fresh)}")
        for host in fresh:
            log(f"        样本 {pending[host]['sample']}")
    else:
        log(f"[守望] 上游 {len(up_hosts)} 台主机，无新增（已知 {len(known)} 台）")
    return st


# ---------------------------------------------------------------- 模板反推


def parse_template(url: str) -> dict | None:
    """从样本 URL 反推「号位」，用来批量生成候选地址。

    两条已知体系的形态差异很大：
      69.6  → /PLTV/88888888/224/3221226993/index.m3u8      号是 10 位大整数
      81.15 → /PLTV1/60/index.m3u8?icpid=dxrm1             号是 1~4 位频道号
    取最靠右那一段数字作为号位，而不是取最长的：
      /PLTV/88888888/224/123/index.m3u8 这种路径里，88888888 是固定段、123 才是号，
      按长度挑会选中固定段，扫出来全是错地址。按位置挑则两条体系都对。
    认不出来就返回 None，宁可不扫也不乱猜。
    """
    u = urllib.parse.urlsplit(url)
    path = u.path
    # 只认「前后都不是字母数字」的独立数字段：否则 index.m3u8 的 8、PLTV1 的 1
    # 都会被当成号位，构造出来的地址全错。
    nums = list(re.finditer(r"(?<![0-9A-Za-z])\d{1,12}(?![0-9A-Za-z])", path))
    if not nums:
        return None

    m = nums[-1]
    s, e = m.start(), m.end()
    num = int(m.group())
    mode = "big" if len(m.group()) >= 8 else "short"

    template = path[:s] + "{num}" + path[e:]
    query = ("?" + u.query) if u.query else ""
    return {
        "host": host_key(url),
        "scheme": u.scheme,
        "netloc": u.netloc,
        "template": template,
        "query": query,
        "mode": mode,
        "sample_num": num,
    }


def candidates(tpl: dict, wide: bool) -> list[int]:
    if tpl["mode"] == "big":
        base = tpl["sample_num"]
        return list(range(base - 400, base + 401))
    if not wide:
        return list(range(1, 2101))
    out = list(range(1, 2101))
    for seg in (190000, 890000, 990000):
        out.extend(range(seg, seg + 1000))
    return sorted(set(out))


def build_url(tpl: dict, num: int) -> str:
    return f'{tpl["scheme"]}://{tpl["netloc"]}{tpl["template"].replace("{num}", str(num))}{tpl["query"]}'


# ---------------------------------------------------------------- 探活


def probe_m3u8(url: str, timeout: float = 4.0) -> bool:
    """只判「这个号在这台机器上存在且是播放列表」。

    注意这两台省网节点返回的都是多码率主播放列表（#EXTM3U + #EXT-X-STREAM-INF），
    没有 #EXTINF——那是媒体列表才有的标记，按 #EXTINF 判会把全部正常地址判成死链。
    """
    try:
        r = urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=timeout)
        if r.status != 200:
            return False
        head = r.read(2048).decode("utf-8", "ignore")
        if "#EXTM3U" not in head:
            return False
        return ("#EXT-X-STREAM-INF" in head or "#EXTINF" in head
                or any(l.strip() and not l.startswith("#") for l in head.splitlines()))
    except Exception:
        return False


def probe_playable(url: str, timeout: float = 6.0) -> bool:
    """第二级：把索引里的第一个分片真拉一段，≥1KB 才算能播。"""
    try:
        text = urllib.request.urlopen(
            urllib.request.Request(url, headers=UA), timeout=timeout).read().decode("utf-8", "ignore")
        base = url.rsplit("/", 1)[0]
        for line in text.splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            seg = line if line.startswith("http") else f"{base}/{line}"
            r = urllib.request.urlopen(urllib.request.Request(seg, headers=UA), timeout=timeout)
            return len(r.read(4096)) >= 1024
        return False
    except Exception:
        return False


def verify_playable(items: list[tuple[int, str]], workers: int = 10) -> list[tuple[int, str]]:
    """二级校验并发做，否则一百多个地址挨个拉分片要好几分钟。"""
    out: list[tuple[int, str]] = []
    if not items:
        return out
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futs = {pool.submit(probe_playable, u): (n, u) for n, u in items}
        for fut in as_completed(futs):
            if fut.result():
                out.append(futs[fut])
    return sorted(out)


def scan_host(tpl: dict, log=print, workers: int = 10) -> list[tuple[int, str]]:
    """先扫窄区，命中率够才扩到全段——避免对陌生主机盲扫几千个。"""
    def run(nums: list[int]) -> list[tuple[int, str]]:
        hits = []
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futs = {pool.submit(probe_m3u8, build_url(tpl, n)): n for n in nums}
            for fut in as_completed(futs):
                if fut.result():
                    hits.append((futs[fut], build_url(tpl, futs[fut])))
        return sorted(hits)

    if tpl["mode"] == "big":
        log(f"[扫描] 大 id 式，扩样本号 ±400 共 801 个")
        return run(candidates(tpl, wide=False))

    log("[扫描] 频道号式，先扫 1~2100")
    hits = run(candidates(tpl, wide=False))
    if len(hits) >= 3:
        log(f"[扫描] 窄区命中 {len(hits)} 条，扩到 190xxx/890xxx/990xxx 全段")
        seen = {n for n, _ in hits}
        hits += [h for h in run(candidates(tpl, wide=True)) if h[0] not in seen]
    elif hits:
        log(f"[扫描] 窄区只命中 {len(hits)} 条，不再扩段")
    else:
        log("[扫描] 窄区零命中，判定模板不适用")
    return hits


def local_ok(root: str) -> bool:
    """本机是不是河南电信本网：拿现有专网源的第一条探一下。"""
    cfg = os.path.join(root, "config")
    for name in ("src1.m3u", "src4.m3u", "src2.m3u", "src3.m3u"):
        p = os.path.join(cfg, name)
        if not os.path.exists(p):
            continue
        found = urls_in(open(p, encoding="utf-8", errors="ignore").read())
        if found and probe_m3u8(found[0]):
            return True
    return False


# ---------------------------------------------------------------- 落盘


def write_pending(root: str, rows: list[tuple[str, int, str]], log) -> int:
    """把扫到的号写成 src5.m3u + pending-channels.json，进「新增待认领」组。"""
    if not rows:
        return 0
    rows = rows[:MAX_PENDING_CHANNELS]
    cfg = os.path.join(root, "config")
    os.makedirs(cfg, exist_ok=True)

    lines = ['#EXTM3U', f'# 守望自动发现，台名未知，播一下报台名即可归位', ]
    chans = []
    used: dict[str, int] = {}
    for host, num, url in rows:
        name = f"待认领-{num}"
        if name in used:
            used[name] += 1
            name = f"{name}-{used[name]}"
        else:
            used[name] = 1
        lines.append(f'#EXTINF:-1 tvg-name="{name}" group-title="{PENDING_GROUP}",{name}')
        lines.append(url)
        chans.append({"name": name, "title": name, "group": PENDING_GROUP,
                      "logo": "", "aliases": [str(num), host]})

    with open(os.path.join(cfg, "src5.m3u"), "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")
    with open(os.path.join(cfg, "pending-channels.json"), "w", encoding="utf-8") as fh:
        json.dump({"channels": chans}, fh, ensure_ascii=False, indent=2)
    log(f"[落盘] {PENDING_GROUP} {len(chans)} 个台 → config/src5.m3u")
    return len(chans)


def scan_pending(root: str, log=print, force: bool = False) -> int:
    """处理 watchdog 里待扫的主机。云端会因探不到而自动跳过。"""
    st = load_state(root)
    pend = st.get("pending") or []
    if not pend:
        return 0

    if not local_ok(root):
        log("[守望] 本机探不到省专网，跳过扫描（云端 runner 属正常情况）")
        return 0

    if not force:
        pend = [p for p in pend if (p.get("tries") or 0) < MAX_TRIES]
    rows: list[tuple[str, int, str]] = []
    scanned = dict(st.get("scanned") or {})

    for item in pend:
        host, sample = item["host"], item["sample"]
        tpl = parse_template(sample)
        if not tpl:
            log(f"[守望] {host} 样本 URL 认不出号位，留待人工：{sample}")
            scanned[host] = {"at": now_iso(), "hits": 0, "manual": True}
            continue
        log(f"[守望] {host} 判定为 {tpl['mode']} 式，模板 {tpl['template']}{tpl['query']}")
        hits = scan_host(tpl, log)
        good = verify_playable(hits)
        good = [(host, n, u) for n, u in good]
        log(f"[守望] {host} 命中 {len(hits)} 条，二级校验通过 {len(good)} 条")
        rows.extend(good)
        scanned[host] = {"at": now_iso(), "hits": len(good)}
        item["tries"] = (item.get("tries") or 0) + 1

    added = write_pending(root, rows, log)
    st = load_state(root)
    st["scanned"] = scanned
    st["pending"] = [p for p in (st.get("pending") or [])
                     if p["host"] not in scanned or (p.get("tries") or 0) < MAX_TRIES]
    st["last_scan"] = now_iso()
    save_state(root, st)
    return added


def scan_if_pending(root: str, log=print) -> int:
    """给 run.py 用的静默入口：先自己查一遍上游，再看待办。

    必须本地自己查：本机不是 git 仓库（推仓库走 API），云端 runner 写进
    watchdog.json 的记录不会同步回来，只读本地状态就永远发现不了新主机。
    一次检查只是一个 HTTP 请求，几秒的事。
    """
    try:
        check(root, log=log)
    except Exception as exc:
        log(f"[守望] 上游检查失败，沿用上次状态：{exc}")
    try:
        return scan_pending(root, log=log)
    except Exception as exc:            # 守望失败绝不能拖垮正常构建
        log(f"[守望] 跳过：{exc}")
        return 0


def merge_pending_channels(root: str, channels: list[dict]) -> list[dict]:
    """把待认领台并入频道表（run.py 调用）。"""
    p = os.path.join(root, "config", "pending-channels.json")
    if not os.path.exists(p):
        return channels
    try:
        extra = json.load(open(p, encoding="utf-8")).get("channels") or []
    except Exception:
        return channels
    has = {c["name"] for c in channels}
    return channels + [c for c in extra if c["name"] not in has]


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(description="上游新主机守望")
    ap.add_argument("--root", default=os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    ap.add_argument("--check", action="store_true", help="只查上游主机（云端可跑）")
    ap.add_argument("--scan", action="store_true", help="扫描待处理主机（需本网）")
    ap.add_argument("--force", action="store_true", help="忽略重试次数上限")
    args = ap.parse_args()

    def log(msg: str) -> None:
        print(msg, flush=True)

    if not args.check and not args.scan:
        args.check = True
    if args.check:
        check(args.root, log=log)
    if args.scan:
        n = scan_pending(args.root, log=log, force=args.force)
        log(f"[守望] 本次新增待认领 {n} 个")
    return 0


if __name__ == "__main__":
    sys.exit(main())
