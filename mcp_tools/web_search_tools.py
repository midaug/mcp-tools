import ipaddress
import json
import re
import logging
import os
import socket
import threading
import queue
from collections import namedtuple
from urllib.parse import urlparse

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


# Playwright Sync API 不能在 asyncio 事件循环所在线程使用（FastMCP 工具运行在
# asyncio 循环里），因此放到专用后台线程执行，通过队列通信。进程级复用一个
# 浏览器实例，摊薄启动开销。
_browser_thread = None
_browser_req_queue = None
_browser_lock = threading.Lock()


def _browser_worker(req_q):
    """后台线程：持有唯一的 Playwright 实例，循环处理渲染请求。"""
    pw = None
    browser = None
    while True:
        item = req_q.get()
        if item is None:  # 停止信号
            break
        url, timeout, result_q = item
        html = ""
        try:
            if browser is None:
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
            page.goto(url, timeout=timeout * 1000, wait_until="domcontentloaded")
            try:
                page.wait_for_load_state("networkidle", timeout=min(timeout * 1000, 8000))
            except Exception:
                pass
            html = page.content()
            context.close()
        except Exception as e:
            logger.warning("浏览器渲染失败 %s: %s", url, e)
            # 浏览器可能已崩溃，下次重建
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


def _render_with_browser(url, timeout=BROWSER_TIMEOUT):
    """在后台线程渲染页面，返回渲染后的 HTML；失败返回空字符串。"""
    global _browser_thread, _browser_req_queue
    if not HAS_PLAYWRIGHT:
        return ""
    # 导航前再次校验，防止解析结果变化后访问到内网地址
    if not _is_safe_url(url):
        logger.warning("浏览器渲染前 SSRF 校验未通过: %s", url)
        return ""

    with _browser_lock:
        if _browser_thread is None:
            _browser_req_queue = queue.Queue()
            _browser_thread = threading.Thread(
                target=_browser_worker, args=(_browser_req_queue,), daemon=True,
                name="playwright-renderer",
            )
            _browser_thread.start()

    result_q = queue.Queue(maxsize=1)
    _browser_req_queue.put((url, timeout, result_q))
    try:
        return result_q.get(timeout=timeout + 10) or ""
    except queue.Empty:
        logger.warning("浏览器渲染超时: %s", url)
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


def search(query: str, count: int = 0) -> str:
    """调用 SearXNG 搜索，返回精简的标题/链接/摘要列表（不抓取网页正文）。

    count <= 0 时取 SEARXNG_COUNT，默认 8，夹到 1..20。
    摘要长度由环境变量 SEARXNG_SNIPPET_LEN 决定，默认 300，夹到 50..2000。
    """
    try:
        searxng_host = os.getenv("SEARXNG_HOST", "http://localhost:8080")
        if count <= 0:
            try:
                count = int(os.getenv("SEARXNG_COUNT", str(DEFAULT_COUNT)))
            except ValueError:
                count = DEFAULT_COUNT
        count = max(1, min(count, MAX_RESULTS))

        limit = _env_limit("SEARXNG_SNIPPET_LEN", DEFAULT_SNIPPET_LEN,
                           MIN_SNIPPET_LEN, MAX_SNIPPET_LEN)

        language = os.getenv("SEARXNG_LANGUAGE", "zh")
        params = {
            "q": query,
            "format": "json",
            "count": count,
            "language": language,
        }
        response = requests.get(f"{searxng_host}/search", params=params, timeout=30)

        if response.status_code != 200:
            return json.dumps({
                "error": f"搜索服务请求失败，状态码: {response.status_code}",
                "query": query,
            }, ensure_ascii=False)

        data = response.json()
        results = []
        for item in data.get("results", [])[:count]:
            snippet = (item.get("content") or "").strip()
            if len(snippet) > limit:
                snippet = snippet[:limit] + "..."
            results.append({
                "index": len(results) + 1,
                "title": item.get("title", ""),
                "url": item.get("url", ""),
                "snippet": snippet,
            })

        return json.dumps({
            "query": query,
            "count": len(results),
            "snippet_limit": limit,
            "hint": "以上仅为搜索摘要。若需某网页的完整正文，"
                    "请调用 fetch_url 并传入对应的 url 进行深入阅读。",
            "results": results,
        }, ensure_ascii=False)

    except requests.exceptions.RequestException as e:
        return json.dumps({"error": f"搜索请求异常: {str(e)}", "query": query}, ensure_ascii=False)
    except Exception as e:
        return json.dumps({"error": f"搜索处理异常: {str(e)}", "query": query}, ensure_ascii=False)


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
