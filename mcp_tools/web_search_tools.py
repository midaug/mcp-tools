import ipaddress
import json
import re
import logging
import os
import socket
import threading
import queue
from collections import namedtuple
from urllib.parse import urlparse, quote, unquote

import requests
import urllib3
from bs4 import BeautifulSoup

# trafilatura 是学术界公认的正文提取 SOTA（F1≈0.94，45+ 语言），对文章类页面
# 去噪远优于朴素 BeautifulSoup；但它偏向"文章"，会丢弃数据型页面的表格。
# 因此采用双提取器：trafilatura 提纯正文 + 朴素算法兜底补表格，智能取舍。
try:
    import trafilatura
    HAS_TRAFILATURA = True
except ImportError:
    trafilatura = None
    HAS_TRAFILATURA = False

# Playwright 无头浏览器兜底：仅当静态提取正文过短（多为动态渲染页面）时启用。
# 作为可选增强，未安装或渲染失败时自动回退到静态结果，不影响核心能力。
try:
    from playwright.sync_api import sync_playwright
    HAS_PLAYWRIGHT = True
except ImportError:
    sync_playwright = None
    HAS_PLAYWRIGHT = False

logger = logging.getLogger(__name__)

# 是否启用 trafilatura 智能正文提取（默认开，可用环境变量关闭）
FETCH_SMART_EXTRACT = os.getenv("FETCH_SMART_EXTRACT", "1").lower() not in ("0", "false", "no")
# 是否启用浏览器渲染兜底（默认开，可用环境变量关闭）
FETCH_BROWSER_FALLBACK = os.getenv("FETCH_BROWSER_FALLBACK", "1").lower() not in ("0", "false", "no")
# 是否启用浏览器搜索通道：并行模式下作为主力搜索源之一与 SearXNG 同时检索（默认开）
# 设为 0 则退回仅使用 SearXNG 单路。
SEARCH_BROWSER_FALLBACK = os.getenv("SEARCH_BROWSER_FALLBACK", "1").lower() not in ("0", "false", "no")
# 浏览器搜索使用的搜索引擎入口（默认 360 搜索 www.so.com）。
# bing 对中文强实体词（如"龙湖"/"存储芯片"）会稳定锁定百科/官网实体、忽略长尾
# 意图，实测无法可靠绕开；360 对中文长尾召回明显更好，故浏览器主通道改用 360。
# 交互路径为：打开首页 -> textarea#search-ai-textarea 填词 -> 点 .search-ai__submit。
# 需要切回 bing 时可覆盖此变量为 https://cn.bing.com/search?q={query}（worker 会自动
# 识别 bing 首页结构并适配）。
SEARCH_FALLBACK_URL = os.getenv("SEARCH_FALLBACK_URL", "https://www.so.com/s?q={query}")
# 浏览器通道启用的搜索引擎（逗号分隔，默认 so + toutiao 两路并行）。
# 每个引擎有独立的交互入口与解析器，两路同时检索、合并去重。
# 可选值：so（360 搜索）、toutiao（头条搜索）、bing（兼容旧入口）。
# 例：SEARCH_ENGINES=so 则只用 360；SEARCH_ENGINES=toutiao,so 调整合并顺序。
SEARCH_ENGINES = [e.strip().lower() for e in
                  os.getenv("SEARCH_ENGINES", "so,toutiao").split(",") if e.strip()]
if not SEARCH_ENGINES:
    SEARCH_ENGINES = ["so", "toutiao"]
# 兜底阈值：主通道（浏览器 + OpenSERP）合并去重后结果少于该条数时，才调用
# SearXNG 补位。默认 3——主通道正常时（每路 6-10 条）不会触发，SearXNG 仅在
# 主通道被拦截/无结果时才启用，避免其低质结果污染主线。
SEARCH_FALLBACK_MIN = int(os.getenv("SEARCH_FALLBACK_MIN", "3") or 3)
# OpenSERP 补充搜索源地址（如 http://10.0.0.108:7000）；置空则关闭该通道。
# OpenSERP 提供 google/duckduckgo/bing/baidu 等引擎的浏览器检索，作为 360/头条
# 之外的补充源与浏览器通道并行合并。
OPENSERP_HOST = os.getenv("OPENSERP_HOST", "").strip().rstrip("/")
# OpenSERP 中参与合并的引擎（逗号分隔）。默认 google,duckduckgo,bing,baidu
OPENSERP_ENGINES = [e.strip().lower() for e in
                    os.getenv("OPENSERP_ENGINES", "google,duckduckgo,bing,baidu").split(",")
                    if e.strip()]
if not OPENSERP_ENGINES:
    OPENSERP_ENGINES = ["google", "duckduckgo", "bing", "baidu"]
# 等待 OpenSERP 的最长秒数：其 google 引擎浏览器渲染约 8s，并发下约 14s，默认 15s
try:
    OPENSERP_TIMEOUT = float(os.getenv("OPENSERP_TIMEOUT", "15") or 15)
except ValueError:
    OPENSERP_TIMEOUT = 15.0
# 每个 OpenSERP 引擎取回的结果条数（>10 会触发翻页，明显变慢，默认 10）
try:
    OPENSERP_PER_ENGINE = int(os.getenv("OPENSERP_PER_ENGINE", "10") or 10)
except ValueError:
    OPENSERP_PER_ENGINE = 10
OPENSERP_PER_ENGINE = max(1, min(OPENSERP_PER_ENGINE, 20))
# 来源质量排序与加权（数字越大质量越高/越靠前）：
#   google > 头条(toutiao) > 360(so) > duckduckgo > bing > baidu > searxng(兜底)
# 排序综合分 = 相关性分 + 来源质量 * SOURCE_QUALITY_WEIGHT，相关性主导、质量同档优先
SOURCE_QUALITY_ORDER = ["google", "toutiao", "so", "duckduckgo", "bing", "baidu", "searxng"]
_SOURCE_QUALITY = {"google": 6, "toutiao": 5, "so": 4, "duckduckgo": 3,
                   "bing": 2, "baidu": 1, "searxng": 0}
try:
    SOURCE_QUALITY_WEIGHT = float(os.getenv("SOURCE_QUALITY_WEIGHT", "0.6") or 0.6)
except ValueError:
    SOURCE_QUALITY_WEIGHT = 0.6
SOURCE_QUALITY_WEIGHT = max(0.0, min(SOURCE_QUALITY_WEIGHT, 5.0))
# SearXNG 启用的引擎（逗号分隔）。默认 bing + 360search 双源互补：
# bing 对强实体词（如"龙湖"/"存储芯片"）会锁定百科/官网实体、忽略长尾意图，
# 360 搜索对这类中文长尾召回更好，两路互补再由相关性排序把命中意图的结果顶前。
# 实测双引擎汇总仅约 0.2 秒，不会像开启十几个引擎那样被封/超时的源拖垮。
# 需要调整时按需覆盖，例如 SEARXNG_ENGINES=bing；留空则不限制。
SEARXNG_ENGINES = os.getenv("SEARXNG_ENGINES", "bing,360search").strip()
# 并行搜索最终返回的结果条数（两路合并去重后截取，默认 16）
try:
    SEARCH_RESULT_COUNT = int(os.getenv("SEARCH_RESULT_COUNT", "16") or 16)
except ValueError:
    SEARCH_RESULT_COUNT = 16
SEARCH_RESULT_COUNT = max(1, min(SEARCH_RESULT_COUNT, 40))
# 并行搜索时等待 SearXNG 路的最长时间（秒）；超时则放弃该路，只用浏览器路结果
try:
    SEARCH_SX_TIMEOUT = float(os.getenv("SEARCH_SX_TIMEOUT", "3") or 3)
