# Hiporn — crawler.v3

面向 <https://hiporn.net/tag/%E5%AF%B9%E7%99%BD>（嗨碰视频标签页）的独立单文件 `crawler.v3` 爬虫。默认抓取 `对白` 标签，支持通过 `job.config.tag` 自定义任意标签。

依赖 Python 3、`requests` 和 `beautifulsoup4`（使用标准库 `html.parser`）：

```bash
python3 -m pip install requests beautifulsoup4
python3 /absolute/path/Hiporn.py --job /absolute/path/job.json
```

## 任务配置

```json
{
  "protocol": "crawler.v3",
  "task_id": "task-001",
  "crawler_id": "hiporn",
  "feed_id": "tag",
  "work_dir": "/absolute/task/work",
  "config": {
    "tag": "对白"
  },
  "network": {}
}
```

- `feed_id`：固定为 `"tag"`（默认栏目）。
- `config.tag`：可选，默认 `"对白"`。支持自定义任意非空标签字符串（自动进行 URL 路径编码，第 1 页请求 `/tag/{tag}/`，后续页请求 `/tag/{tag}/page/{N}/`）。
- `config.base_url`：可选，默认 `https://hiporn.net`，仅允许无凭据的 HTTP(S) origin。
- `config.media_headers` / `config.thumbnail_headers`：可选，覆盖返回给后端的媒体/封面下载头（不允许包含 Cookie/Authorization 等敏感头）。
- `network.proxy_url`：可选 HTTP(S)/SOCKS 代理。

## 站点结构与解析说明

1. **列表页（`discover → page`）**
   - 卡片选择器：`article.hiporn-list-card`
   - 详情链接：`a.hiporn-video-card[href]`，形如 `/video/673024-liang-jia-ren-qi-...`，提取前段数字 `673024` 作为稳定 `source_id`，`discovery_key` 为 `video:673024`。
   - 标题：`h3.hiporn-video-card-title`
   - 封面：`img.hiporn-video-card-img` 的 `data-original`（优先于懒加载占位 `src="/dist/notfound.jpg"`），例如 `https://tmb.bdstatics.com/media/img/673024/1.jpg`
   - 时长：`span.hiporn-video-card-duration`（如 `17:14`）
   - 作者：`a.hiporn-list-card-author`
   - 分页：优先解析 `a[rel~='next']`（`»` / `下一页`），兼容数字分页并支持页内 `page:N:offset` 游标与跨页去重；当标签无结果（`.hiporn-empty`）时返回空列表与 `next_cursor: null`。

2. **详情页（`resolve → item`）**
   - 嗨碰详情页使用 DPlayer 动态挂载 `<video>`，服务端原始 HTML（SSR）中不包含 `<video>` 标签，而是通过 `<script type="application/ld+json">`（`VideoObject`）与内联 `window.HIPORN_WATCH` 提供播放配置。
   - 脚本同时支持从 SSR 的 `VideoObject.contentUrl`、`window.HIPORN_WATCH.player.url` 以及渲染后 DOM 的 `video[src]` 提取带签名的 HLS 直链（如 `https://customer-hpnet.hlsdelivery.net/hls/mp4/.../index.m3u8?sign=...&t=...`）。
   - 封面优先取 `video[poster]`、`VideoObject.thumbnailUrl`、`HIPORN_WATCH.player.pic`（如 `https://tmb.bdstatics.com/media/img/673024/preview.jpg`），再回退列表缓存封面。
   - 标题取 `h1.hiporn-page-title` / `VideoObject.name`；作者取 `.hiporn-watch-author-name`；时长支持 `PT17M14S`（ISO-8601）、`durationSec` 及 `.dplayer-dtime`。
   - 支持 `/video/{id}` 到 `/video/{id}-{slug}` 的同视频 ID 301 重定向，拒绝跳转到其他视频 ID 或外站的异常重定向。

## 验证

离线单元测试：

```bash
python3 -B -m unittest tests.test_hiporn_protocol_v3 -v
```

全仓库离线回归测试：

```bash
python3 -B -m unittest discover -s tests -v
```

已验证范围：
- 通过 `sctl` 浏览器与独立单文件子进程实测在线 `https://hiporn.net/tag/%E5%AF%B9%E7%99%BD` 的 `discover → resolve → stop` 完整流程。
- 在线验证 `customer-hpnet.hlsdelivery.net` 的 HLS m3u8 清单与 `tmb.bdstatics.com` 封面均返回 HTTP 200（仅验证清单与封面连通性，未下载视频分片）。
