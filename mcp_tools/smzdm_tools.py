"""什么值得买（smzdm）历史优惠搜索。

思路与 web_search 的浏览器路一致：模拟真实用户打开精选首页，在搜索框输入关键词并
触发搜索，再解析结果页的商品卡片。这样比直接拼搜索链接更接近真实浏览行为。

返回字段：标题、链接、现价、原价、优惠平台/商城、发布时间、概览、值率等。
若站点对当前出口返回人机验证页，会给出明确提示而不是空结果。
"""

import json
import logging
import os

from bs4 import BeautifulSoup

from . import web_search_tools as wst

logger = logging.getLogger(__name__)

# 起始页与交互配置（可通过环境变量覆盖，便于站点改版时快速适配）
SMZDM_HOME = os.getenv("SMZDM_HOME", "https://www.smzdm.com/jingxuan/")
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

# 交互配置：打开首页 -> 在搜索框输入 -> 点击搜索按钮（会打开新标签页承载结果）
INTERACT_CFG = {
    "input_selector": ".header-search__input",
    "submit_selector": ".header-search__btn",
    "submit": "click",
    "new_tab": True,
    "wait_ms": 2500,
}
# 站点改版后输入框/按钮选择器可通过环境变量覆盖（逗号分隔多个候选）
_input_env = os.getenv("SMZDM_INPUT_SELECTOR", "").strip()
if _input_env:
    INTERACT_CFG["input_selector"] = _input_env
_submit_env = os.getenv("SMZDM_SUBMIT_SELECTOR", "").strip()
if _submit_env:
    INTERACT_CFG["submit_selector"] = _submit_env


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

    # 卡片容器：多种模板的并集，后续按最针对性的选择器取字段（取不到就跳过该条）
    card_selectors = (
        "article[class*=feed-horizontal-card], "
        "article.feed-operate-item, "
        "li[class*=feed-row], "
        "[class*=search-result-list] li, "
        "[class*=feed-block]"
    )
    cards = soup.select(card_selectors)
    # 去重（并集选择器通常已去重，这里按对象 id 再兜底一次）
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
        # 标题与详情链接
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

        # 现价：优先横版卡的 main（拼接整数+小数），否则普通卡片 price-main
        price_main = card.select_one(
            ".feed-deal-price__main, .feed-operate-item__price-main, "
            "[class*=price-main], [class*=price__main]"
        )
        price = ""
        if price_main:
            coin = price_main.select_one("[class*=coin]")
            integer = price_main.select_one("[class*=integer]")
            decimal = price_main.select_one("[class*=decimal]")
            num = (integer.get_text(strip=True) if integer else "") + (decimal.get_text(strip=True) if decimal else "")
            if num:
                price = (coin.get_text(strip=True) if coin else "¥") + num
            else:
                price = price_main.get_text(" ", strip=True)
        if not price:
            price = _first_text(card, [".feed-operate-item__price", "[class*=price]"])

        # 原价
        original = _first_text(card, [".feed-deal-price__original", "[class*=price__original]", "[class*=original]"])

        # 优惠平台/商城
        platform = _first_text(card, [
            ".feed-horizontal-deal-card__mall", "[class*=deal-card__mall]",
            "[class*=mall]", "[class*=merchant]",
        ])

        # 发布时间
        pubtime = _first_text(card, [
            ".feed-horizontal-card__time", "[class*=card__time]",
            "[class*=publish-time]", "[class*=time]",
        ])

        # 概览：优先 title 属性（全文），再退 text
        summary = _first_text(card, [
            ".feed-horizontal-card__summary", "[class*=card__summary]",
            "[class*=summary]", "[class*=descripe]",
        ])
        if len(summary) > summary_len:
            summary = summary[:summary_len] + "..."

        # 值率（可选）
        vote = ""
        vote_el = card.select_one("[class*=feed-vote__trigger]")
        if vote_el:
            vote = vote_el.get("aria-label") or ""

        deal = {
            "title": title,
            "url": url,
            "price": price,
            "original_price": original,
            "platform": platform,
            "publish_time": pubtime,
            "summary": summary,
        }
        if vote:
            deal["votes"] = vote
        deals.append(deal)
        if len(deals) >= limit:
            break
    return deals


def search_deals(query):
    """搜索什么值得买历史优惠，返回结构化结果（JSON 字符串）。

    流程：打开精选首页 -> 搜索框输入 query -> 点击搜索按钮（新标签页）-> 解析商品卡片。
    若返回人机验证页或无法取得结果，给出明确的中文提示。
    """
    query = (query or "").strip()
    if not query:
        return json.dumps({"error": "搜索词不能为空"}, ensure_ascii=False)

    if not wst.HAS_PLAYWRIGHT:
        return json.dumps({"error": "浏览器组件不可用，无法执行交互式搜索"}, ensure_ascii=False)

    html = wst.interactive_search_html(
        SMZDM_HOME, query, INTERACT_CFG, timeout=wst.BROWSER_TIMEOUT
    )
    if _looks_like_captcha(html):
        return json.dumps({
            "query": query,
            "count": 0,
            "results": [],
            "note": "什么值得买对当前出口返回了人机验证页，本轮未能取得搜索结果。请稍后重试，"
                    "或在网络环境允许的机器上部署本服务。",
        }, ensure_ascii=False)
    if not html:
        return json.dumps({
            "query": query,
            "count": 0,
            "results": [],
            "note": "未能打开什么值得买搜索结果页（超时或页面结构变化）。",
        }, ensure_ascii=False)

    deals = _extract_deals(html, SMZDM_RESULT_COUNT, SMZDM_SUMMARY_LEN)
    if not deals:
        return json.dumps({
            "query": query,
            "count": 0,
            "results": [],
            "note": "搜索页已打开但未解析到商品卡片，可能是页面结构变化或该词无结果。",
        }, ensure_ascii=False)

    for i, d in enumerate(deals, 1):
        d["index"] = i
    return json.dumps({
        "query": query,
        "count": len(deals),
        "source": "smzdm",
        "results": deals,
    }, ensure_ascii=False)