except ValueError:
    SEARCH_SX_TIMEOUT = 3.0
# 静态提取正文少于该字符数时，才尝试浏览器渲染（避免正常页面都走慢路径）
try:
    BROWSER_MIN_TEXT = int(os.getenv("FETCH_BROWSER_MIN_TEXT", "200") or 200)
except ValueError:
    BROWSER_MIN_TEXT = 200
# 浏览器渲染超时（秒）
try:
    BROWSER_TIMEOUT = int(os.getenv("FETCH_BROWSER_TIMEOUT", "20") or 20)
except ValueError:
    BROWSER_TIMEOUT = 20
# 浏览器 worker 池大小：Playwright Sync API 非线程安全，每个 worker 线程持有独立
# 的 Playwright/browser 实例；N 个 worker 共享一个请求队列，并发处理渲染任务，
# 避免模型并发调用 web_search 时全部排在单 worker 后面超时被客户端取消。
# 默认 2：实测 2 核 CPU 上 2 个 worker 最优（1 个排队久、3~4 个互相争抢 CPU 反而更慢），
# 同时更省内存（每个无头 chromium 约 150MB）。
try:
    BROWSER_POOL_SIZE = int(os.getenv("BROWSER_POOL_SIZE", "2") or 2)
except ValueError:
    BROWSER_POOL_SIZE = 2
BROWSER_POOL_SIZE = max(1, min(BROWSER_POOL_SIZE, 8))

# 抓取正文的超时（秒），可通过环境变量覆盖
try:
    FETCH_TIMEOUT = int(os.getenv("FETCH_TIMEOUT", "8") or 8)
except ValueError:
    FETCH_TIMEOUT = 8
# SSL 证书校验失败时是否降级为不校验证书重试（很多国内站点证书链不完整）
FETCH_ALLOW_INSECURE_SSL = os.getenv("FETCH_ALLOW_INSECURE_SSL", "1").lower() not in ("0", "false", "no")
# 降级重试时抑制 urllib3 的 InsecureRequestWarning 噪声
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

# 抓取结果：text 为正文（成功），error 为失败原因码（失败时 text 为空）
FetchResult = namedtuple("FetchResult", ["text", "error"])
ERR_UNSAFE = "unsafe"        # 域名解析到内网/回环，SSRF 拦截
ERR_SSL = "ssl"              # SSL 证书错误且降级仍失败
ERR_TIMEOUT = "timeout"      # 连接/读取超时
ERR_CAPTCHA = "captcha"      # 目标站要求人机验证/反爬
ERR_HTTP = "http"            # 目标站返回 4xx/5xx
ERR_EMPTY = "empty"          # 页面无有效正文（多为 JS 渲染/需登录）
ERR_NETWORK = "network"      # 其他网络错误

# 人机验证 / 反爬特征：重定向 URL 含这些词，或极短正文含强验证词
_CAPTCHA_URL_MARKERS = ("humanchallenge", "humancertification", "humancheck",
                        "humancaptcha", "humanmachineverification", "machineverification",
                        "verifycode", "captcha", "security-check", "/verify")
_CAPTCHA_TEXT_MARKERS = ("人机验证", "请输入验证码", "访问验证", "安全验证", "滑动验证")


def describe_fetch_error(error):
    """把失败原因码转成对模型/用户有指导意义的中文提示。"""
    detail = ""
    code = error
    if error.startswith(ERR_HTTP + "|"):
        detail = error.split("|", 1)[1]
        code = ERR_HTTP
    messages = {
        ERR_UNSAFE: "安全拦截：该网址指向内网或本机地址（如 127.0.0.1、169.254.x.x），"
                    "可能是域名失效、DNS 被劫持或本就是内网地址。出于 SSRF 防护无法访问，请更换公网网址。",
        ERR_SSL: "SSL 证书错误：目标网站证书无效，跳过校验重试后仍无法连接。",
        ERR_TIMEOUT: "连接超时：目标网站响应过慢或不可达，可稍后重试。",
        ERR_CAPTCHA: "目标网站要求人机验证/反爬，无法自动抓取正文。"
                     "建议改用 web_search 的摘要，或直接访问该网址。",
        ERR_HTTP: "目标网站返回错误状态码" + (f" {detail}" if detail else "") + "。",
        ERR_EMPTY: "页面无有效正文（可能是 JS 动态渲染或需要登录），建议改用 web_search 摘要。",
        ERR_NETWORK: "网络错误：无法连接目标网站。",
    }
    return messages.get(code, "抓取失败。")


def _looks_like_captcha(url, text):
    """判断是否命中人机验证/反爬页。"""
    u = (url or "").lower()
    if any(marker in u for marker in _CAPTCHA_URL_MARKERS):
        return True
    # 正文很短且含强验证关键词时才判定，避免误伤讨论"验证码"的正常文章
    if len(text) < 500 and any(marker in text for marker in _CAPTCHA_TEXT_MARKERS):
        return True
    return False
# 单次搜索返回的结果上限
MAX_RESULTS = 20
DEFAULT_COUNT = 8

# 搜索摘要长度：默认 300，可经工具参数或 SEARXNG_SNIPPET_LEN 覆盖
DEFAULT_SNIPPET_LEN = 300
MIN_SNIPPET_LEN = 50
MAX_SNIPPET_LEN = 2000
# 正文抓取长度：默认 4000，可经工具参数或 FETCH_MAX_LENGTH 覆盖
DEFAULT_FETCH_LENGTH = 4000
MIN_FETCH_LENGTH = 500
MAX_FETCH_LENGTH = 50000


def _env_limit(env_name, default, minimum, maximum):
    """从环境变量读取长度限制，未配置或非法时用默认值，并夹到 [minimum, maximum]。"""
    try:
        n = int(os.getenv(env_name, "") or 0)
    except ValueError:
        n = 0
    if n <= 0:
        n = default
    return max(minimum, min(n, maximum))


def _is_safe_url(url):
    """校验 URL 是否指向公网，防止 SSRF 访问内网/回环/元数据服务。

    仅允许 http/https，禁止 URL 中携带凭据，并且域名解析出的所有 IP
    都不能是私网、回环、链路本地、保留或组播地址。
    """
    try:
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https"):
            return False
        if not parsed.hostname or parsed.username or parsed.password:
            return False
        try:
            addrinfos = socket.getaddrinfo(parsed.hostname, None)
        except (socket.gaierror, UnicodeError):
            return False
        if not addrinfos:
            return False
        for info in addrinfos:
            ip = ipaddress.ip_address(info[4][0])
            if (ip.is_private or ip.is_loopback or ip.is_link_local
                    or ip.is_reserved or ip.is_multicast or ip.is_unspecified):
                return False
        return True
    except Exception:
        return False


def _plain_extract(html):
    """朴素的 BeautifulSoup 正文提取：保留全部可见文本（含表格数据）。"""
    soup = BeautifulSoup(html, 'html.parser')
    for tag in soup(["script", "style", "noscript", "iframe",
                     "svg", "nav", "footer", "header", "aside", "form"]):
        tag.decompose()

    text = soup.get_text()
    lines = (line.strip() for line in text.splitlines())
    chunks = (phrase.strip() for line in lines for phrase in line.split("  "))
    text = ' '.join(chunk for chunk in chunks if chunk)

    # 在句末标点处断行，让正文有段落结构，便于模型阅读。
    # 中文：。！？ 直接断行（"9~13℃" 内部无句末标点，不会被拆散）。
    # 英文：仅当句号后接空格+大写字母才断，避免拆开 3.14 / example.com /
    #       v2.13.1 / U.S.A. 这类小数、域名、版本号和缩写。
    text = re.sub(r"([。！？])", r"\1\n", text)
    text = re.sub(r"(?<![A-Z])\.(?=\s+[A-Z])", ".\n", text)
    return '\n'.join(part.strip() for part in text.splitlines() if part.strip())


