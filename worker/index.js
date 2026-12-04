/**
 * Cloudflare Worker —— 一个固定地址，按来访网络自动给对的那份列表。
 *
 * 用法：播放器里填
 *   https://<你的worker域名>/cctv.m3u
 *
 * 分流规则就两条轨道：
 *   电信 → playlist-local.m3u   （含河南电信专网地址，切台快、真 4K）
 *   其它 → playlist-public.m3u  （纯官方 CDN + 公网，任何人都能播）
 *
 * 为什么走 GitHub API 而不是 raw 链接：
 *   仓库设成私有后，raw.githubusercontent.com 对匿名访问一律 404。
 *   这里用只读 PAT 走 Contents API 取文件，token 只存在 Worker 的 secret 里，
 *   不会出现在任何播放器地址中；边缘缓存 5 分钟，一天几十次调用，远低于配额。
 *
 * 部署：
 *   wrangler secret put GH_TOKEN     # 粘贴只读 PAT（fine-grained，仅本仓库 Contents: Read）
 *   wrangler deploy
 */

const REPO = "773608860/cctv-live-pro";
const BRANCH = "main";

function isTelecom(request) {
  const cf = request.cf || {};
  // 4134 / 4809 / 23764 是中国电信主干 ASN；asn 拿不到时退回看组织名
  if ([4134, 4809, 23764].includes(cf.asn)) return true;
  const org = String(cf.asOrganization || "").toLowerCase();
  return /telecom|电信|chinanet/.test(org);
}

async function fetchFile(env, name) {
  const headers = {
    "Accept": "application/vnd.github.raw",
    "User-Agent": "cctv-live-worker",
  };
  if (env && env.GH_TOKEN) {
    headers["Authorization"] = `Bearer ${env.GH_TOKEN}`;
    return fetch(`https://api.github.com/repos/${REPO}/contents/output/${name}?ref=${BRANCH}`, {
      headers,
      cf: { cacheTtl: 300, cacheEverything: true },
    });
  }
  // 没有 token 时退回 raw 通道：只有公开仓库能用
  return fetch(`https://raw.githubusercontent.com/${REPO}/${BRANCH}/output/${name}`, {
    cf: { cacheTtl: 300, cacheEverything: true },
  });
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    const telecom = isTelecom(request);

    if (url.pathname === "/" || url.pathname === "") {
      return new Response(
        [
          "cctv-live 入口",
          "",
          `你的网络被判定为：${telecom ? "电信（给专网轨）" : "非电信（给公网轨）"}`,
          "",
          "播放器订阅地址：",
          `  ${url.origin}/cctv.m3u      ← 自动选择（推荐）`,
          `  ${url.origin}/local.m3u     ← 强制专网轨（只在河南电信网里能全播）`,
          `  ${url.origin}/public.m3u    ← 强制公网轨（换机器/换网络都能播）`,
          `  ${url.origin}/l2.m3u        ← 第 2 条线路（多源订阅用）`,
          `  ${url.origin}/l3.m3u        ← 第 3 条线路`,
          `  ${url.origin}/tv.txt        ← TXT 格式`,
          `  ${url.origin}/speedtest.html ← 选源台：实测每条线路延迟与码率`,
        ].join("\n"),
        { headers: { "content-type": "text/plain; charset=utf-8" } }
      );
    }

    let name;
    let ctype = "audio/x-mpegurl; charset=utf-8";
    if (url.pathname === "/cctv.m3u" || url.pathname === "/auto.m3u") {
      name = telecom ? "playlist-local.m3u" : "playlist-public.m3u";
    } else if (url.pathname === "/local.m3u") {
      name = "playlist-local.m3u";
    } else if (url.pathname === "/public.m3u") {
      name = "playlist-public.m3u";
    } else if (url.pathname === "/l2.m3u") {
      name = "playlist-local-l2.m3u";
    } else if (url.pathname === "/l3.m3u") {
      name = "playlist-local-l3.m3u";
    } else if (url.pathname === "/tv.txt") {
      name = "tv.txt";
      ctype = "text/plain; charset=utf-8";
    } else if (url.pathname === "/speedtest.html") {
      name = "speedtest.html";
      ctype = "text/html; charset=utf-8";
    } else if (url.pathname === "/lines.json") {
      name = "lines.json";
      ctype = "application/json; charset=utf-8";
    } else if (url.pathname === "/manifest.json") {
      name = "manifest.json";
      ctype = "application/json; charset=utf-8";
    } else {
      return new Response("404：可用 /cctv.m3u /local.m3u /public.m3u /l2.m3u /l3.m3u /tv.txt /speedtest.html", { status: 404 });
    }

    const upstream = await fetchFile(env, name);
    if (!upstream.ok) {
      return new Response(`上游文件暂不可用（HTTP ${upstream.status}）：${name}`, { status: 502 });
    }

    return new Response(upstream.body, {
      headers: {
        "content-type": ctype,
        "cache-control": "public, max-age=120",
        "access-control-allow-origin": "*",
        "x-track": telecom ? "local" : "public",
      },
    });
  },
};
