"""命令行入口。

本地跑：  python scripts/run.py            # 并发 16，自带 15 分钟冷却
CI 跑：   python scripts/run.py --strict --carry-local
调试：   python scripts/run.py --no-probe --probe-cap 3      # 不联网探测，只用前 3 条生成
自检：   python scripts/selftest.py                        # 不联网，只校验产物结构
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time

import pipeline
import net


def load_json(path: str) -> dict:
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def main() -> int:
    parser = argparse.ArgumentParser(description="生成河南电信省专网直播源（专网清单聚合 + 探活 + 画质优先排序）")
    parser.add_argument("--root", default=os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    parser.add_argument("--workers", type=int, default=16, help="探测并发数（省网节点吃不住高并发，默认 16）")
    parser.add_argument("--cooldown", type=int, default=15, help="两次真实探活之间的最小间隔（分钟）")
    parser.add_argument("--force", action="store_true", help="无视冷却，强行开跑")
    parser.add_argument("--timeout", type=float, default=3.5, help="单个地址超时（秒）")
    parser.add_argument("--probe-cap", type=int, default=24, help="每频道最多探测多少条候选")
    parser.add_argument("--out-cap", type=int, default=2, help="每频道最终保留多少条线路（1 主 + 1 备）")
    parser.add_argument("--no-probe", action="store_true", help="跳过网络探测（仅调试产物格式）")
    parser.add_argument("--no-refresh", action="store_true", help="ASN/EPG 只用本地缓存，不联网刷新")
    parser.add_argument("--strict", action="store_true", help="产物校验失败时退出码非 0（CI 用）")
    parser.add_argument("--no-verify", action="store_true", help="跳过「拉真分片」的第三级校验（只验 m3u8 是否 200）")
    parser.add_argument("--carry-local", action="store_true",
                        help="沿用上次已验证的省专网线路（CI 用：境外 runner 探不到省网，重探会把主轨误杀成空）")
    parser.add_argument("--no-identity", action="store_true",
                        help="跳过探测前的出口身份校验（默认会校验，视角不对就中止）")
    args = parser.parse_args()

    root = args.root
    config_dir = os.path.join(root, "config")

    def log(msg: str) -> None:
        print(msg, flush=True)

    sources = load_json(os.path.join(config_dir, "sources.json"))["sources"]

    channels = load_json(os.path.join(config_dir, "channels.json"))["channels"]

    enabled = [s for s in sources if s.get("enabled", True)]
    if not enabled:
        print("没有可用上游，检查 config/sources.json", file=sys.stderr)
        return 2

    # 探活冷却。省网节点扛不住连跑：实测连着 4 次 48 并发的全量之后，
    # 222.85.69.6 整台 503（连根路径都不回），81.15 却一直正常。
    # 所以两次真探测之间必须隔开。--carry-local 和 --no-probe 都不出网，不受限。
    probe_will_run = not args.no_probe and not args.carry_local

    # 探测前先确认视角没被代理或换网改写。探活只在「探测视角 == 使用视角」时成立，
    # 视角一变 202 个台会整批误判，现象和节点故障一模一样。--carry-local/--no-probe 不出网，跳过。
    if probe_will_run and not args.no_identity:
        ident = net.check_probe_identity(timeout=max(4.0, args.timeout))
        log(f"探测身份：{ident.summary()}")
        for note in ident.notes:
            log("  ! " + note)
        if ident.verdict == "abort" and not args.force:
            print("探测视角不对，已中止。确认无误要强行跑就加 --force。", file=sys.stderr)
            return 4

    stamp_path = os.path.join(root, ".cache", "last_scan.json")
    if probe_will_run and not args.force:
        last = 0.0
        if os.path.exists(stamp_path):
            try:
                last = float(json.load(open(stamp_path, encoding="utf-8")).get("ts", 0))
            except (OSError, ValueError):
                last = 0.0
        if last:
            waited = (time.time() - last) / 60
            if waited < args.cooldown:
                print(f"距上次探活才 {waited:.0f} 分钟，冷却要求 {args.cooldown} 分钟。", file=sys.stderr)
                print("这次不出网，直接退。确实要跑就加 --force。", file=sys.stderr)
                return 3

    result = pipeline.build(
        root=root,
        sources=enabled,
        channels=channels,
        log=log,
        workers=args.workers,
        timeout=args.timeout,
        probe_cap=args.probe_cap,
        out_cap=args.out_cap,
        do_probe=not args.no_probe,
        refresh_refs=not args.no_refresh,
        do_verify=not args.no_verify,
        carry_local=args.carry_local,
    )

    # 只有真探测过才刷冷却时间戳，避免 --no-probe 调试把冷却计时重置
    if probe_will_run:
        os.makedirs(os.path.dirname(stamp_path), exist_ok=True)
        try:
            with open(stamp_path, "w", encoding="utf-8") as fh:
                json.dump({"ts": time.time()}, fh)
        except OSError:
            pass

    meta = result["meta"]
    print(f"\n频道 {meta['channels_live']}/{len(channels)}，通过率 {meta['pass_rate']}，耗时 {meta['elapsed']}s")
    if result["problems"]:
        print("\n[校验未通过]", file=sys.stderr)
        for item in result["problems"]:
            print(f"  - {item}", file=sys.stderr)
        return 1 if args.strict else 0
    print("产物校验通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())