def _smart_extract(html, url=""):
    """双提取器智能合并正文。

    trafilatura 提纯文章正文（去导航/页脚/广告），朴素算法保留表格等结构化数据。
    策略：
      - trafilatura 不可用/未启用 -> 直接用朴素算法
      - trafilatura 结果为空 -> 用朴素算法
      - trafilatura 结果相对朴素算法过短（<50%，常见于数据型页面被误删）
        -> 用朴素算法（避免丢失表格等关键数据）
      - 否则用 trafilatura 的干净结果
    """
    plain = _plain_extract(html)

    if not (HAS_TRAFILATURA and FETCH_SMART_EXTRACT):
        return plain

    try:
        # 先剥离明显的噪声标签，再交给 trafilatura，避免简单页面中 nav 文本混入
        soup = BeautifulSoup(html, 'html.parser')
        for tag in soup(["script", "style", "noscript", "iframe",
                         "svg", "nav", "footer", "header", "aside", "form"]):
            tag.decompose()
        cleaned_html = str(soup)
        refined = trafilatura.extract(cleaned_html, include_tables=True, favor_recall=True) or ""
    except Exception as e:
        logger.warning("trafilatura 提取失败，回退朴素算法: %s", e)
        return plain

    if not refined:
        return plain

    refined = '\n'.join(part.strip() for part in refined.splitlines() if part.strip())
    if not plain:
        return refined

    ratio = len(refined) / len(plain)
    # trafilatura 明显更短：多半是数据型页面（表格/列表）被它当噪声删了，
    # 此时朴素算法的信息更完整，用它兜底。
    if ratio < 0.5:
        logger.info("trafilatura 结果偏短(%.0f%%)，采用朴素提取保留表格数据: %s", ratio, url)
        return plain
    return refined


def _engine_start_url(engine, query):
    """返回该引擎的交互起始页 URL。

    360 打开首页再填词（避免直拼 URL 被改写）；头条直接打开搜索结果页框架
    （首页 so.toutiao.com 会跳到 www.toutiao.com 主站，其搜索框是 SPA 内部逻辑，
    回车不跳转），再在结果页输入框填词、form.submit() 触发。bing 兼容旧入口。
    """
    if engine == "toutiao":
        return "https://so.toutiao.com/search?keyword="
    if engine == "bing":
        return "https://cn.bing.com/"
    return "https://www.so.com/"


def _engine_source_label(engine):
    """来源标签，如 browser:so.com / browser:so.toutiao.com。"""
    hosts = {"so": "www.so.com", "toutiao": "so.toutiao.com", "bing": "cn.bing.com"}
    return "browser:" + hosts.get(engine, engine)


# Playwright Sync API 不能在 asyncio 事件循环所在线程使用（FastMCP 工具运行在
# asyncio 循环里），因此放到专用后台线程执行，通过队列通信。
# 采用 worker 池：进程级复用 BROWSER_POOL_SIZE 个后台线程，每个线程持有独立的
# Playwright/browser 实例（Sync API 非线程安全，实例不能跨线程共享），共享一个
# 请求队列。这样模型并发调用 web_search 时，多个浏览器任务能并行处理，而不是
# 全排在单线程后面逐个超时。
_browser_threads = []
_browser_req_queue = None
_browser_lock = threading.Lock()


def _ensure_browser_pool():
    """惰性启动浏览器 worker 池（持锁，幂等）。每个 worker 一个线程，独立实例。"""
    global _browser_req_queue, _browser_threads
    with _browser_lock:
        if _browser_threads:
            return
        _browser_req_queue = queue.Queue()
        for i in range(BROWSER_POOL_SIZE):
            t = threading.Thread(
                target=_browser_worker,
                args=(_browser_req_queue,),
                daemon=True,
                name=f"playwright-renderer-{i}",
            )
            t.start()
            _browser_threads.append(t)
        logger.info("浏览器 worker 池已启动，大小=%d", BROWSER_POOL_SIZE)


