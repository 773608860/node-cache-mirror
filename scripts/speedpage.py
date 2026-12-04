"""生成「选源台」：一份 lines.json（机器可读）+ 一页 speedtest.html（人可读）。

为什么要有这两个东西：
播放器（APTV）只能按 m3u 顺序播放，看不到某条线路现在多少毫秒、实际多少分辨率。
所以把「每条线路的实测数据」单独摊开成一个页面：在你自己的网里点一下就能实测量延迟，
按延迟排序、按分辨率筛，挑好之后把地址复制回播放器，或者直接确认 m3u 顺序对不对。
"""
from __future__ import annotations

import json
import os

KIND_LABEL = {"local": "省专网", "official": "官方CDN", "public": "公网"}


def load_resolution(output_dir: str) -> dict:
    """读取 measure.py 产出的实际分辨率表。缺文件就返回空表，页面按标称画质显示。"""
    path = os.path.join(output_dir, "resolution.json")
    if not os.path.exists(path):
        return {}
    try:
        data = json.load(open(path, encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data.get("urls", {})


def _fmt_bps(bps: int | float | None) -> str:
    if not bps:
        return "-"
    mbps = float(bps) / 1_000_000
    return f"{mbps:.1f} Mbps"


def build_lines(channels: list[dict], lines: dict[str, list[dict]],
                per_channel: int = 3) -> dict:
    out = []
    for group in ("央视", "卫视", "河南本地", "河南地市", "付费频道", "4K/8K"):
        for ch in channels:
            if ch["group"] != group:
                continue
            recs = lines.get(ch["name"], [])[:per_channel]
            if not recs:
                continue
            items = []
            for idx, rec in enumerate(recs, 1):
                w, h = rec.get("w") or 0, rec.get("h") or 0
                bps = rec.get("seg_bps") or 0
                if bps >= 12_000_000:
                    tier = "4K 级"
                elif bps >= 4_000_000:
                    tier = "高清"
                elif bps > 0:
                    tier = "低码"
                else:
                    tier = "未知"
                items.append({
                    "n": idx,
                    "url": rec["url"],
                    "kind": KIND_LABEL.get(rec.get("kind"), "公网"),
                    "ms": rec.get("ms", 0),
                    "unprobed": bool(rec.get("unprobed")),
                    "verified": bool(rec.get("verified", True)),
                    "width": w,
                    "height": h,
                    "resolution": f"{w}x{h}" if w and h else "",
                    "declared": bool(rec.get("res_declared")),
                    "tier": tier,
                    "codec": "",
                    "bps": bps,
                    "bps_text": _fmt_bps(bps),
                    "source": rec.get("source", ""),
                })
            out.append({"name": ch["title"], "group": group, "logo": ch.get("logo", ""),
                        "lines": items})
    return {"channels": out}


HTML = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>直播源选源台</title>
<style>
:root{--bg:#0f1115;--card:#171a21;--line:#252a34;--txt:#e6e9ef;--dim:#8b93a3;--ok:#3ddc97;--warn:#ffb84d;--bad:#ff6b6b}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--txt);font:14px/1.6 -apple-system,"PingFang SC","Microsoft YaHei",sans-serif}
header{position:sticky;top:0;z-index:9;background:rgba(15,17,21,.94);backdrop-filter:blur(8px);border-bottom:1px solid var(--line);padding:14px 18px}
h1{font-size:17px;margin:0 0 8px}
.sub{color:var(--dim);font-size:12px}
.bar{display:flex;flex-wrap:wrap;gap:8px;margin-top:10px;align-items:center}
button{cursor:pointer;border:1px solid var(--line);background:#1e222b;color:var(--txt);border-radius:8px;padding:7px 12px;font-size:13px}
button:hover{border-color:#3b4250}
button.primary{background:#2f6df6;border-color:#2f6df6;color:#fff}
button:disabled{opacity:.5;cursor:not-allowed}
input[type=search]{background:#1e222b;border:1px solid var(--line);color:var(--txt);border-radius:8px;padding:7px 10px;font-size:13px;min-width:160px}
.stats{color:var(--dim);font-size:12px;margin-left:auto}
main{padding:14px 18px 60px}
table{width:100%;border-collapse:collapse;background:var(--card);border-radius:12px;overflow:hidden}
th,td{padding:9px 10px;border-bottom:1px solid var(--line);text-align:left;vertical-align:middle;font-size:13px}
th{color:var(--dim);font-weight:500;background:#1b1f27;position:sticky;top:0}
tr.ch td{background:#1b2130;font-weight:600}
tr.ch td:first-child{border-left:3px solid #2f6df6}
td.ms{font-variant-numeric:tabular-nums;white-space:nowrap}
td.url{color:var(--dim);word-break:break-all;font-size:11px;max-width:420px}
.tag{display:inline-block;padding:1px 7px;border-radius:6px;font-size:12px}
.t-local{background:rgba(61,220,151,.14);color:var(--ok)}
.t-official{background:rgba(47,109,246,.16);color:#7aa7ff}
.t-public{background:rgba(139,147,163,.16);color:var(--dim)}
.res{font-variant-numeric:tabular-nums}
.res b{color:#fff}
.res4k{color:var(--ok)}
.hint{color:var(--dim);font-size:12px;margin-top:14px;line-height:1.8}
.copy{font-size:12px;padding:4px 8px}
</style>
</head>
<body>
<header>
  <h1>直播源选源台</h1>
  <div class="sub" id="built"></div>
  <div class="bar">
    <input type="search" id="q" placeholder="搜频道，如 CCTV 或 卫视">
    <select id="grp" style="background:#1e222b;border:1px solid var(--line);color:var(--txt);border-radius:8px;padding:7px 10px;font-size:13px">
      <option value="">全部分组</option><option>央视</option><option>卫视</option><option>河南本地</option><option>河南地市</option><option>付费频道</option><option>4K/8K</option>
    </select>
    <button class="primary" id="btn-all">一键实测全部线路</button>
    <button id="btn-fast">只显示每台最快</button>
    <button id="btn-local">只看省专网</button>
    <span class="stats" id="stats"></span>
  </div>
</div>
</header>
<main>
  <table>
    <thead><tr><th style="width:44px">#</th><th>类型</th><th style="width:120px">实测分辨率</th><th style="width:96px">码率</th><th style="width:92px">构建延迟</th><th style="width:106px">实时延迟</th><th>地址</th><th style="width:60px"></th></tr></thead>
    <tbody id="tb"></tbody>
  </table>
  <p class="hint">
    「构建延迟」是构建时用本机（你的电信网）实测的首字节耗时，静态值。<br>
    「实时延迟」由这个页面在你当前网络里现测：受浏览器跨域限制，测的是「请求发出到响应开始」的时间，
    能反映排序，不等于播放器里的起播耗时；404 也可能被算成通，因此以「构建延迟 + 能否播放」为准。<br>
    一条线路在播放器里播不动，直接换下一条——列表里每台 3 条就是给你手动切的。
  </p>
</main>
<script id="data" type="application/json">__DATA__</script>
<script>
const DATA = JSON.parse(document.getElementById('data').textContent);
const CH = DATA.channels;
const KINDCLS = {'省专网':'t-local','官方CDN':'t-official','公网':'t-public'};
let onlyFast = false, onlyLocal = false, measured = {};

function fmtRes(l){
  if(l.resolution){
    const big = l.width >= 2560;
    const tag = l.declared ? '<span style="font-size:11px;color:#8b93a3"> 标称</span>' : '';
    return '<span class="res'+(big?' res4k':'')+'"><b>'+l.resolution+'</b>'+tag+'</span>';
  }
  return '<span style="color:#8b93a3">未声明</span>';
}
function rows(){
  const q = document.getElementById('q').value.trim().toLowerCase();
  const g = document.getElementById('grp').value;
  const tb = document.getElementById('tb'); tb.innerHTML = '';
  let nCh = 0, nLine = 0;
  for(const ch of CH){
    if(g && ch.group !== g) continue;
    if(q && !(ch.name.toLowerCase().includes(q))) continue;
    let lines = ch.lines.map(l => Object.assign({}, l, {live: measured[l.url]}));
    if(onlyLocal) lines = lines.filter(l => l.kind === '省专网');
    if(!lines.length) continue;
    if(onlyFast){
      const scored = lines.filter(l => typeof l.live === 'number').sort((a,b)=>a.live-b.live);
      lines = scored.length ? [scored[0]] : [lines[0]];
    }
    nCh++; nLine += lines.length;
    const head = document.createElement('tr');
    head.className = 'ch';
    head.innerHTML = '<td colspan="8">'+ch.name+' <span style="color:#8b93a3;font-weight:400">· '+ch.group+' · '+lines.length+' 条线路</span></td>';
    tb.appendChild(head);
    for(const l of lines){
      const tr = document.createElement('tr');
      const live = typeof l.live === 'number'
        ? '<span style="color:'+(l.live<200?'#3ddc97':(l.live<600?'#ffb84d':'#ff6b6b'))+'">'+Math.round(l.live)+' ms</span>'
        : '<span style="color:#8b93a3">未测</span>';
      tr.innerHTML =
        '<td>'+l.n+'</td>'+
        '<td><span class="tag '+(KINDCLS[l.kind]||'t-public')+'">'+l.kind+'</span></td>'+
        '<td>'+fmtRes(l)+'</td>'+
        '<td>'+l.bps_text+(l.tier && l.tier !== '未知' ? ' <span style="font-size:11px;color:#8b93a3">'+l.tier+'</span>' : '')+'</td>'+
        '<td class="ms">'+(l.unprobed?'本网专用':l.ms+' ms')+(l.verified?'':'<br><span style="color:#ff6b6b;font-size:11px">分片未验证</span>')+'</td>'+
        '<td class="ms">'+live+'</td>'+
        '<td class="url">'+l.url+'</td>'+
        '<td><button class="copy" data-u="'+encodeURIComponent(l.url)+'">复制</button></td>';
      tb.appendChild(tr);
    }
  }
  document.getElementById('stats').textContent = nCh + ' 个频道 / ' + nLine + ' 条线路';
}
async function measure(url){
  const t0 = performance.now();
  try{
    await fetch(url + (url.includes('?')?'&':'?') + '_ts=' + Date.now(),
      {mode:'no-cors', cache:'no-store'});
  }catch(e){ return null; }
  return performance.now() - t0;
}
async function testAll(){
  const btn = document.getElementById('btn-all'); btn.disabled = true;
  const urls = []; for(const ch of CH) for(const l of ch.lines) urls.push(l.url);
  let done = 0;
  btn.textContent = '实测中 0/' + urls.length;
  const pool = 6; let i = 0;
  async function worker(){
    while(i < urls.length){
      const u = urls[i++];
      const r = await measure(u);
      if(r !== null) measured[u] = r;
      done++;
      if(done % 10 === 0) btn.textContent = '实测中 ' + done + '/' + urls.length;
      rows();
    }
  }
  await Promise.all(Array.from({length: pool}, worker));
  btn.disabled = false; btn.textContent = '重新实测全部线路';
  rows();
}
document.getElementById('btn-all').onclick = testAll;
document.getElementById('btn-fast').onclick = e => { onlyFast = !onlyFast; e.target.style.borderColor = onlyFast ? '#3ddc97' : ''; rows(); };
document.getElementById('btn-local').onclick = e => { onlyLocal = !onlyLocal; e.target.style.borderColor = onlyLocal ? '#3ddc97' : ''; rows(); };
document.getElementById('q').oninput = rows;
document.getElementById('grp').onchange = rows;
document.body.addEventListener('click', e => {
  const b = e.target.closest('.copy'); if(!b) return;
  const u = decodeURIComponent(b.dataset.u);
  navigator.clipboard.writeText(u).then(()=>{ b.textContent='已复制'; setTimeout(()=>b.textContent='复制',1200); });
});
document.getElementById('built').textContent = '构建时间 ' + (DATA.built_at || '-') + ' · 探测机器 ' + (DATA.probe_host || '-');
rows();
</script>
</body>
</html>
"""


def render_html(data: dict, meta: dict) -> str:
    payload = {"built_at": meta.get("built_at"), "probe_host": meta.get("probe_host"),
               **data}
    payload.setdefault("channels", [])
    text = json.dumps(payload, ensure_ascii=False).replace("</", "<\\/")
    return HTML.replace("__DATA__", text)
