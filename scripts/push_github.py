"""把项目推到 GitHub，不依赖本机装 git —— 直接走 Contents API。

为什么要这么干：这台机器上没有 git，装一个只为推二十几个文件不划算，
而 Contents API 一个文件一个 PUT，二十几次请求就能把整棵树建起来。

用法（token 不要写进命令行历史，用环境变量）：
    setx GH_TOKEN ghp_xxx        # 或者只在当前会话 $env:GH_TOKEN="ghp_xxx"
    python scripts/push_github.py --message "init: 专网优先直播源"

token 权限：fine-grained PAT，只勾选本仓库的 Contents: Read and write 即可。
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

API = "https://api.github.com"
SKIP_DIRS = {".cache", ".git", "__pycache__", "node_modules"}
SKIP_FILES = {".DS_Store", "Thumbs.db"}
# 不上传的文件：说明文档、本地选源页副本，以及带地域/节点名的中间产物。
SKIP_PATHS = {"README.md", "docs/index.html", "docs/项目梳理.md"}
SKIP_PREFIXES = ("output/henan-", "output/n2-new", "output/telecom-")
SKIP_NAMES = {"output/id-scan.json", "output/unidentified.m3u", "output/report.md",
              # 扫号阶段的中间产物：只在本地看，不进公开仓库
              "output/clean.m3u", "output/clean-list.md", "output/hd-all.m3u",
              "output/hd-inventory.md", "output/channel-hd-count.md",
              "output/channel-groups.md", "output/to-remove.md",
              "output/unidentified-33.m3u", "output/unidentified-33.md",
              # 过期文档与已废弃的官方 CDN 校验结果
              "output/线路分布.md", "output/official-verify.json",
              # 配置备份只在本地留档
              "config/channels.json.bak", "config/channels.json.bak2",
              # 移动池：本机测不了，池文件与产物都不上传，只在本地留档
              "config/pool-cmcc.json", "output/cmcc.m3u"}


def collect(root: str) -> list[str]:
    paths = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        for name in filenames:
            if name in SKIP_FILES or name.endswith((".pyc", ".zip")):
                continue
            full = os.path.join(dirpath, name)
            rel = os.path.relpath(full, root).replace("\\", "/")
            if rel in SKIP_PATHS or rel in SKIP_NAMES or rel.startswith(SKIP_PREFIXES):
                continue
            paths.append(rel)
    return sorted(paths)


def request(method: str, url: str, token: str, payload: dict | None = None,
            raw: bool = False) -> tuple[int, dict | bytes]:
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Authorization", f"Bearer {token}")
    req.add_header("Accept", "application/vnd.github+json")
    req.add_header("User-Agent", "cctv-live-push")
    if data:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=40) as resp:
            body = resp.read()
            return resp.status, (body if raw else json.loads(body or b"{}"))
    except urllib.error.HTTPError as exc:
        body = exc.read()
        try:
            return exc.code, json.loads(body or b"{}")
        except ValueError:
            return exc.code, {"message": body.decode("utf-8", "ignore")[:200]}
    except Exception as exc:  # 10053/10054 这类连接被重置，不算 HTTP 错误，单独兜住
        return 0, {"message": f"{type(exc).__name__}: {exc}"}


def blob_sha(content: bytes) -> str:
    """GitHub 返回的 sha 就是 git blob 对象的 sha1，本地算一遍就能判断「要不要重传」。"""
    import hashlib
    h = hashlib.sha1()
    h.update(b"blob %d\0" % len(content))
    h.update(content)
    return h.hexdigest()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default=os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    ap.add_argument("--repo", default="773608860/node-cache-mirror")
    ap.add_argument("--branch", default="main")
    ap.add_argument("--message", default="chore: 初始化项目")
    args = ap.parse_args()

    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if not token:
        print("缺少 GH_TOKEN 环境变量；先 $env:GH_TOKEN=\"ghp_xxx\"", file=sys.stderr)
        return 2

    files = collect(args.root)
    print(f"准备推送 {len(files)} 个文件到 {args.repo}@{args.branch}")

    ok, skipped, failed = 0, 0, []
    for rel in files:
        path = os.path.join(args.root, rel)
        with open(path, "rb") as fh:
            raw_bytes = fh.read()
        content = base64.b64encode(raw_bytes).decode()

        # 已存在就带上 sha，否则 API 会 422；内容没变就跳过，省请求也省时间
        status, meta = request(
            "GET", f"{API}/repos/{args.repo}/contents/{urllib.parse.quote(rel)}?ref={args.branch}",
            token)
        sha = meta.get("sha") if status == 200 and isinstance(meta, dict) else None
        if sha and sha == blob_sha(raw_bytes):
            skipped += 1
            print(f"  = {rel}（无变化）")
            continue

        payload = {"message": f"{args.message} ({rel})", "content": content,
                   "branch": args.branch}
        if sha:
            payload["sha"] = sha

        for attempt in range(3):
            status, resp = request(
                "PUT", f"{API}/repos/{args.repo}/contents/{urllib.parse.quote(rel)}",
                token, payload)
            if status in (200, 201):
                break
            time.sleep(1.5 * (attempt + 1))  # 连接被重置时退避重试，别一口气放弃

        if status in (200, 201):
            ok += 1
            print(f"  ✓ {rel}")
        else:
            failed.append((rel, status, resp.get("message", "") if isinstance(resp, dict) else ""))
            print(f"  ✗ {rel}  status={status}")
        time.sleep(0.15)

    print(f"\n新增/更新 {ok}，无变化 {skipped}，失败 {len(failed)}（共 {len(files)}）")
    for rel, status, msg in failed:
        print(f"  失败：{rel} → {status} {msg}")
    return 0 if not failed else 1


if __name__ == "__main__":
    sys.exit(main())