def _browser_worker(req_q):
    """后台线程：持有唯一的 Playwright 实例，循环处理渲染请求。"""
    pw = None
    browser = None
    while True:
        item = req_q.get()
        if item is None:  # 停止信号
            break
        # 兼容旧的三元组 (url, timeout, result_q)；四元组末位为 wait_fast；
        # 五元组末位为 search_query（非空表示走 bing"首页输入框交互搜索"）；
        # 六元组末位为 interact_cfg（通用交互搜索配置字典，供 smzdm 等站点复用）。
        search_query = None
        interact_cfg = None
        if len(item) == 6:
            url, timeout, result_q, wait_fast, search_query, interact_cfg = item
        elif len(item) == 5:
            url, timeout, result_q, wait_fast, search_query = item
        elif len(item) == 4:
            url, timeout, result_q, wait_fast = item
        else:
            url, timeout, result_q = item
            wait_fast = False
        html = ""
        context = None
        page = None          # 起始页，异常时也能取到其内容用于判断是否验证页
        result_page = None  # 交互搜索提交后真正承载结果的 page（可能是新标签页）
        try:
            if browser is None:
                # 重建前先停掉旧的 Playwright 实例，避免残留的 Sync API 上下文
                # 让新实例报 "Sync API inside the asyncio loop"。
                if pw is not None:
                    try:
                        pw.stop()
                    except Exception:
                        pass
                    pw = None
                pw = sync_playwright().start()
                browser = pw.chromium.launch(
                    headless=True,
                    args=["--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu"],
                )
            context = browser.new_context(
                user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                           "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
                locale="zh-CN",
            )
            # 拦截图片/字体/媒体等资源，只保留文档与脚本，加速渲染
            context.route("**/*", lambda route: (
                route.continue_() if route.request.resource_type in
                ("document", "script", "stylesheet", "xhr", "fetch")
                else route.abort()
            ))
            page = context.new_page()
            if interact_cfg:
                # 通用交互搜索：打开起始页 -> 定位输入框填入关键词 -> 按配置触发搜索。
                # interact_cfg 支持：
                #   input_selector  输入框选择器（必填）
                #   input_value     要填入的内容（默认取 search_query）
                #   submit          提交方式："enter"(默认) / "click"
                #   submit_selector 提交按钮选择器（submit="click" 时必填）
                #   new_tab        点击是否打开新标签页（默认 False），为真时从新标签页取结果
                #   wait_selector  结果页需等待出现的选择器（可选）
                #   wait_ms        提交后额外等待毫秒数（默认 1500）
                page.goto(url, timeout=timeout * 1000, wait_until="domcontentloaded")
                input_sel = interact_cfg.get("input_selector", "input")
                box = page.locator(input_sel)
                if box.count() == 0:
                    raise RuntimeError(f"未找到输入框: {input_sel}")
                box.first.fill(interact_cfg.get("input_value", search_query or ""))
                submit_mode = interact_cfg.get("submit", "enter")
                new_tab = bool(interact_cfg.get("new_tab", False))
                if submit_mode == "click":
                    sel = interact_cfg.get("submit_selector")
                    if not sel:
                        raise RuntimeError("submit=click 但未指定 submit_selector")
                    if new_tab:
                        with context.expect_page(timeout=8000) as popup_info:
                            page.locator(sel).first.click()
                        result_page = popup_info.value
                    else:
                        page.locator(sel).first.click()
                        result_page = page
                else:
                    box.first.press("Enter")
                    result_page = page
                if result_page is not None:
                    try:
                        result_page.wait_for_load_state("domcontentloaded", timeout=timeout * 1000)
                    except Exception:
                        pass
                    wait_sel = interact_cfg.get("wait_selector")
                    if wait_sel:
                        try:
                            result_page.wait_for_selector(wait_sel, timeout=8000)
                        except Exception:
                            pass
                    try:
                        result_page.wait_for_timeout(int(interact_cfg.get("wait_ms", 1500)))
                    except Exception:
                        pass
            elif search_query:
                # 模拟真实用户：打开搜索页 -> 在输入框填入关键词 -> 触发搜索。
                # 按起始页结构自动适配各引擎：
                #   360(so.com)：textarea#search-ai-textarea + button.search-ai__submit
                #   头条(so.toutiao.com)：input[name=keyword] + form.submit()（回车不触发）
                #   bing：input#sb_form_q + 表单 submit
                # 交互路径带完整参数，避免直接拼 URL 时的查询改写/实体泛化。
                page.goto(url, timeout=timeout * 1000, wait_until="domcontentloaded")
                # 起始页输入框可能是异步渲染，短暂等待避免误判为 bing 分支
                try:
                    page.wait_for_selector("#search-ai-textarea, input[name=keyword], #sb_form_q",
                                           state="attached", timeout=4000)
                except Exception:
                    pass
                so_box = page.locator("#search-ai-textarea")
                tt_box = page.locator('input[name="keyword"]')
                if so_box.count() > 0:
                    # 360 搜索（AI 首页）：填入 textarea，点搜索按钮提交
                    so_box.first.fill(search_query)
                    try:
                        page.locator(".search-ai__submit").first.click(timeout=5000)
                    except Exception:
                        so_box.first.press("Enter")
                    try:
                        page.wait_for_url("**/s?*", timeout=min(timeout * 1000, 8000))
                    except Exception:
                        pass
                    page.wait_for_load_state("domcontentloaded", timeout=timeout * 1000)
                    try:
                        page.wait_for_selector("li.res-list h3 a", state="attached",
                                               timeout=min(timeout * 1000, 5000))
                    except Exception:
                        pass
                elif tt_box.count() > 0:
                    # 头条搜索：结果页输入框填词，form.submit() 触发（回车走 SPA 内部逻辑不跳转）
                    tt_box.first.fill(search_query)
                    try:
                        page.evaluate(
                            "() => { const f=document.querySelector('input[name=keyword]').closest('form');"
                            " if(f) f.submit(); }")
                    except Exception:
                        tt_box.first.press("Enter")
                    # 头条结果页是异步填充，轮询等待列表出现足够条数（比固定 sleep 稳）
                    for _ in range(12):
                        try:
                            page.wait_for_timeout(700)
                            if page.locator(".result-content").count() >= 3:
                                break
                        except Exception:
                            break
                    try:
                        page.wait_for_selector(".result-content", state="attached",
                                               timeout=min(timeout * 1000, 5000))
                    except Exception:
                        pass
                else:
                    # bing 兼容：input 填词，表单 submit（回车会误选联想词）
                    box = page.locator("#sb_form_q")
                    if box.count() == 0:
                        box = page.locator("input[name=q]")
                    box.fill(search_query)
                    try:
                        page.evaluate("() => document.querySelector('#sb_form').submit()")
                    except Exception:
                        box.press("Enter")
                    try:
                        page.wait_for_url("**/search?*", timeout=min(timeout * 1000, 8000))
                    except Exception:
                        pass
                    page.wait_for_load_state("domcontentloaded", timeout=timeout * 1000)
                    try:
                        page.wait_for_selector("li.b_algo h2 a", state="attached",
                                               timeout=min(timeout * 1000, 5000))
                    except Exception:
                        pass
                try:
                    page.wait_for_timeout(200)
                except Exception:
                    pass
                logger.info("交互搜索完成 url=%s", page.url)
            else:
                page.goto(url, timeout=timeout * 1000, wait_until="domcontentloaded")
                if wait_fast:
                    # 搜索结果页多为服务端渲染，短暂等待让列表填充即可，省去 networkidle 长等待
                    try:
                        page.wait_for_timeout(1000)
                    except Exception:
                        pass
                else:
                    try:
                        page.wait_for_load_state("networkidle", timeout=min(timeout * 1000, 8000))
                    except Exception:
                        pass
            html = (result_page or page).content()
            context.close()
        except Exception as e:
            logger.warning("浏览器渲染失败 %s: %s", url, e)
            # 交互中途失败（如首页被验证页替换导致找不到输入框）时，取回当前页面内容，
            # 让上层能识别出"人机验证"并给出准确提示，而不是笼统的空结果。
            if not html:
                for pg in (result_page, page):
                    if pg is None:
                        continue
                    try:
                        html = pg.content() or ""
                        if html:
                            break
                    except Exception:
                        pass
            # 浏览器可能已崩溃，下次重建（沿用原有容错逻辑）
            if browser is not None:
                try:
                    browser.close()
                except Exception:
                    pass
                browser = None
        finally:
            result_q.put(html)
    if browser is not None:
        try:
            browser.close()
        except Exception:
            pass
    if pw is not None:
        try:
            pw.stop()
        except Exception:
            pass


def _render_with_browser(url, timeout=BROWSER_TIMEOUT, wait_fast=False):
    """在后台线程渲染页面，返回渲染后的 HTML；失败返回空字符串。

    wait_fast=True 时跳过 networkidle 等待，适合服务端渲染的搜索结果页。
    """
    if not HAS_PLAYWRIGHT:
        return ""
    # 导航前再次校验，防止解析结果变化后访问到内网地址
    if not _is_safe_url(url):
        logger.warning("浏览器渲染前 SSRF 校验未通过: %s", url)
        return ""

    _ensure_browser_pool()
    result_q = queue.Queue(maxsize=1)
    _browser_req_queue.put((url, timeout, result_q, wait_fast))
    try:
        return result_q.get(timeout=timeout + 10) or ""
    except queue.Empty:
        logger.warning("浏览器渲染超时: %s", url)
        return ""


def _search_home_with_browser(query, timeout=BROWSER_TIMEOUT, engine="so"):
    """交互式搜索：打开指定搜索引擎的起始页，填词并触发搜索，返回结果页 HTML。

    与 _render_with_browser 的区别是走"真实用户交互"路径（见 _browser_worker 内注释），
    可避免搜索引擎对直接拼链接的中文长尾查询做错误的查询改写。起始页由 engine 决定：
    so -> 360 首页，toutiao -> 头条搜索页，bing -> bing 首页。
    """
    if not HAS_PLAYWRIGHT:
        return ""
    home_url = _engine_start_url(engine, query)
    if not _is_safe_url(home_url):
        logger.warning("搜索首页 URL 未通过安全校验: %s", home_url)
        return ""

    _ensure_browser_pool()
    result_q = queue.Queue(maxsize=1)
    # 五元组末位为 search_query，标记 worker 走交互搜索分支
    _browser_req_queue.put((home_url, timeout, result_q, True, query))
    try:
        return result_q.get(timeout=timeout + 10) or ""
    except queue.Empty:
        logger.warning("交互式搜索超时: %s", query)
        return ""


