import os
import asyncio
from typing import Optional

from fastmcp import FastMCP
from mcp.types import TextContent

from mcp_tools import time_tools
from mcp_tools import web_search_tools
from mcp_tools import smzdm_tools


def _build_auth():
    """可选鉴权：设置 MCP_AUTH_TOKEN 后启用 Bearer Token 校验。"""
    token = os.getenv("MCP_AUTH_TOKEN")
    if not token:
        return None
    from fastmcp.server.auth import StaticTokenVerifier

    return StaticTokenVerifier(tokens={token: {"client_id": "mcp-client"}})


# 创建主 MCP 服务器实例
mcp = FastMCP("MD的工具箱", auth=_build_auth())


# === 注册时间工具 ===
@mcp.tool()
def get_current_time() -> TextContent:
    """获取当前时间格式化后的的日期时间字符串，格式：yyyy年MM月dd日 HH点mm分ss秒 星期，农历"""
    try:
        info = time_tools.get_complete_calendar_info()
        return TextContent(type="text", text=f"今天日期信息为: {info['complete_display']}")
    except Exception as e:
        return TextContent(type="text", text=f"工具执行错误: {str(e)}")


@mcp.tool()
async def web_search(query: str) -> TextContent:
    """搜索互联网，获取实时/最新信息，返回候选网页的标题、链接和简短摘要。

    工作流程：本工具只做"发现"——返回的是简短摘要，不足以回答细节问题。
    请从结果中挑选最相关的链接，再调用 fetch_url(url) 读取完整正文后作答。
    不要仅凭摘要下结论。

    何时使用：查询新闻、价格、天气、赛事等时效信息；寻找某个主题的网页；
    不确定事实时先搜索核实。

    如何组织 query（很重要，直接影响结果质量）：
    - 用简洁的关键词或短语，不要用完整句子或口语化提问。
      好："2026 新能源汽车 销量 排名"；差："帮我查一下今年新能源汽车卖得怎么样"
    - 多个关键词用空格分隔，越具体的限定词越靠前；先核心主体，后时间/地点/属性。
    - 需要限定来源时加 site:域名，如 "site:gov.cn 人工智能 政策"。
    - 专有名词、型号、人名给全名；必要时加英文别名以提高召回。
    - 中文查询：地点/机构用当地完整名称而非上级行政区简称，并用多个具体名词
      组合（而非抽象诉求 + 年份）。好："松江泗泾镇 龙湖 商业项目 建设"；
      差："上海 泗泾 龙湖天街 施工进展 2026"（易只匹配首个词"上海"返回百科泛页）。
    - 结果太宽泛就加限定词（年份、地区、品牌、版本号）收窄；
      若结果只匹配了查询中的第一个词、其余词被忽略，改用更完整的具体名词组合重试。
      结果太少就删掉部分限定词或换同义词重试。
    - 一次搜索通常不够，可围绕同一问题用不同措辞多搜几次再综合。

    参数:
        query: 搜索关键词，按上述方法组织。
    """
    try:
        # 放到线程池执行，避免同步实现阻塞事件循环：模型并发调用多个 web_search
        # 时，FastMCP 默认会把同步工具串行化，改用 to_thread 让它们真正并行。
        info = await asyncio.to_thread(web_search_tools.search, query)
        return TextContent(type="text", text=info)
    except Exception as e:
        return TextContent(type="text", text=f"工具执行错误: {str(e)}")


@mcp.tool()
async def fetch_url(url: str) -> TextContent:
    """读取单个网页的正文，用于深入了解某个具体页面。

    web_search 返回摘要后，用本工具抓取选定链接的正文再作答。也可直接读取
    用户给出的链接。仅支持公网 http/https 地址，出于安全会拒绝内网、本机、
    云元数据地址及 file:// 等协议。正文过长会被截断（长度由服务端配置）。

    参数:
        url: 要读取的完整网页地址，须以 http:// 或 https:// 开头。
    """
    try:
        target = (url or "").strip()
        if not target:
            return TextContent(type="text", text="参数错误: url 不能为空")
        if not target.lower().startswith(("http://", "https://")):
            return TextContent(type="text", text="参数错误: url 必须以 http:// 或 https:// 开头")
        result = await asyncio.to_thread(web_search_tools.fetch_web_content, target)
        if not result.text:
            reason = web_search_tools.describe_fetch_error(result.error)
            return TextContent(type="text", text=f"抓取失败：{reason} 网址: {target}")
        # 避免用 [url] 方括号：部分客户端（如 CherryStudio）以 Markdown 渲染
        # 工具返回，[...] 会被误当成链接/图片语法，导致正文被错误吞掉。
        return TextContent(type="text", text=f"网页地址: {target}\n正文内容:\n{result.text}")
    except Exception as e:
        return TextContent(type="text", text=f"工具执行错误: {str(e)}")


@mcp.tool()
async def smzdm_deals(query: str = None, min_price: Optional[float] = None,
                max_price: Optional[float] = None, category: str = None) -> TextContent:
    """查询什么值得买（smzdm）的历史优惠/好价与热门榜单。

    两种模式：传 query 按关键词搜索历史优惠；传 category 查询热门榜单。
    返回结构化 JSON，每条结果字段：title(标题)、url(详情链接)、image(图片链接)、
    price(现价)、original_price(原价)、platform(优惠平台)、publish_time(发布时间)、
    vote_rate(值率)、value_vote(值/不值人数提示)、favorites(收藏数)、comments(评论数)、
    summary(优惠概览)。

    【展示要求】向用户呈现时必须用 Markdown 友好排版，不要原样输出 JSON：
      - 每条结果用带序号的小标题，标题文字做成可点击链接：`### 1. [标题](url)`
      - 标题下用 Markdown 显示图片，让图能直接看到：`![商品图](image)`
      - 紧跟一行整齐列出关键字段，例如：
        `**¥现价**（~~原价~~）｜平台｜发布于 时间｜值率｜评论数｜收藏数`
      - 再用引用块给出概览：`> 概览内容`
      - 多条结果之间用分隔线 `---` 分隔
    务必让链接可点击、图片可显示，标题、价格、值率、发布时间、评论数等一目了然。

    参数:
        query: 搜索词，用于按关键词查询历史优惠/好价（如"戴森吹风机"）。榜单模式下可省略。
        min_price: 可选，最低价格；只传它表示价格不低于该值。
        max_price: 可选，最高价格；只传它表示价格不高于该值。两者同时传表示价格区间。
        category: 可选，榜单分类。传了就返回该榜单热门推荐（无需 query）。可选值：
            好价首页、24小时最热、12小时最热、绝对值、历史低价、热评好价。
    """
    try:
        info = await asyncio.to_thread(
            smzdm_tools.search_deals, query, min_price, max_price, category)
        return TextContent(type="text", text=info)
    except Exception as e:
        return TextContent(type="text", text=f"工具执行错误: {str(e)}")


if __name__ == "__main__":
    # 监听地址/端口可通过环境变量覆盖，默认 0.0.0.0:8000（容器部署需要）
    host = os.getenv("MCP_HOST", "0.0.0.0")
    port = int(os.getenv("MCP_PORT", "8000"))

    # 传输方式可通过 MCP_TRANSPORT 切换：stdio / http / sse
    transport = os.getenv("MCP_TRANSPORT", "http")
    if transport == "http" or transport == "sse":
        mcp.run(transport=transport, host=host, port=port)
    else:
        mcp.run(transport=transport)
