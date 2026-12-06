"""环境自检：确认「我现在从哪条网出去」，以及这个视角能不能用来判断 IPTV 源可用性。

为什么单独做一个入口
--------------------
探活结果只在「探测视角 == 使用视角」时成立。本机常年开着代理上 GitHub，
一旦代理改了分流规则、或者换了网络，202 个台会整批误判，而现象跟「节点挂了」
一模一样，很容易白排查半天。所以真探测前先跑这个，比事后对账便宜得多。

判定口径
--------
以「省网节点能不能连上」为准，那是最贴近使用端的硬指标；ASN 只做诊断。
双线/BGP 出口也能通，不该因为 ASN 不是 4134 就拒绝出结果。

用法
----
  python scripts/check_env.py            # 完整报告
  python scripts/check_env.py --quiet    # 只打一行结论
退出码：0 = 可以跑；4 = 别跑，跑了也是错的。
"""
from __future__ import annotations

import argparse
import os
import sys

import net


def system_proxy() -> str:
    if os.name != "nt":
        return os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy") or "未设置"
    try:
        import winreg

        key = winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Internet Settings",
        )
        enable = winreg.QueryValueEx(key, "ProxyEnable")[0]
        server = winreg.QueryValueEx(key, "ProxyServer")[0]
        return f"{server}（已开启）" if enable else "未开启"
    except Exception as exc:  # 非 Windows 或无权限
        return f"读不到（{type(exc).__name__}）"


def main() -> int:
    parser = argparse.ArgumentParser(description="探测环境自检")
    parser.add_argument("--quiet", action="store_true", help="只输出一行结论")
    parser.add_argument("--timeout", type=float, default=6.0)
    args = parser.parse_args()

    ident = net.check_probe_identity(timeout=args.timeout)

    if not args.quiet:
        print("系统代理       : " + system_proxy())
        print("直连出口       : " + (ident.ip or "查不到") + " / " + (ident.asn or "ASN 未知") + " / " + (ident.isp or "未知"))
        print("专网节点       : " + (("可达 %dms" % ident.node_ms) if ident.node_ok else ("不可达（" + (ident.node_err or "无响应") + "）")))
        print("探测是否走代理 : 否。net.fetch 对国内地址强制直连，不受系统代理影响")

    tag = {"ok": "可以跑", "warn": "可以跑（口径存疑）", "abort": "别跑"}[ident.verdict]
    print(f"[{ident.verdict}] {tag}｜{ident.summary()}")
    for note in ident.notes:
        print("  - " + note)

    return 0 if ident.verdict in ("ok", "warn") else 4


if __name__ == "__main__":
    sys.exit(main())