def interactive_search_html(start_url, query, interact_cfg, timeout=BROWSER_TIMEOUT):
    """通用交互搜索：打开 start_url，按 interact_cfg 在输入框填入 query 并触发搜索，
    返回最终结果页 HTML；失败返回空字符串。

    与 _search_home_with_browser 共用同一个 Playwright 后台线程/浏览器实例。
    interact_cfg 的字段说明见 _browser_worker 内的通用交互分支。
    """
    if not HAS_PLAYWRIGHT:
        return ""
    if not _is_safe_url(start_url):
        logger.warning("交互搜索起始页 URL 未通过安全校验: %s", start_url)
        return ""
    _ensure_browser_pool()
    result_q = queue.Queue(maxsize=1)
    # 六元组末位为 interact_cfg，标记 worker 走通用交互分支
    _browser_req_queue.put((start_url, timeout, result_q, True, query, interact_cfg))
    try:
        return result_q.get(timeout=timeout + 15) or ""
    except queue.Empty:
        logger.warning("通用交互搜索超时: %s", query)
        return ""


def fetch_web_content(url, timeout=FETCH_TIMEOUT):
    """抓取单个网页的正文，返回 FetchResult(text, error)。

    成功时 error 为空、text 为正文；失败时 text 为空、error 为原因码。
    长度由环境变量 FETCH_MAX_LENGTH 决定（默认 4000，夹到 500..50000）。
    """
    limit = _env_limit("FETCH_MAX_LENGTH", DEFAULT_FETCH_LENGTH,
                       MIN_FETCH_LENGTH, MAX_FETCH_LENGTH)

    if not _is_safe_url(url):
        logger.warning("跳过不安全或非公网的 URL: %s", url)
        return FetchResult("", ERR_UNSAFE)

    headers = {
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/91.0.4472.124 Safari/537.36',
        'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8',
        'Accept-Language': 'zh-CN,zh;q=0.9,en;q=0.8',
    }

    def do_get(target, verify=True):
        """发起一次 GET。证书失败时可降级为不校验（默认开启）。"""
        try:
            return requests.get(target, headers=headers, timeout=timeout,
                                allow_redirects=False, verify=verify)
        except requests.exceptions.SSLError:
            if verify and FETCH_ALLOW_INSECURE_SSL:
                logger.warning("SSL 证书校验失败，降级跳过校验重试: %s", target)
                return requests.get(target, headers=headers, timeout=timeout,
                                    allow_redirects=False, verify=False)
            raise

    try:
        # 手动跟随重定向并逐跳校验，避免"公网 URL 跳转到内网"绕过 SSRF 防护
        current_url = url
        for _ in range(5):
            response = do_get(current_url)
            if not response.is_redirect:
                break
            location = response.headers.get("Location")
            if not location:
                return FetchResult("", ERR_NETWORK)
            current_url = requests.compat.urljoin(current_url, location)
            # 目标站把请求引向人机验证页时，明确告知而非空失败
            if _looks_like_captcha(current_url, ""):
                logger.warning("命中国家反爬人机验证跳转: %s", current_url)
                return FetchResult("", ERR_CAPTCHA)
            if not _is_safe_url(current_url):
                logger.warning("跳过不安全的重定向地址: %s", current_url)
                return FetchResult("", ERR_UNSAFE)
        else:
            logger.warning("重定向次数过多: %s", url)
            return FetchResult("", ERR_NETWORK)

        try:
            response.raise_for_status()
        except requests.exceptions.HTTPError as e:
            return FetchResult("", ERR_HTTP + f"|{e.response.status_code}")

        # 修正未声明或错误声明编码的网页，避免中文乱码
        if not response.encoding or response.encoding.lower() == "iso-8859-1":
            response.encoding = response.apparent_encoding

        text = _smart_extract(response.text, current_url)

        # 静态正文过短：多为 JS 动态渲染页面，尝试无头浏览器渲染兜底。
        # 仅在启用且 Playwright 可用时触发，避免正常页面都走慢路径。
        if (FETCH_BROWSER_FALLBACK and HAS_PLAYWRIGHT and len(text) < BROWSER_MIN_TEXT):
            logger.info("静态正文过短(%d字)，尝试浏览器渲染: %s", len(text), current_url)
            rendered_html = _render_with_browser(current_url)
            if rendered_html:
                rendered_text = _smart_extract(rendered_html, current_url)
                # 取渲染后更完整的正文
                if len(rendered_text) > len(text):
                    logger.info("浏览器渲染获得更完整正文: %d -> %d 字", len(text), len(rendered_text))
                    text = rendered_text

        # 正文极短且含验证关键词（有些站不跳转，直接渲染验证页）
        if _looks_like_captcha(current_url, text):
            logger.warning("目标页疑似人机验证页: %s", current_url)
            return FetchResult("", ERR_CAPTCHA)
        if not text:
            return FetchResult("", ERR_EMPTY)

        if len(text) > limit:
            text = text[:limit] + f"...[正文已截断至 {limit} 字符]"

        return FetchResult(text, "")

    except requests.exceptions.Timeout:
        logger.warning("抓取超时: %s", url)
        return FetchResult("", ERR_TIMEOUT)
    except requests.exceptions.SSLError:
        logger.warning("SSL 证书错误且无法降级: %s", url)
        return FetchResult("", ERR_SSL)
    except requests.exceptions.RequestException as e:
        logger.warning("请求错误 %s: %s", url, e)
        return FetchResult("", ERR_NETWORK)
    except Exception as e:
        logger.warning("处理错误 %s: %s", url, e)
        return FetchResult("", ERR_NETWORK)


def _clean_bing_url(url):
    """把 bing 的跳转链接还原成真实地址；普通直链原样返回。

    bing 部分结果的 href 形如 /ck/a?...&u=a1<base64url>，真实地址藏在 u 参数里。
    """
    if not url:
        return url
    if url.startswith("/ck/a?") or "/ck/a?" in url:
        try:
            from urllib.parse import urlparse as _up, parse_qs as _pq
            full = url if url.startswith("http") else "https://cn.bing.com" + url
            u = _pq(_up(full).query).get("u", [""])[0]
            if u.startswith("a1") and len(u) > 2:
                raw = u[2:] + "=" * (-len(u[2:]) % 4)
                import base64
                decoded = base64.urlsafe_b64decode(raw).decode("utf-8", "ignore")
                if decoded.startswith(("http://", "https://")):
                    return decoded
        except Exception:
            pass
    return url


def _search_source_label():
    """从浏览器检索入口推导来源标签，如 browser:cn.bing.com。"""
    try:
        host = urlparse(SEARCH_FALLBACK_URL).hostname or "browser"
    except Exception:
        host = "browser"
    return f"browser:{host}"


def _node_text(node):
    """提取节点文本，但不因高亮标签在词中间插入空格。

    bing 会把命中关键词包在 <strong> 里，例如
    ``2026一文看懂产业链：<strong>存储</strong>芯片本轮<strong>涨价</strong>``。
    BeautifulSoup 的 get_text(" ", ...) 会在每个文本节点之间插入空格，
    导致标题变成“存储 芯片本轮 涨价”，看起来像乱码。这里用空分隔符拼接，
    只把真实存在的连续空白折叠成一个空格，并去掉零宽字符。
    """
    if node is None:
        return ""
    text = node.get_text(separator="", strip=False)
    text = text.replace("\u200b", "").replace("\u2060", "")
    return re.sub(r"\s+", " ", text).strip()


