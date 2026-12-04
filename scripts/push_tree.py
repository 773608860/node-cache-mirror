"""一次性把整棵树写进 GitHub：建 tree → 建 commit → 更新 ref，总共 3-4 次请求。

为什么不用逐个文件 PUT：这台机器到 api.github.com 的连接会被间歇重置，
33 个文件 = 66 次往返，跑到一半就断。改成一次性提交，断了重跑一次也就几秒。
"""
from __future__ import annotations

import argparse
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


def collect(root: str) -> list[str]:
    paths = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        for name in filenames:
            if name in SKIP_FILES or name.endswith((".pyc", ".zip")):
                continue
            paths.append(os.path.relpath(os.path.join(dirpath, name), root).replace("\\", "/"))
    return sorted(paths)


def request(method: str, url: str, token: str, payload=None, retries: int = 4):
    data = json.dumps(payload).encode() if payload is not None else None
    last = None
    for attempt in range(retries):
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("Authorization", f"Bearer {token}")
        req.add_header("Accept", "application/vnd.github+json")
        req.add_header("User-Agent", "cctv-live-push")
        if data:
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                return resp.status, json.loads(resp.read() or b"{}")
        except urllib.error.HTTPError as exc:
            body = exc.read()
            try:
                return exc.code, json.loads(body or b"{}")
            except ValueError:
                return exc.code, {"message": body.decode("utf-8", "ignore")[:200]}
        except Exception as exc:
            last = f"{type(exc).__name__}: {exc}"
            time.sleep(1.5 * (attempt + 1))
    return 0, {"message": last or "连接失败"}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default=os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    ap.add_argument("--repo", default="773608860/node-cache-mirror")
    ap.add_argument("--branch", default="main")
    ap.add_argument("--message", default="chore: 初始化项目")
    args = ap.parse_args()

    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if not token:
        print("缺少 GH_TOKEN", file=sys.stderr)
        return 2

    files = collect(args.root)
    print(f"文件 {len(files)} 个，目标 {args.repo}@{args.branch}")

    # 现有分支 → 拿到父 commit 和 base_tree（已存在的文件不需要重复写内容）
    status, ref = request("GET", f"{API}/repos/{args.repo}/git/refs/heads/{args.branch}", token)
    parent = ref["object"]["sha"] if status == 200 else None
    base_tree = None
    if parent:
        st, commit = request("GET", f"{API}/repos/{args.repo}/git/commits/{parent}", token)
        if st == 200:
            base_tree = commit["tree"]["sha"]

    tree = []
    for rel in files:
        with open(os.path.join(args.root, rel), "rb") as fh:
            text = fh.read().decode("utf-8")
        tree.append({"path": rel, "mode": "100644", "type": "blob", "content": text})

    payload = {"tree": tree}
    if base_tree:
        payload["base_tree"] = base_tree
    status, resp = request("POST", f"{API}/repos/{args.repo}/git/trees", token, payload)
    if status not in (200, 201):
        print(f"建 tree 失败 {status}: {resp.get('message')}", file=sys.stderr)
        return 1
    tree_sha = resp["sha"]
    print(f"tree 已建：{tree_sha[:10]}（{len(resp.get('tree', []))} 项）")

    commit_payload = {"message": args.message, "tree": tree_sha, "parents": [parent] if parent else []}
    status, resp = request("POST", f"{API}/repos/{args.repo}/git/commits", token, commit_payload)
    if status not in (200, 201):
        print(f"建 commit 失败 {status}: {resp.get('message')}", file=sys.stderr)
        return 1
    commit_sha = resp["sha"]
    print(f"commit 已建：{commit_sha[:10]}")

    if parent:
        status, resp = request("PATCH", f"{API}/repos/{args.repo}/git/refs/heads/{args.branch}",
                               token, {"sha": commit_sha, "force": False})
        action = "更新"
    else:
        status, resp = request("POST", f"{API}/repos/{args.repo}/git/refs", token,
                               {"ref": f"refs/heads/{args.branch}", "sha": commit_sha})
        action = "创建"
    if status not in (200, 201):
        print(f"{action} ref 失败 {status}: {resp.get('message')}", file=sys.stderr)
        return 1

    print(f"分支 {args.branch} 已{action} → https://github.com/{args.repo}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
