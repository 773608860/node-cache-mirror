"""命令行入口。

本地跑：  python scripts/run.py --workers 32
CI 跑：   python scripts/run.py --strict
调试：   python scripts/run.py --no-probe --probe-cap 3      # 不联网探测，只用前 3 条生成
"""
from __future__ import annotations

import argparse
import json
import os
import sys

import pipeline
import watch


def load_json(path: str) -> dict:
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def main() -> int:
    parser = argparse.ArgumentParser(description="生成央视+卫视直播源（多上游聚合 + 探活 + 运营商分组）")
    parser.add_argument("--root", default=os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    parser.add_argument("--workers", type=int, default=40, help="探测并发数")
    parser.add_argument("--timeout", type=float, default=3.5, help="单个地址超时（秒）")
    parser.add_argument("--probe-cap", type=int, default=24, help="每频道最多探测多少条候选")
    parser.add_argument("--out-cap", type=int, default=2, help="每频道最终保留多少条线路（1 主 + 1 备）")
    parser.add_argument("--no-probe", action="store_true", help="跳过网络探测（仅调试产物格式）")
    parser.add_argument("--no-refresh", action="store_true", help="ASN/EPG 只用本地缓存，不联网刷新")
    parser.add_argument("--strict", action="store_true", help="产物校验失败时退出码非 0（CI 用）")
    parser.add_argument("--no-official", action="store_true", help="不注入官方 CDN 轨")
    parser.add_argument("--no-verify", action="store_true", help="跳过「拉真分片」的第三级校验（只验 m3u8 是否 200）")
    parser.add_argument("--carry-local", action="store_true",
                        help="沿用上次已验证的省专网线路（CI 用：境外 runner 探不到省网，重探会把主轨误杀成空）")
    parser.add_argument("--no-watch", action="store_true",
                        help="不检查上游新主机（默认会检查，只有真有新主机时才扫描）")
    args = parser.parse_args()

    root = args.root
    config_dir = os.path.join(root, "config")

    def log(msg: str) -> None:
        print(msg, flush=True)

    sources = load_json(os.path.join(config_dir, "sources.json"))["sources"]

    # 守望：上游若冒出第三台主机，本机构建时顺带扫掉；云端探不到省网会自动跳过。
    # 没待扫任务时这一步零成本，不联网。
    if not args.no_watch:
        watch.scan_if_pending(root, log=log)

    channels = load_json(os.path.join(config_dir, "channels.json"))["channels"]
    channels = watch.merge_pending_channels(root, channels)

    enabled = [s for s in sources if s.get("enabled", True)]
    if not enabled:
        print("没有可用上游，检查 config/sources.json", file=sys.stderr)
        return 2

    pinned_path = os.path.join(config_dir, "pinned.json")
    pinned = load_json(pinned_path)["channels"] if os.path.exists(pinned_path) else {}

    # 官方 CDN 轨：默认读 verify3 的校验结果（超过 36 小时视为过期，宁可不注入也不注入死链）
    official = pipeline.load_official(root)
    if args.no_official:
        official = []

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
        pinned=pinned,
        official=official,
        do_verify=not args.no_verify,
        carry_local=args.carry_local,
    )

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

