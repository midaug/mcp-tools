"""什么值得买（smzdm）历史优惠搜索。

携带浏览器身份（Cookie 与请求头）请求站内搜索结果页，解析商品卡片。
站点对请求身份有校验，身份过期（返回人机验证页）时给出明确提示，
可通过环境变量 SMZDM_COOKIE 更新身份后重试。

返回字段：标题、链接、现价、原价、优惠平台/商城、发布时间、概览、值率等。
"""

import json
import logging
import os
import re
from urllib.parse import quote

import requests
from bs4 import BeautifulSoup

logger = logging.getLogger(__name__)

# 搜索结果条数上限
try:
    SMZDM_RESULT_COUNT = int(os.getenv("SMZDM_RESULT_COUNT", "12") or 12)
except ValueError:
    SMZDM_RESULT_COUNT = 12
SMZDM_RESULT_COUNT = max(1, min(SMZDM_RESULT_COUNT, 30))

# 概览截断长度
try:
    SMZDM_SUMMARY_LEN = int(os.getenv("SMZDM_SUMMARY_LEN", "160") or 160)
except ValueError:
    SMZDM_SUMMARY_LEN = 160
SMZDM_SUMMARY_LEN = max(40, min(SMZDM_SUMMARY_LEN, 1000))

# 搜索入口模板
SMZDM_SEARCH_URL = os.getenv(
    "SMZDM_SEARCH_URL",
    "https://search.smzdm.com/?s={query}&channel_id=haojia&v=b&mx_v=b",
)

# 榜单分类：友好名称 -> 精选页 URL（注意路径末尾的斜杠，缺失会被站点拦截）。
# 分类模式不需要 query，直接返回对应榜单。
CATEGORY_URLS = {
    "好价首页": "https://www.smzdm.com/jingxuan/",
    "24小时最热": "https://www.smzdm.com/jingxuan/?tab=hour_rank&sub_tab=hot24",
    "12小时最热": "https://www.smzdm.com/jingxuan/?tab=hour_rank&sub_tab=hot12",
    "绝对值": "https://www.smzdm.com/jingxuan/?sub_tab=104979",
    "历史低价": "https://www.smzdm.com/jingxuan/?sub_tab=14995",
    "热评好价": "https://www.smzdm.com/jingxuan/?sub_tab=reping_haojia",
}
# 类别别名，方便模型/用户用不同叫法命中
CATEGORY_ALIASES = {
    "好价": "好价首页", "首页": "好价首页", "default": "好价首页",
    "24h": "24小时最热", "hot24": "24小时最热", "24小时热门": "24小时最热",
    "12h": "12小时最热", "hot12": "12小时最热", "12小时热门": "12小时最热",
    "绝对值首页": "绝对值", "juezhi": "绝对值",
    "历史低价首页": "历史低价", "lishidijia": "历史低价",
    "热评": "热评好价", "热评好价首页": "热评好价",
}

