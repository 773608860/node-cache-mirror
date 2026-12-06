# inventory：扫号与清洗工具链

这四个脚本是 2026-12 那轮「两平台全量扫号 → 认台 → 清洗 → 落库」的实际执行链，
从 `.cache/` 里提升进来，目的是换机器时能原样复现，而不是只剩一份结论。

| 脚本 | 作用 | 出网 |
|---|---|---|
| `scan_all.py` | 两个平台号段全量扫描 + SPS 实测分辨率 + 播放校验，结果断点续跑 | 是（大量） |
| `gen_report.py` | 读扫描结果，按频道汇总 1080p+ 线路数与逐条明细，产 `hd-inventory.md`、`hd-all.m3u` | 否 |
| `apply_clean.py` | 按既定规则清洗：删县级台/健康类/付费专业台/代号台，冗余只留 CCTV-1 与 CCTV-5+ 各 4 条 | 否 |
| `migrate_clean.py` | 把清洗后的清单落成 `config/channels.json` + `output/lines.json`，之后 `run.py --carry-local` 重渲染 | 否 |

## 用法

```powershell
python scripts\inventory\scan_all.py --phase discover
python scripts\inventory\scan_all.py --phase measure
python scripts\inventory\gen_report.py
python scripts\inventory\apply_clean.py
python scripts\inventory\migrate_clean.py
python scripts\run.py --no-probe --carry-local --no-verify --no-refresh --out-cap 4 --strict
python scripts\selftest.py
```

## 注意

- **扫号会打到 `222.85.69.6`，这个节点吃不住高并发**：48 并发连跑 4 次会让整台机器 503 约 5 分钟。
  `scan_all.py` 里 69.6 的并发已经压到 12、并且带随机 pause，别再往上调。
- 扫描中间态在 `.cache/scanall/`（`raw.jsonl` 命中、`meas.jsonl` 测量），可以断了再跑，已扫过的号不会重扫。
- `apply_clean.py` 里的 `DROP` / `TRIM2` / `KEEP4` 是那轮清洗的最终决策，改规则就改这三个集合。
- `migrate_clean.py` 会覆写 `config/channels.json` 并把旧版存成 `channels.json.bak2`（已在 gitignore 里）。