def _parse_bing_html(html, limit, source):
    """解析 bing 结果页 HTML，返回 [{title,url,snippet,source}, ...]（不含 index）。"""
    soup = BeautifulSoup(html, 'html.parser')
    parsed = []
    for li in soup.select("li.b_algo"):
        h2 = li.select_one("h2")
        a = h2.select_one("a") if h2 else li.select_one("h2 a")
        if not a:
            continue
        title = _node_text(a)
        url = _clean_bing_url((a.get("href") or "").strip())
        if not title or not url or not _is_safe_url(url):
            continue
        cap = li.select_one(".b_caption p") or li.select_one("p")
        if cap is not None:
            # bing 会在摘要末尾塞一个“阅读更多”链接，它不是正文内容
            for extra in cap.select("a.b_algoReadMore"):
                extra.extract()
        snippet = _node_text(cap)
        if len(snippet) > limit:
            snippet = snippet[:limit] + "..."
        parsed.append({"title": title, "url": url, "snippet": snippet, "source": source})
    return parsed


def _parse_so_html(html, limit, source):
    """解析 360 搜索结果页 HTML，返回 [{title,url,snippet,source}, ...]（不含 index）。

    结果条目为 li.res-list，标题 h3 a，真实地址在 a[data-mdurl]（href 是加密的
    so.com/link 跳转，不能直接用），摘要在 .res-desc / .res-rich。
    首条常是 AI 卡片（无 h3 a），自动跳过。
    """
    soup = BeautifulSoup(html, "html.parser")
    parsed = []
    for li in soup.select("li.res-list"):
        a = li.select_one("h3 a")
        if not a:
            continue  # AI 卡片等非自然结果
        title = _node_text(a)
        # 真实 URL 优先取 data-mdurl；否则退回 href 并还原相对地址
        url = a.get("data-mdurl") or (a.get("href") or "").strip()
        if url and url.startswith("/"):
            url = "https://www.so.com" + url
        if not title or not url or not _is_safe_url(url):
            continue
        cap = li.select_one(".res-desc") or li.select_one(".res-rich") or li.select_one("p")
        snippet = _node_text(cap)
        if len(snippet) > limit:
            snippet = snippet[:limit] + "..."
        parsed.append({"title": title, "url": url, "snippet": snippet, "source": source})
    return parsed


def _parse_toutiao_html(html, limit, source, resolve_urls=True):
    """解析头条搜索结果页 HTML，返回 [{title,url,snippet,source}, ...]。

    条目为 div.result-content，标题取首个 a 的文本（用空分隔拼接避免 <strong>
    高亮插入空格），摘要取 .l-natural_summary。真实 URL 分两种：
      1) 外链结果：cr-params JSON 的 url 里含 h5_url=真实地址，直接解码；
      2) 头条自有文章：cr-params.url 为 null，href 是 /search/jump?...jtoken=，
         需跟随一次重定向，从最终 URL 的 h5_url 参数取真实地址。
    第 2 种并发解析（10 条约 1 秒），失败则保留 jump 链接（仍可点击跳转）。
    """
    soup = BeautifulSoup(html, "html.parser")
    cards = soup.select(".result-content")
    if not cards:
        return []

    items = []  # (title, url_or_jump, snippet, need_resolve)
    for d in cards:
        a = d.select_one("a")
        if not a:
            continue
        title = _node_text(a)
        if not title:
            continue
        # 摘要：正文摘要在 .l-natural_summary，含 span.line-clamp-2
        cap = d.select_one(".l-natural_summary") or d.select_one(".line-clamp-2")
        snippet = _node_text(cap)
        if len(snippet) > limit:
            snippet = snippet[:limit] + "..."

        url = ""
        need_resolve = False
        cp = d.get("cr-params") or ""
        if cp:
            try:
                obj = json.loads(cp)
                raw_url = obj.get("url") or ""
                m = re.search(r"h5_url=([^&]+)", raw_url)
                if m:
                    url = unquote(m.group(1))
                elif raw_url.startswith(("http://", "https://")):
                    url = raw_url
            except Exception:
                pass
        if not url:
            href = (a.get("href") or "").strip()
            if href.startswith("/"):
                href = "https://so.toutiao.com" + href
            url = href
            need_resolve = bool(href) and "/search/jump" in href
        items.append((title, url, snippet, need_resolve))

    if resolve_urls:
        need_idx = [i for i, it in enumerate(items) if it[3]]
        if need_idx:
            def resolve_one(i):
                href = items[i][1]
                try:
                    r = requests.get(href, headers={"User-Agent": (
                        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                        "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")},
                        allow_redirects=True, timeout=8)
                    m = re.search(r"h5_url=([^&]+)", r.url)
                    if m:
                        return i, unquote(m.group(1))
                    if r.url.startswith(("http://", "https://")) and "so.toutiao.com" not in r.url:
                        return i, r.url
                except Exception:
                    pass
                return i, None
            from concurrent.futures import ThreadPoolExecutor
            with ThreadPoolExecutor(max_workers=min(10, len(need_idx))) as ex:
                for i, real in ex.map(resolve_one, need_idx):
                    if real:
                        title, _, snippet, _ = items[i]
                        items[i] = (title, real, snippet, False)

    parsed = []
    for title, url, snippet, _ in items:
        # 过滤掉"相关搜索"这类站内跳转（无真实内容页）
        if "/search?" in url and "keyword=" in url:
            continue
        if not url or not _is_safe_url(url):
            continue
        parsed.append({"title": title, "url": url, "snippet": snippet, "source": source})
    return parsed


def _parse_search_html(html, limit, source):
    """按页面结构自动选择解析器：360 结果页用 li.res-list，
    头条用 div.result-content，bing 用 li.b_algo。"""
    if "res-list" in html:
        return _parse_so_html(html, limit, source)
    if "result-content" in html:
        return _parse_toutiao_html(html, limit, source)
    return _parse_bing_html(html, limit, source)


def _search_via_browser(query, count, limit, engine="so"):
    """浏览器搜索单路：用无头浏览器交互搜索并解析结果。

    engine: so（360）/ toutiao（头条）/ bing。模拟真实用户打开起始页 ->
    输入框填词 -> 触发搜索，避免直接拼 URL 导致的查询改写/实体泛化。
    复用进程级 Playwright worker 池，失败时返回空列表。
    """
    if not HAS_PLAYWRIGHT:
        return []
    label = _engine_source_label(engine)
    # 主路径：交互搜索
    html = _search_home_with_browser(query, timeout=BROWSER_TIMEOUT, engine=engine)
    if html:
        try:
            parsed = _parse_search_html(html, limit, label)
            if parsed:
                logger.info("浏览器搜索命中 engine=%s 结果数=%d", engine, len(parsed))
                return parsed[:count]
            logger.warning("交互搜索未解析出结果 engine=%s，尝试直拼链接兜底: %s", engine, query)
        except Exception as e:
            logger.warning("交互搜索解析失败 engine=%s: %s", engine, e)
    # 兜底路径：交互失败时先重试一次交互（头条异步渲染波动较大），再退回直拼 URL
    if engine == "toutiao":
        retry_html = _search_home_with_browser(query, timeout=BROWSER_TIMEOUT, engine=engine)
        if retry_html:
            try:
                parsed = _parse_search_html(retry_html, limit, label)
                if parsed:
                    logger.info("头条交互重试成功，结果数=%d", len(parsed))
                    return parsed[:count]
            except Exception:
                pass
        target = "https://so.toutiao.com/search?keyword=" + quote(query)
    else:
        target = SEARCH_FALLBACK_URL.replace("{query}", quote(query))
    if not _is_safe_url(target):
        logger.warning("浏览器搜索 URL 未通过安全校验: %s", target)
        return []
    html = _render_with_browser(target, timeout=BROWSER_TIMEOUT, wait_fast=True)
    if not html:
        logger.warning("浏览器搜索未获取到页面 engine=%s: %s", engine, target)
        return []
    try:
        parsed = _parse_search_html(html, limit, label)
    except Exception as e:
        logger.warning("浏览器搜索解析失败 engine=%s: %s", engine, e)
        return []
    return parsed[:count]