# 浏览器身份 Cookie。站点对请求身份有校验，失效时从浏览器开发者工具
# 复制一份新的 Cookie，填入环境变量 SMZDM_COOKIE（或更新下方默认值）。
DEFAULT_COOKIE = (
    "r_sort_type=score; __ckguid=Can3wKYbCV9lx8A7qgOrlQ6; "
    "device_id=213070643317852478996480501ec013ae9ce682f9e9a6403e6d669562; "
    "homepage_sug=a; index_feed_column_type=old; "
    "Hm_lvt_9b7ac3d38f30fe89ff0b8a0546904e58=1794806246; "
    "ss_ab=ss61; ssmx_ab=mxss66; follow_feed_sort=recommend; upgrade_guide=1; "
    "s_his=%E5%90%B8%E9%A1%B6%E7%81%AF%2C%E5%8D%8E%E4%B8%BAnova16ultra%2C%E5%8D%8E%E4%B8%BA%E6%89%8B%E7%8E%AF11%E8%BF%98%E6%98%AF%E5%B0%8F%E7%B1%B3%E6%89%8B%E7%8E%AF10%E5%A5%BD%2C%E5%90%B8%E9%A1%B6%E7%81%AF%20%E5%85%A8%E5%85%89%E8%B0%B1%2C%E5%8D%8E%E4%B8%BAnova15ultra; "
    "sensorsdata2015jssdkcross=%7B%22distinct_id%22%3A%221979c0c12541217-0f8e4ade5bb97d-7e433c49-2073600-1979c0c12552e18%22%2C%22first_id%22%3A%22%22%2C%22props%22%3A%7B%22%24latest_traffic_source_type%22%3A%22%E7%9B%B4%E6%8E%A5%E6%B5%81%E9%87%8F%22%2C%22%24latest_search_keyword%22%3A%22%E6%9C%AA%E5%8F%96%E5%88%B0%E5%80%BC_%E7%9B%B4%E6%8E%A5%E6%89%93%E5%BC%80%22%2C%22%24latest_referrer%22%3A%22%22%2C%22%24latest_landing_page%22%3A%22https%3A%2F%2Fsearch.smzdm.com%2F%3Fs%3D%E5%8D%8E%E4%B8%BAnova15ultra%26channel_id%3Dhaojia%26v%3Db%26mx_v%3Db%22%7D%2C%22identities%22%3A%22eyIkaWRlbnRpdHlfY29va2llX2lkIjoiMTk3OWMwYzEyNTQxMjE3LTBmOGU0YWRlNWJiOTdkLTdlNDMzYzQ5LTIwNzM2MDAtMTk3OWMwYzEyNTUyZTE4In0%3D%22%2C%22history_login_id%22%3A%7B%22name%22%3A%22%22%2C%22value%22%3A%22%22%7D%2C%22%24device_id%22%3A%221979c0c12541217-0f8e4ade5bb97d-7e433c49-2073600-1979c0c12552e18%22%7D; "
    "w_tsfp=ltvuV0MF2utBvS0Q4K3slE2nETojdDA4h0wpEaR0f5thQLErU5mM1oN6ucvxN3fb4sxnvd7DsZoyJTLYCJI3dwNCRp+Xc4hAiFvBx9JzjdpAUhJgRJzbWFFKcbgnvWJGfnhCNxS00jA8eIUd379yilkMsyN1zap3TO14fstJ019E6KDQmI5uDW3HlFWQRzaLbjcMcuqPr6g18L5a5Tbf4VvzLgp0ArgR1EeW3S4fWy135ULuJ+oPMkiscZioSqA="
)
SMZDM_COOKIE = os.getenv("SMZDM_COOKIE", DEFAULT_COOKIE).strip()

# 请求身份需与 Cookie 保持一致
DEFAULT_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/152.0.0.0 Safari/537.36 Edg/152.0.0.0"
)
SMZDM_UA = os.getenv("SMZDM_UA", DEFAULT_UA).strip()

try:
    SMZDM_TIMEOUT = float(os.getenv("SMZDM_TIMEOUT", "20") or 20)
except ValueError:
    SMZDM_TIMEOUT = 20.0


def _request_headers():
    """构造与浏览器身份匹配的请求头。"""
    return {
        "accept": (
            "text/html,application/xhtml+xml,application/xml;q=0.9,"
            "image/avif,image/webp,image/apng,*/*;q=0.8,"
            "application/signed-exchange;v=b3;q=0.7"
        ),
        "accept-language": "zh-CN,zh;q=0.9,en-US;q=0.8,en;q=0.7",
        "cache-control": "no-cache",
        "cookie": SMZDM_COOKIE,
        "dnt": "1",
        "pragma": "no-cache",
        "priority": "u=0, i",
        "sec-ch-ua": '"Chromium";v="152", "Not?A_Brand";v="24", "Microsoft Edge";v="152"',
        "sec-ch-ua-mobile": "?0",
        "sec-ch-ua-platform": '"macOS"',
        "sec-fetch-dest": "document",
        "sec-fetch-mode": "navigate",
        "sec-fetch-site": "same-origin",
        "sec-fetch-user": "?1",
        "upgrade-insecure-requests": "1",
        "user-agent": SMZDM_UA,
        "referer": "https://www.smzdm.com/jingxuan/",
    }


def _looks_like_captcha(html):
    """结果页是否为人机验证页。"""
    if not html:
        return False
    head = html[:6000]
    markers = ("TCaptcha", "t-captcha", "WafCaptcha", "probe.js", "captcha.show", "seqid")
    return any(m in head for m in markers)


def _first_text(soup, selectors):
    """按选择器列表依次取首个非空文本。"""
    for sel in selectors:
        el = soup.select_one(sel)
        if el:
            text = el.get("title") or el.get_text(" ", strip=True)
            if text:
                return text.strip()
    return ""


