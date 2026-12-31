# midaug 的 MCP 工具箱

基于 [FastMCP](https://github.com/jlowin/fastmcp) 的 MCP 服务，为大模型提供联网搜索、网页正文读取、电商优惠查询和日历/农历查询能力。默认以 HTTP 方式运行，也可切换为 stdio 或 SSE。

## 提供的工具

| 工具 | 参数 | 说明 |
|------|------|------|
| `web_search` | `query` | 联网搜索，返回候选网页的标题、链接和简短摘要。只做"发现"，不抓正文 |
| `fetch_url` | `url` | 读取指定网页的正文。`web_search` 找到链接后，用它读全文再作答 |
| `smzdm_deals` | `query`、`min_price` / `max_price`、`category`（均可选，见下） | 查询什么值得买优惠：关键词搜历史好价，或按分类查热门榜单；返回标题、现价、原价、平台、发布时间、概览等 |
| `get_current_time` | 无 | 返回当前公历、农历、星期、干支生肖等完整日期信息 |

### 推荐调用工作流

`web_search` 与 `fetch_url` 是配套设计的两段式能力，目的是减少上下文消耗：

1. 用 `web_search(query)` 搜索，得到一组轻量摘要；
2. 从结果中挑出最相关的链接；
3. 用 `fetch_url(url)` 读取该网页正文；
4. 基于正文作答，而不是仅凭摘要下结论。

`web_search` 的工具描述里内置了关键词组织指南（短语优于整句、`site:` 限定来源、宽窄调整等），会随工具 schema 一起发给模型。

## 环境要求

- Python >= 3.13（本地直接运行若不装 Playwright，会自动跳过浏览器渲染兜底，不影响其他能力）
- 主搜索走内置无头浏览器（360 + 头条），可选接入 [OpenSERP](https://github.com/karust/openserp) 作为补充源（google/duckduckgo/bing/baidu 聚合）；[SearXNG](https://github.com/searxng/searxng) 仅作最终兜底（可选，需开启 JSON 输出格式）
- Docker 部署使用 glibc 版基础镜像（`3.13-bookworm`），因无头浏览器不支持 musl 环境

## 本地运行

```bash
# 安装依赖（推荐 uv）
uv sync

# 配置 SearXNG 地址（兜底）与可选 OpenSERP 补充源
export SEARXNG_HOST=http://localhost:8080
export OPENSERP_HOST=http://localhost:7000    # 不设置则关闭 OpenSERP 通道

# 启动服务（默认 http://0.0.0.0:8000/mcp）
python main.py
```

其他启动方式：

```bash
MCP_TRANSPORT=stdio python main.py   # 供 Claude Desktop 等本地客户端使用
MCP_TRANSPORT=sse python main.py     # Server-Sent Events
```

## Docker 部署

仓库提供普通版 `Dockerfile` 和多阶段构建版 `Dockerfile.optimized`，`docker-compose.yaml` 默认使用优化版：

```bash
# 按需修改 docker-compose.yaml 中的环境变量后
docker compose up -d --build
```

服务监听 `8000` 端口，MCP 端点为 `http://<host>:8000/mcp`。

## 环境变量

所有行为均通过环境变量配置，不向模型暴露额外工具参数。

| 变量 | 默认值 | 说明 |
|------|--------|------|
| `SEARXNG_HOST` | `http://localhost:8080` | SearXNG 服务地址（需支持 `?format=json`），优先级最低，仅作最终兜底 |
| `SEARXNG_SNIPPET_LEN` | `300` | 搜索摘要截断字符数，范围 50–2000；当前 compose 配为 `500` |
| `SEARXNG_ENGINES` | `bing,360search` | SearXNG 兜底时启用的引擎（逗号分隔）；留空则不限制 |
| `SEARXNG_LANGUAGE` | `zh` | 搜索语言 |
| `SEARCH_BROWSER_FALLBACK` | `1` | 浏览器搜索主通道（`1` 开 / `0` 关） |
| `SEARCH_ENGINES` | `so,toutiao` | 浏览器并行搜索引擎（逗号分隔）：`so`=360 搜索、`toutiao`=头条搜索、`bing`=兼容入口。两路同时检索后合并去重 |
| `OPENSERP_HOST` | 空 | OpenSERP 补充搜索源地址（如 `http://10.0.0.108:7000`），置空则关闭该通道 |
| `OPENSERP_ENGINES` | `google,duckduckgo,bing,baidu` | OpenSERP 中参与合并的引擎（逗号分隔） |
| `OPENSERP_TIMEOUT` | `15` | 等待 OpenSERP 的最长秒数（其 google 引擎约 8s，并发下约 14s） |
| `OPENSERP_PER_ENGINE` | `10` | 每个 OpenSERP 引擎取回的候选条数（>10 会触发翻页，明显变慢） |
| `SOURCE_QUALITY_WEIGHT` | `0.6` | 来源质量加权系数。综合分 = 相关性分 + 来源质量分 × 系数；质量顺序：google > 头条 > 360 > duckduckgo > bing > baidu > searxng |
| `SEARCH_FALLBACK_MIN` | `3` | 兜底阈值：主通道（浏览器 + OpenSERP）合并结果少于该条数时才调用 SearXNG 补位 |
| `SEARCH_RESULT_COUNT` | `16` | 合并去重后返回的结果条数上限，范围 1–40 |
| `SEARCH_SX_TIMEOUT` | `3` | SearXNG 兜底请求的最长等待秒数 |
| `SEARCH_FALLBACK_URL` | `https://www.so.com/s?q={query}` | 360 搜索的兜底链接模板（交互失败时直拼访问）；需指向公网可访问地址 |
| `FETCH_MAX_LENGTH` | `4000` | `fetch_url` 正文截断字符数，范围 500–50000；当前 compose 配为 `6000` |
| `FETCH_TIMEOUT` | `8` | `fetch_url` 单次请求超时秒数，慢站点可调大 |
| `FETCH_ALLOW_INSECURE_SSL` | `1` | SSL 证书校验失败时是否降级为不校验证书重试（`1` 开 / `0` 关）；不少站点证书链不全，开启可正常抓取 |
| `FETCH_SMART_EXTRACT` | `1` | 是否启用 trafilatura 智能正文提取（`1` 开 / `0` 关）；关闭则统一用朴素算法 |
| `FETCH_BROWSER_FALLBACK` | `1` | 静态正文过短时是否用无头浏览器渲染兜底（`1` 开 / `0` 关）；会显著增加镜像体积 |
| `FETCH_BROWSER_MIN_TEXT` | `200` | 静态正文少于该字符数才触发浏览器渲染，避免正常页面走慢路径 |
| `FETCH_BROWSER_TIMEOUT` | `20` | 浏览器渲染超时秒数 |
| `SMZDM_SEARCH_URL` | `https://search.smzdm.com/?s={query}&channel_id=haojia&v=b&mx_v=b` | `smzdm_deals` 的搜索页 URL 模板，`{query}` 替换为搜索词 |
| `SMZDM_COOKIE` | （内置默认值） | 请求身份 Cookie。失效时从浏览器开发者工具复制最新 Cookie，用本变量覆盖 |
| `SMZDM_UA` | （内置默认值） | 与 Cookie 匹配的 User-Agent |
| `SMZDM_TIMEOUT` | `20` | 搜索请求超时秒数 |
| `SMZDM_RESULT_COUNT` | `12` | `smzdm_deals` 返回条数上限，范围 1–30 |
| `SMZDM_SUMMARY_LEN` | `160` | `smzdm_deals` 概览截断字符数，范围 40–1000 |
| `MCP_HOST` | `0.0.0.0` | 监听地址 |
| `MCP_PORT` | `8000` | 监听端口 |
| `MCP_TRANSPORT` | `http` | 传输方式：`http` / `stdio` / `sse` |
| `MCP_AUTH_TOKEN` | 空 | 设置后启用 Bearer Token 鉴权，客户端需带 `Authorization: Bearer <token>`；不设置则不鉴权 |

### 搜索策略

`web_search` 以**内置浏览器 + OpenSERP 为并行主通道**：浏览器按 `SEARCH_ENGINES`（默认 `so,toutiao`）检索 360 搜索与头条搜索，同时调用 OpenSERP 的 `/mega/search` 聚合 google、duckduckgo、bing、baidu，各路互不阻塞；结果按链接去重（同一 URL 保留来源质量更高的一条，文章页忽略跟踪参数），再按「相关性分 + 来源质量加权」排序（`SOURCE_QUALITY_WEIGHT`，默认 0.6；质量顺序 google > 头条 > 360 > duckduckgo > bing > baidu > searxng），上限由 `SEARCH_RESULT_COUNT` 控制（默认 16）。浏览器像真实用户一样打开搜索页、在输入框填入关键词并提交搜索，以获得更准确的中文长尾结果；仅当交互方式取不到结果时才退回直接访问搜索链接。SearXNG 优先级最低，仅当主通道合并结果少于 `SEARCH_FALLBACK_MIN`（默认 3）条时才调用，避免其低质结果污染主线。每条结果的 `source` 字段标明采用来源（如 `browser:www.so.com`、`browser:so.toutiao.com`、`openserp:google`、`openserp:duckduckgo`、`searxng:bing`），响应中的 `sources` 字段列出启用的引擎、各路候选数、质量顺序、是否用了兜底及各自被采用的条数。OpenSERP 的 google 结果中部分为加密跳转链接（`google.com/goto`），无法还原真实地址，解析时会被跳过。返回的仅是标题、链接和简短摘要，需要正文时请调用 `fetch_url`。

`smzdm_deals` 携带浏览器请求身份访问好价站点，解析结果卡片返回标题、链接、现价、原价、平台、发布时间、概览等字段。支持两种模式：

- **搜索模式**：传 `query` 按关键词查历史优惠，可用 `min_price` / `max_price` 按价格区间过滤。
- **榜单模式**：传 `category` 返回对应热门榜单（无需 `query`）。可选分类：`好价首页`、`24小时最热`、`12小时最热`、`绝对值`、`历史低价`、`热评好价`。

当请求身份过期时，工具会返回明确提示，按环境变量 `SMZDM_COOKIE` 更新后即可恢复。

## 安全说明

`fetch_url` 内置 SSRF 防护：仅允许公网 `http/https`，会拒绝私网/回环/链路本地/云元数据地址及带凭据的 URL，并对重定向逐跳校验。若服务部署在公网，建议设置 `MCP_AUTH_TOKEN`，或在网络层限制出站流量。SSL 证书校验失败时会自动降级重试一次（可用 `FETCH_ALLOW_INSECURE_SSL=0` 关闭），该降级发生在 SSRF 校验之后，不会放宽地址限制。

### fetch_url 抓取失败的常见原因

工具会返回具体的失败原因，常见几类及应对：

- **安全拦截**：网址解析到内网/本机地址（如域名失效指向 `127.0.0.1`）。这是出于安全的正确拦截，无法也不应绕过，请更换网址。
- **SSL 证书错误**：目标站证书无效，工具已自动跳过校验重试；仍失败说明站点不可达。
- **连接超时**：站点响应慢，可调大 `FETCH_TIMEOUT`。
- **访问受限**：目标站点要求额外验证或限制了自动访问，无法读取正文。此时建议改用 `web_search` 返回的摘要作答。
- **无有效正文**：页面内容无法提取或需登录，同样建议用 `web_search` 摘要。

### 正文提取策略

`fetch_url` 采用**双提取器智能取舍**，兼顾"纯净正文"与"结构化数据"：

- **trafilatura**（正文提取领域的 SOTA，学术论文 F1≈0.94、支持 45+ 语言）：负责剥离导航、页脚、广告等噪声，对**文章类页面**（新闻、博客、文档）效果显著优于朴素算法。
- **朴素算法**（BeautifulSoup + 空白规整 + 中英文断句）：保留表格、列表等结构化数据，作为**数据型页面**的兜底。

策略：两者都跑，若 trafilatura 结果不足朴素算法的 50%（典型于天气、行情等数据页被误删表格），自动改用朴素算法，避免关键信息丢失。可用 `FETCH_SMART_EXTRACT=0` 统一回退到朴素算法。

**动态页面兜底**：当静态提取的正文过短（通常为动态加载的页面）时，会用内置的无头浏览器重新渲染后再提取，取更完整的结果。该能力默认开启，仅在必要时触发，正常页面仍走静态快路径。可通过 `FETCH_BROWSER_FALLBACK=0` 关闭，或用 `FETCH_BROWSER_MIN_TEXT`、`FETCH_BROWSER_TIMEOUT` 调整触发阈值与超时。

**能力边界**：对需登录的页面，建议用 `web_search` 摘要。浏览器组件使镜像体积增大（约 2.4GB），若不需要动态页面能力，可关闭兜底并改用 alpine 版基础镜像。

## 项目结构

```
main.py                       # MCP 服务入口与工具注册
mcp_tools/
  ├── time_tools.py           # 日历/农历/日期计算
  └── web_search_tools.py     # 并行搜索（360 + 头条浏览器 + OpenSERP 补充，SearXNG 兜底）与网页正文抓取
requirements.txt              # 运行依赖
pyproject.toml / uv.lock      # 项目元数据与锁定依赖
Dockerfile / Dockerfile.optimized
docker-compose.yaml
```