def _search_via_searxng(query, count, limit, language, timeout=30):
    """SearXNG 单路搜索，返回 [{title,url,snippet,source}, ...]；失败抛异常由调用方处理。"""
    searxng_host = os.getenv("SEARXNG_HOST", "http://localhost:8080")
    params = {"q": query, "format": "json", "count": count, "language": language}
    # 限定引擎，避免被封/超时的引擎把整次请求拖垮（见 SEARXNG_ENGINES 说明）
    if SEARXNG_ENGINES:
        params["engines"] = SEARXNG_ENGINES
    response = requests.get(f"{searxng_host}/search", params=params, timeout=timeout)
    if response.status_code != 200:
        raise RuntimeError(f"搜索服务请求失败，状态码: {response.status_code}")
    data = response.json()
    parsed = []
    for item in data.get("results", [])[:count]:
        snippet = (item.get("content") or "").strip()
        if len(snippet) > limit:
            snippet = snippet[:limit] + "..."
        engine = item.get("engine") or "searxng"
        parsed.append({
            "title": item.get("title", ""),
            "url": item.get("url", ""),
            "snippet": snippet,
            "source": f"searxng:{engine}",
        })
    return parsed


def _search_via_openserp(query, count, limit, timeout=15):
    """OpenSERP 补充搜索源（/mega/search 聚合），返回 [{title,url,snippet,source}, ...]。

    OpenSERP 内部并行检索 google/duckduckgo/bing/baidu 并合并；每条结果标注
    source=openserp:<engine> 便于按来源质量排序。google 部分结果为加密跳转
    （google.com/goto?url=...），无法还原真实地址且本机直连 google 不可达，
    直接跳过，避免后续 fetch_url 失败。
    """
    if not OPENSERP_HOST:
        return []
    engine_limit = max(1, min(count, OPENSERP_PER_ENGINE))
    params = {
        "text": query,
        "engines": ",".join(OPENSERP_ENGINES),
        "mode": "balanced",
        "limit": engine_limit,
    }
    try:
        response = requests.get(f"{OPENSERP_HOST}/mega/search", params=params,
                                timeout=timeout)
        if response.status_code != 200:
            logger.warning("OpenSERP 请求失败: 状态码 %s", response.status_code)
            return []
        data = response.json()
    except Exception as e:
        logger.warning("OpenSERP 搜索异常: %s", e)
        return []

    parsed = []
    for item in data.get("results", []):
        # 仅保留自然结果，跳过广告/非自然条目
        if item.get("type") not in (None, "organic"):
            continue
        title = (item.get("title") or "").strip()
        url = (item.get("url") or "").strip()
        if not title or not url or not _is_safe_url(url):
            continue
        # google 加密跳转链接无法还原真实地址（国内直连 google 也不可达）
        if "google.com/goto" in url or "google.com/url?" in url:
            continue
        snippet = (item.get("snippet") or "").strip()
        if len(snippet) > limit:
            snippet = snippet[:limit] + "..."
        engine = (item.get("engine") or "openserp").strip().lower()
        parsed.append({
            "title": title,
            "url": url,
            "snippet": snippet,
            "source": f"openserp:{engine}",
        })
    return parsed[:max(count * 2, 24)]


def _source_engine_name(source):
    """把 source 标签归一为质量排序用的引擎名。

    例如 browser:www.so.com → so、browser:so.toutiao.com → toutiao、
    openserp:google → google、searxng:bing → searxng（兜底统一按最低质量）。
    """
    s = (source or "").lower()
    if s.startswith("searxng"):
        return "searxng"
    if s.startswith("openserp:"):
        return s.split(":", 1)[1].split(":", 1)[0]
    if s.startswith("browser:"):
        host = s.split(":", 1)[1] if ":" in s else ""
        if "toutiao" in host:
            return "toutiao"
        if "so.com" in host:
            return "so"
        if "bing" in host:
            return "bing"
        return host
    return "other"


def _source_quality(item):
    """返回该结果来源的质量分（数字越大质量越高）。"""
    return _SOURCE_QUALITY.get(_source_engine_name(item.get("source")), 0)


def _url_dedup_key(url):
    """URL 去重键：统一大小写，并剔除不改变内容的跟踪/分享参数。

    例如同一篇虎嗅文章可能被返回为 .../4904875.html 和 .../4904875.html?type=...
    这里对 .html/.htm 文章页直接忽略 query（多媒体现在 query 里的是分享/跟踪参数），
    其余页面仅剔除 utm_*/spm 等常见跟踪参数，避免把不同内容页误合并。
    """
    raw = (url or "").strip()
    if not raw:
        return ""
    try:
        p = urlparse(raw)
    except Exception:
        return raw.rstrip("/").lower()
    path = p.path.lower()
    query = p.query
    if path.endswith((".html", ".htm")):
        query = ""
    elif query:
        from urllib.parse import parse_qsl, urlencode
        pairs = [(k, v) for k, v in parse_qsl(query, keep_blank_values=True)
                 if not k.lower().startswith(("utm_", "spm", "fbclid", "gclid", "share_"))]
        query = urlencode(pairs)
    key = f"{p.scheme.lower()}://{p.netloc.lower()}{path}"
    if query:
        key += f"?{query}"
    return key.rstrip("/")


def _merge_results(*batches):
    """合并多路结果：按 URL 去重，同一 URL 保留来源质量最高的一条。

    同一链接可能被多个来源返回（如 google/bing/duckduckgo 都命中同一篇知乎），
    去重时保留质量优先级更高的来源；后续综合排序再统一处理顺序。
    """
    merged = {}
    for batch in batches:
        for item in (batch or []):
            key = _url_dedup_key(item.get("url"))
            if not key:
                continue
            cur = merged.get(key)
            if cur is None or _source_quality(item) > _source_quality(cur):
                merged[key] = item
    return list(merged.values())


def _query_terms(query):
    """把查询拆成匹配单元：中文相邻二字 bigram + 英文/数字整词。

    中文不做分词（无依赖），用 bigram 近似：例如"泗泾天街开工"拆成
    泗泾/泾天/天街/街开/开工，能覆盖长尾意图词，又避免单字（如"泗"）误命中。
    """
    words = re.findall(r"[a-zA-Z][a-zA-Z0-9]*|\d+", query.lower())
    zh = re.sub(r"[a-zA-Z0-9\s]+", "", query)
    grams = [zh[i:i + 2] for i in range(len(zh) - 1)] if len(zh) >= 2 else ([zh] if zh else [])
    return words + grams