def _extract_deals(html, limit, summary_len):
    """解析搜索结果页的商品卡片，返回字典列表。

    兼容 smzdm 的多种卡片模板：横版优惠卡（feed-horizontal-card）、
    运营位卡（feed-operate-item）、以及常见的 search/feed-row 卡片。
    """
    soup = BeautifulSoup(html, "html.parser")
    deals = []

    card_selectors = (
        "article[class*=feed-horizontal-card], "
        "article.feed-operate-item, "
        "li[class*=feed-row], "
        "[class*=search-result-list] li, "
        "[class*=feed-block]"
    )
    cards = soup.select(card_selectors)
    seen_card = set()
    unique_cards = []
    for c in cards:
        key = id(c)
        if key in seen_card:
            continue
        seen_card.add(key)
        unique_cards.append(c)
    cards = unique_cards

    for card in cards:
        title_el = card.select_one(
            ".feed-horizontal-card__title-link, "
            ".feed-operate-item__link, "
            "h3 a, h2 a, a[class*=title], .feed-block-title a"
        )
        if not title_el:
            continue
        title = _first_text(card, [
            ".feed-horizontal-card__title-link",
            ".feed-operate-item__title",
            "h3", "h2",
        ]) or title_el.get_text(" ", strip=True)
        url = (title_el.get("href") or "").strip()
        if not title or not url:
            continue
        if url.startswith("//"):
            url = "https:" + url
        elif url.startswith("/"):
            url = "https://www.smzdm.com" + url

        price_main = card.select_one(
            ".feed-deal-price__main, .feed-operate-item__price-main, "
            "[class*=price-main], [class*=price__main]"
        )
        price = ""
        if price_main:
            coin = price_main.select_one("[class*=coin]")
            integer = price_main.select_one("[class*=integer]")
            decimal = price_main.select_one("[class*=decimal]")
            num = ""
            if integer:
                num += integer.get_text(strip=True)
            if decimal:
                num += decimal.get_text(strip=True)
            price = ((coin.get_text(strip=True) if coin else "¥") + num) if num else price_main.get_text(" ", strip=True)
        if not price:
            price = _first_text(card, [
                ".feed-operate-item__price", "[class*=price]",
            ])

        original = _first_text(card, [
            ".feed-deal-price__original", "[class*=price__original]", "[class*=original]",
        ])

        platform = _first_text(card, [
            ".feed-horizontal-deal-card__mall", "[class*=deal-card__mall]",
            "[class*=mall]", "[class*=merchant]",
        ])

        pubtime = _first_text(card, [
            ".feed-horizontal-card__time", "[class*=card__time]",
            "[class*=publish-time]", "[class*=time]",
        ])

        summary = _first_text(card, [
            ".feed-horizontal-card__summary", "[class*=card__summary]",
            "[class*=summary]", "[class*=descripe]",
        ])
        if len(summary) > summary_len:
            summary = summary[:summary_len] + "..."

        # 值率与投票人数提示：列表卡片给出百分比与一句提示文案（无独立人数）
        vote_rate = ""
        vote_label = ""
        vote_el = card.select_one("button[class*=feed-vote__trigger], [class*=feed-vote__trigger]")
        if vote_el:
            vote_label = vote_el.get("aria-label") or ""
            rate_el = vote_el.select_one("[class*=feed-vote__rate]")
            if rate_el:
                vote_rate = rate_el.get_text(strip=True)
            if not vote_rate:
                m = re.search(r"值率\s*([^，,]+)", vote_label)
                if m:
                    vote_rate = m.group(1).strip()

        # 图片链接：卡片主图
        image = ""
        img_el = card.select_one(".feed-card-image__img, [class*=card-image] img, img[class*=image]")
        if img_el:
            image = (img_el.get("src") or img_el.get("data-src") or "").strip()

        # 收藏数：收藏按钮的 stat-value 或 aria-label（如"收藏，2人收藏"）
        favorites = ""
        fav_el = card.select_one(
            "button[aria-label*=收藏] [class*=stat-value], "
            "[aria-label*=收藏] [class*=stat-value]"
        )
        if fav_el:
            favorites = fav_el.get_text(strip=True)
        if not favorites:
            fav_btn = card.select_one("[aria-label*=收藏]")
            if fav_btn:
                m = re.search(r"(\d+)\s*人收藏", fav_btn.get("aria-label") or "")
                if m:
                    favorites = m.group(1)

        # 评论数：评论链接的 stat-value
        comments = ""
        cmt_el = card.select_one('a[href*="#comments"] [class*=stat-value]')
        if cmt_el:
            comments = cmt_el.get_text(strip=True)
        if not comments:
            cmt_link = card.select_one('a[href*="#comments"]')
            if cmt_link:
                m = re.search(r"(\d+)", cmt_link.get("aria-label") or "")
                if m:
                    comments = m.group(1)

        deal = {
            "title": title,
            "url": url,
            "price": price,
            "original_price": original,
            "platform": platform,
            "publish_time": pubtime,
            "summary": summary,
            "image": image,
            "vote_rate": vote_rate,
            "value_vote": vote_label,
            "favorites": favorites,
            "comments": comments,
        }
        deals.append(deal)
        if len(deals) >= limit:
            break
    return deals


