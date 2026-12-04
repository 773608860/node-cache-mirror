"""运营商归属识别（电信 / 联通 / 移动 / 其他）。

数据源是 gaoyifan/china-operator-ip 的 IP 段列表，每天自动更新，免注册免 key。
判定逻辑：最长前缀匹配 → 命中运营商段则归该运营商；只命中 china.txt 的算「其他国内」（多为 BGP/云）；
都不命中的算「境外」。
"""
from __future__ import annotations

import ipaddress
import json
import os
import socket
from typing import Iterable

from net import fetch_text

BASE = "https://raw.githubusercontent.com/gaoyifan/china-operator-ip/ip-lists/"
OPERATOR_FILES = {
    "telecom": "chinanet.txt",
    "unicom": "unicom.txt",
    "mobile": "cmcc.txt",
    "cernet": "cernet.txt",
    "drpeng": "drpeng.txt",
}
CHINA_FILE = "china.txt"

LABEL = {
    "telecom": "电信",
    "unicom": "联通",
    "mobile": "移动",
    "cernet": "教育网",
    "drpeng": "鹏博士",
}
OTHER_CN = "其他国内"
FOREIGN = "境外"
UNKNOWN = "未知"

# 常见运营商 ASN，域名解析结果被 CDN 误导时作为二次确认
ASN_HINT = {
    4134: "telecom", 4809: "telecom", 23764: "telecom",
    4837: "unicom", 9929: "unicom", 17621: "unicom",
    9808: "mobile", 56040: "mobile", 56041: "mobile", 24444: "mobile",
}

socket.setdefaulttimeout(3.0)


def _expand(line: str) -> Iterable[ipaddress.IPv4Network]:
    line = line.strip()
    if not line or line.startswith("#") or line.startswith("//"):
        return
    try:
        if "/" in line and " " not in line:
            yield ipaddress.ip_network(line, strict=False)
            return
        parts = line.replace(",", " ").replace("\t", " ").split()
        if len(parts) == 2 and parts[1].isdigit():
            yield ipaddress.ip_network(f"{parts[0]}/{parts[1]}", strict=False)
        elif len(parts) == 2:
            start = ipaddress.ip_address(parts[0])
            end = ipaddress.ip_address(parts[1])
            yield from ipaddress.summarize_address_range(start, end)
    except ValueError:
        return


class AsnDB:
    def __init__(self):
        self.prefix: dict[int, dict[int, str]] = {}
        self.china: dict[int, set[int]] = {}

    def _add(self, net: ipaddress.IPv4Network, label: str, china: bool = False) -> None:
        if not isinstance(net, ipaddress.IPv4Network):
            return
        # 关键：桶的键必须是「右移到前缀长度」后的值，否则查找时永远对不上
        key = int(net.network_address) >> (32 - net.prefixlen)
        bucket = self.prefix.setdefault(net.prefixlen, {})
        bucket.setdefault(key, label)
        if china:
            self.china.setdefault(net.prefixlen, set()).add(key)

    def classify(self, ip: str | None) -> str:
        if not ip:
            return UNKNOWN
        try:
            addr = ipaddress.ip_address(ip)
        except ValueError:
            return UNKNOWN
        if isinstance(addr, ipaddress.IPv6Address):
            return OTHER_CN  # IPv6 段库未覆盖，保守归为其他国内
        value = int(addr)
        for masklen in range(32, -1, -1):
            key = value >> (32 - masklen)
            label = self.prefix.get(masklen, {}).get(key)
            if label:
                return label
        for masklen in range(32, -1, -1):
            key = value >> (32 - masklen)
            if key in self.china.get(masklen, ()):
                return OTHER_CN
        return FOREIGN

    @classmethod
    def load(cls, cache_dir: str, refresh: bool = True) -> "AsnDB":
        os.makedirs(cache_dir, exist_ok=True)
        db = cls()
        for key, fname in OPERATOR_FILES.items():
            path = os.path.join(cache_dir, fname)
            text = None
            if refresh:
                text = _download(BASE + fname)
            if text is None and os.path.exists(path):
                text = open(path, encoding="utf-8", errors="ignore").read()
            if text:
                _write(path, text)
                for net in _expand_many(text):
                    db._add(net, LABEL[key])
        text = None
        if refresh:
            text = _download(BASE + CHINA_FILE)
        path = os.path.join(cache_dir, CHINA_FILE)
        if text is None and os.path.exists(path):
            text = open(path, encoding="utf-8", errors="ignore").read()
        if text:
            _write(path, text)
            for net in _expand_many(text):
                db._add(net, OTHER_CN, china=True)
        return db


def _expand_many(text: str) -> Iterable[ipaddress.IPv4Network]:
    for line in text.splitlines():
        yield from _expand(line)


def _download(url: str) -> str | None:
    try:
        return fetch_text(url, timeout=40)
    except Exception:
        return None


def _write(path: str, text: str) -> None:
    try:
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)
    except OSError:
        pass


_HOST_CACHE: dict[str, str | None] = {}


def host_to_ip(host: str) -> str | None:
    if host in _HOST_CACHE:
        return _HOST_CACHE[host]
    ip: str | None = None
    try:
        ip = socket.gethostbyname(host)
    except Exception:
        ip = None
    _HOST_CACHE[host] = ip
    return ip