def _relevance_score(query, item):
    """通用相关性打分：查询结果与 query 的匹配程度，用于把相关结果排到前面。

    解决搜索引擎对强实体词（如"龙湖"/"存储芯片"）锁定百科实体、
    忽略长尾意图词导致前几条全是官网/百科的问题。纯按字面匹配，
    不针对任何具体 query 特判，对所有查询通用。
    - 标题命中权重 2，摘要命中权重 1；
    - 命中比例为主，命中绝对数为辅（长查询不会因命中少被埋没）；
    - 轻微惩罚百科/聚合门户首页，进一步降低泛化结果排序。
    """
    terms = _query_terms(query)
    if not terms:
        return 0.0
    title = (item.get("title") or "").lower()
    snippet = (item.get("snippet") or "").lower()
    hit = 0.0
    for t in terms:
        if t in title:
            hit += 2.0
        elif t in snippet:
            hit += 1.0
    ratio = sum(1.0 for t in terms if t in title or t in snippet) / len(terms)
    url = (item.get("url") or "").lower()
    # 轻微降权：百科/知道/问答、泛视频聚合、搜索跳转页与站点首页（实体泛化/低质高发区）
    penalty = 0.0
    if any(d in url for d in ("baike.baidu.com", "zhidao.baidu.com", "zhihu.com/question")):
        penalty += 0.35
    if any(d in url for d in ("haokan.baidu.com", "ai.so.com", "so.com/search")):
        penalty += 0.5  # 泛视频聚合 / 搜索跳转页，多为标题党或二次聚合
    if any(d in url for d in ("wenku.so.com", "360kan.com/s?q=", "image.so.com")):
        penalty += 0.8  # 站内搜索/图片/文库聚合页：标题几乎复述 query，无正文价值
    if re.match(r"https?://[^/]+/?$", url):  # 纯站点首页，无路径
        penalty += 0.2
    return ratio * 10 + hit - penalty * 10


def search(query: str, count: int = 0) -> str:
    """多源并行检索：浏览器通道（360/头条）+ OpenSERP 补充，SearXNG 兜底。

    主通道：SEARCH_ENGINES（默认 so + toutiao）与 OpenSERP 的
    google/duckduckgo/bing/baidu 并行检索，合并去重（同一 URL 保留质量更高的
    来源），再按「相关性分 + 来源质量加权」排序。来源质量顺序：
    google > 头条 > 360 > duckduckgo > bing > baidu > searxng（兜底最低）。
    仅当主通道合并结果少于 SEARCH_FALLBACK_MIN 条时，才调用 SearXNG 补位。
    条数由 SEARCH_RESULT_COUNT 决定（默认 16），摘要长度由 SEARXNG_SNIPPET_LEN 决定。
    """
    from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout

    limit = _env_limit("SEARXNG_SNIPPET_LEN", DEFAULT_SNIPPET_LEN,
                       MIN_SNIPPET_LEN, MAX_SNIPPET_LEN)
    language = os.getenv("SEARXNG_LANGUAGE", "zh")
    # 每路多取候选留去重余量
    candidate = max(SEARCH_RESULT_COUNT * 2, 20)

    pool = None
    try:
        browser_batches = []   # 各引擎结果列表
        used_engines = []
        openserp_results = []
        sx_results = []

        browser_enabled = SEARCH_BROWSER_FALLBACK and HAS_PLAYWRIGHT
        openserp_enabled = bool(OPENSERP_HOST)

        if browser_enabled or openserp_enabled:
            # 浏览器各引擎与 OpenSERP 并行提交：浏览器任务进 Playwright worker 池，
            # OpenSERP 为独立 HTTP 请求，两路互不阻塞。
            workers = (len(SEARCH_ENGINES) if browser_enabled else 0) + (1 if openserp_enabled else 0)
            pool = ThreadPoolExecutor(max_workers=max(workers, 1))
            futures = {}
            if browser_enabled:
                for engine in SEARCH_ENGINES:
                    futures[("browser", engine)] = pool.submit(
                        lambda e=engine: _search_via_browser(query, candidate, limit, e))
            if openserp_enabled:
                futures[("openserp", "openserp")] = pool.submit(
                    lambda: _search_via_openserp(query, candidate, limit, OPENSERP_TIMEOUT))

            for (kind, name), fut in futures.items():
                wait = (BROWSER_TIMEOUT + 15) if kind == "browser" else (OPENSERP_TIMEOUT + 5)
                try:
                    batch = fut.result(timeout=wait)
                except FutureTimeout:
                    logger.warning("%s 搜索超时: %s", kind, name)
                    fut.cancel()
                    batch = []
                except Exception as e:
                    logger.warning("%s 搜索失败 %s: %s", kind, name, e)
                    batch = []
                if kind == "browser":
                    browser_batches.append(batch)
                    used_engines.append(name)
                else:
                    openserp_results = batch

            # 主通道（浏览器 + OpenSERP）结果不足时才启用 SearXNG 兜底
            primary_total = sum(len(b) for b in browser_batches) + len(openserp_results)
            if primary_total < SEARCH_FALLBACK_MIN:
                logger.info("主通道结果不足(%d<%d)，启用 SearXNG 兜底",
                            primary_total, SEARCH_FALLBACK_MIN)
                try:
                    sx_results = _search_via_searxng(
                        query, candidate, limit, language, timeout=SEARCH_SX_TIMEOUT)
                except Exception as e:
                    logger.warning("SearXNG 兜底失败: %s", e)
                    sx_results = []
        else:
            # 主通道全部关闭：SearXNG 作为唯一来源
            try:
                sx_results = _search_via_searxng(
                    query, candidate, limit, language, timeout=SEARCH_SX_TIMEOUT)
            except Exception as e:
                logger.warning("SearXNG 搜索失败: %s", e)

        # 合并去重：浏览器 + OpenSERP 为主通道，SearXNG 仅兜底补位
        merged = _merge_results(*browser_batches, openserp_results, sx_results)
        # 综合排序：相关性分为主，来源质量加权
        # （google > 头条 > 360 > duckduckgo > bing > baidu > searxng）
        merged.sort(key=lambda it: -(_relevance_score(query, it)
                                     + _source_quality(it) * SOURCE_QUALITY_WEIGHT))
        results = merged[:SEARCH_RESULT_COUNT]
        for idx, item in enumerate(results, 1):
            item["index"] = idx

        if not results:
            return json.dumps({
                "query": query,
                "count": 0,
                "source": "none",
                "snippet_limit": limit,
                "hint": "未获取到搜索结果，请换用不同的关键词重试。",
                "results": [],
            }, ensure_ascii=False)

        adopted = {}
        for item in results:
            s = item.get("source", "unknown")
            adopted[s] = adopted.get(s, 0) + 1

        return json.dumps({
            "query": query,
            "count": len(results),
            "source": "merged",
            "sources": {
                "engines": used_engines,
                "browser_candidates": [len(b) for b in browser_batches],
                "openserp_engines": list(OPENSERP_ENGINES) if openserp_enabled else [],
                "openserp_candidates": len(openserp_results),
                "searxng_candidates": len(sx_results),
                "searxng_used": bool(sx_results),
                "quality_order": SOURCE_QUALITY_ORDER,
                "adopted": adopted,
            },
            "snippet_limit": limit,
            "hint": "以上仅为搜索摘要。每条结果的 source 字段标明其采用来源；"
                    "若需某网页的完整正文，请调用 fetch_url 并传入对应的 url 进行深入阅读。",
            "results": results,
        }, ensure_ascii=False)

    except Exception as e:
        return json.dumps({"error": f"搜索处理异常: {str(e)}", "query": query}, ensure_ascii=False)
    finally:
        if pool is not None:
            pool.shutdown(wait=False, cancel_futures=True)


def test_search():
    """本地冒烟测试。"""
    if not os.getenv("SEARXNG_HOST"):
        os.environ["SEARXNG_HOST"] = "http://localhost:8080"

    data = json.loads(search("Python编程"))
    print("搜索结果示例:")
    if "results" in data:
        for item in data["results"][:2]:
            print(f"\n--- 结果 {item['index']} ---")
            print(f"标题: {item['title']}")
            print(f"URL: {item['url']}")
            print(f"摘要: {item['snippet'][:100]}...")
    print(f"\n总结果数: {data.get('count', 0)}")
    print(f"提示: {data.get('hint', '')}")


if __name__ == "__main__":
    test_search()
