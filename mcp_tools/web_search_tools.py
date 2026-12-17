import ipaddress
import json
import re
import logging
import os
import socket
from urllib.parse import urlparse

import requests
from bs4 import BeautifulSoup

logger = logging.getLogger(__name__)

# 抓取正文的超时（秒）
FETCH_TIMEOUT = 5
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


def fetch_web_content(url, timeout=FETCH_TIMEOUT):
    """抓取单个网页的正文纯文本，长度由环境变量 FETCH_MAX_LENGTH 决定。

    未配置时默认 4000，夹到 500..50000。失败/超时/不安全返回空字符串，
    原因写日志而非 stdout（避免污染 stdio 传输下的 MCP 协议）。
    """
    limit = _env_limit("FETCH_MAX_LENGTH", DEFAULT_FETCH_LENGTH,
                       MIN_FETCH_LENGTH, MAX_FETCH_LENGTH)

    if not _is_safe_url(url):
        logger.warning("跳过不安全或非公网的 URL: %s", url)
        return ""

    try:
        headers = {
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/91.0.4472.124 Safari/537.36',
            'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8',
            'Accept-Language': 'zh-CN,zh;q=0.9,en;q=0.8',
        }

        # 手动跟随重定向并逐跳校验，避免"公网 URL 跳转到内网"绕过 SSRF 防护
        current_url = url
        for _ in range(5):
            response = requests.get(current_url, headers=headers, timeout=timeout,
                                    allow_redirects=False)
            if not response.is_redirect:
                break
            location = response.headers.get("Location")
            if not location:
                return ""
            current_url = requests.compat.urljoin(current_url, location)
            if not _is_safe_url(current_url):
                logger.warning("跳过不安全的重定向地址: %s", current_url)
                return ""
        else:
            logger.warning("重定向次数过多: %s", url)
            return ""
        response.raise_for_status()

        # 修正未声明或错误声明编码的网页，避免中文乱码
        if not response.encoding or response.encoding.lower() == "iso-8859-1":
            response.encoding = response.apparent_encoding

        soup = BeautifulSoup(response.text, 'html.parser')
        # 去掉不承载正文的语义化标签，避免导航/页脚等噪声混入正文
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
        text = '\n'.join(part.strip() for part in text.splitlines() if part.strip())

        if len(text) > limit:
            text = text[:limit] + f"...[正文已截断至 {limit} 字符]"

        return text

    except requests.exceptions.Timeout:
        logger.warning("抓取超时: %s", url)
        return ""
    except requests.exceptions.RequestException as e:
        logger.warning("请求错误 %s: %s", url, e)
        return ""
    except Exception as e:
        logger.warning("处理错误 %s: %s", url, e)
        return ""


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