def _build_price_filter(min_price, max_price):
    """根据最低/最高价构造站点的 price_option 过滤片段。

    站点格式：price_option:min-max（双边）、min-（仅最低）、-max（仅最高）。
    """
    def fmt(v):
        # 整数不带小数点，避免 URL 里出现无意义的 .0
        if v is None:
            return ""
        return str(int(v)) if float(v).is_integer() else str(v)

    lo, hi = fmt(min_price), fmt(max_price)
    if lo and hi:
        return f"price_option:{lo}-{hi}"
    if lo:
        return f"price_option:{lo}-"
    if hi:
        return f"price_option:-{hi}"
    return ""


def resolve_category(category):
    """把用户传入的分类名解析为标准分类名；未知返回 None。"""
    if not category:
        return None
    key = str(category).strip()
    if key in CATEGORY_URLS:
        return key
    return CATEGORY_ALIASES.get(key.lower())


def search_deals(query=None, min_price=None, max_price=None, category=None):
    """查询什么值得买优惠，返回结构化结果（JSON 字符串）。

    两种模式：
    1) 搜索模式（默认）：传 query，按关键词搜索历史优惠；可用价格区间过滤。
    2) 榜单模式：传 category 指定榜单分类，不需要 query，返回该榜单热门推荐。

    携带浏览器身份请求并解析商品卡片；身份失效时给出明确提示。
    """
    # ---- 榜单模式 ----
    cat = resolve_category(category)
    if cat:
        target = CATEGORY_URLS[cat]
        label = f"榜单:{cat}"
    else:
        # category 传了但无法识别：明确报错，避免静默落到搜索模式
        if category and str(category).strip():
            return json.dumps({
                "error": "未知分类",
                "valid_categories": list(CATEGORY_URLS.keys()),
            }, ensure_ascii=False)
        # ---- 搜索模式 ----
        query = (query or "").strip()
        if not query:
            return json.dumps({
                "error": "搜索词不能为空；若要查榜单请传 category",
                "valid_categories": list(CATEGORY_URLS.keys()),
            }, ensure_ascii=False)

        # 价格参数校验
        try:
            min_price = float(min_price) if min_price not in (None, "") else None
            max_price = float(max_price) if max_price not in (None, "") else None
        except (ValueError, TypeError):
            return json.dumps({"error": "价格参数必须是数字"}, ensure_ascii=False)
        if (min_price is not None and min_price < 0) or (max_price is not None and max_price < 0):
            return json.dumps({"error": "价格不能为负数"}, ensure_ascii=False)
        if min_price is not None and max_price is not None and min_price > max_price:
            return json.dumps({"error": "最低价不能大于最高价"}, ensure_ascii=False)

        target = SMZDM_SEARCH_URL.replace("{query}", quote(query))
        # 附加价格过滤（filters=price_option:min-max），与站点原生参数一致
        price_filter = _build_price_filter(min_price, max_price)
        if price_filter:
            sep = "&" if "?" in target else "?"
            target = f"{target}{sep}filters={price_filter}"
        label = query

    try:
        response = requests.get(
            target, headers=_request_headers(), timeout=SMZDM_TIMEOUT
        )
    except Exception as e:
        logger.warning("smzdm 请求失败: %s", e)
        return json.dumps({
            "query": label,
            "count": 0,
            "results": [],
            "note": f"请求什么值得买失败：{e}",
        }, ensure_ascii=False)

    html = response.text
    if _looks_like_captcha(html):
        return json.dumps({
            "query": label,
            "count": 0,
            "results": [],
            "note": "什么值得买要求人机验证，当前身份已失效。请在浏览器开发者工具中复制最新的 "
                    "Cookie，通过环境变量 SMZDM_COOKIE 更新后重试。",
        }, ensure_ascii=False)
    if response.status_code != 200 or not html:
        return json.dumps({
            "query": label,
            "count": 0,
            "results": [],
            "note": f"页面返回异常（HTTP {response.status_code}）。",
        }, ensure_ascii=False)

    deals = _extract_deals(html, SMZDM_RESULT_COUNT, SMZDM_SUMMARY_LEN)
    if not deals:
        return json.dumps({
            "query": label,
            "count": 0,
            "results": [],
            "note": "页面已打开但未解析到商品卡片，可能是页面结构变化。",
        }, ensure_ascii=False)

    for i, d in enumerate(deals, 1):
        d["index"] = i
    result = {
        "query": label,
        "count": len(deals),
        "source": "smzdm",
    }
    if cat:
        result["category"] = cat
    elif min_price is not None or max_price is not None:
        result["price_range"] = {
            "min": min_price,
            "max": max_price,
        }
    result["results"] = deals
    return json.dumps(result, ensure_ascii=False)
