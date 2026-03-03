"""
guba.eastmoney.com 股吧评论爬虫（两层架构）

Layer 1: 帖子列表 API（CDN，无需认证）
  → 收集 post_id 列表

Layer 2a: 帖子正文（HTML 页面内嵌 post_article.post_content）
  → 楼主发言正文

Layer 2b: 回复列表 API（通过 getData 代理，需要设备指纹 cookie）
  → 所有回复评论（翻页直到取完）

设备指纹流程：
  POST anonflow2.eastmoney.com/webreport → 获取 gvi/nid → 设为 gviem/nid18 cookie
  之后 getData 代理才会正确路由到回复 API
"""

import asyncio
import json
import logging
import math
import os
import random
import re
import time
from datetime import datetime
from urllib.parse import urlencode

import pandas as pd
import requests
from tqdm import tqdm

logger = logging.getLogger(__name__)

# ── 时间范围（由 scrape() 在运行时更新，默认 2020-2025）────────────────────────
START_DATE = datetime(2020, 1, 1)
END_DATE   = datetime(2025, 12, 31, 23, 59, 59)


def _set_date_range(from_year: int, to_year: int) -> None:
    """更新全局时间范围（在 scrape() 入口处调用）。"""
    global START_DATE, END_DATE
    START_DATE = datetime(from_year, 1, 1)
    END_DATE   = datetime(to_year, 12, 31, 23, 59, 59)


def build_stem(
    stock_code: str,
    mode: str,
    from_year: int,
    to_year: int,
    n_pages: int | None = None,
    max_article_pages: int | None = None,
) -> str:
    """
    根据爬取参数生成文件名标识符（不含前缀和扩展名）。

    示例：
      year mode 2020-2025          → 600519_year2020-2025
      year mode 2025-2025 max 5页  → 600519_year2025-2025_max5
      pages mode 10页              → 600519_pages10
      pages mode 10页 yr2024-2026  → 600519_pages10_yr2024-2026
    """
    if mode == "pages":
        stem = f"{stock_code}_pages{n_pages}"
        if from_year != 2020 or to_year != 2025:
            stem += f"_yr{from_year}-{to_year}"
    else:
        stem = f"{stock_code}_year{from_year}-{to_year}"
        if max_article_pages is not None:
            stem += f"_max{max_article_pages}"
    return stem

# ── Layer 1 常量（帖子列表 CDN）──────────────────────────────────────────────
CDN_LIST_URL = "https://gbcdn.dfcfw.com/gbapi/webarticlelist_api_Article_Articlelist.js"
LIST_PAGE_SIZE = 100
MAX_API_PAGE   = 9300

# ── Layer 2 常量（回复列表代理）──────────────────────────────────────────────
GATEWAY_URL    = "https://guba.eastmoney.com/api/getData"
REPLY_PATH     = "reply/api/Reply/ArticleNewReplyList"
REPLY_PAGE_SIZE = 30

# ── 设备指纹注册 ──────────────────────────────────────────────────────────────
WEBREPORT_URL = "https://anonflow2.eastmoney.com/backend/api/webreport"

# ── 通用请求头 ─────────────────────────────────────────────────────────────────
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/120.0.0.0 Safari/537.36"
)

LIST_HEADERS = {
    "User-Agent": UA,
    "Accept": "*/*",
    "Accept-Language": "zh-CN,zh;q=0.9",
    "Referer": "https://guba.eastmoney.com/",
}

HTML_HEADERS = {
    "User-Agent": UA,
    "Accept": "text/html,application/xhtml+xml,*/*",
    "Accept-Language": "zh-CN,zh;q=0.9",
    "Referer": "https://guba.eastmoney.com/",
}


# ══════════════════════════════════════════════════════════════════════════════
# Layer 1：帖子列表
# ══════════════════════════════════════════════════════════════════════════════

def _fetch_raw(stock_code: str, page: int, timeout: int = 20) -> dict | None:
    """请求帖子列表 CDN，返回解析后的 JSON。"""
    url = f"{CDN_LIST_URL}?ps={LIST_PAGE_SIZE}&p={page}&code={stock_code}"
    try:
        resp = requests.get(url, headers=LIST_HEADERS, timeout=timeout)
        resp.raise_for_status()
        m = re.search(r"var \w+=(\{.+\})", resp.text, re.DOTALL)
        if not m:
            logger.warning("第 %d 页未找到 JS 变量", page)
            return None
        return json.loads(m.group(1))
    except requests.RequestException as exc:
        logger.error("帖子列表请求失败 (page=%d): %s", page, exc)
        return None
    except json.JSONDecodeError as exc:
        logger.error("帖子列表 JSON 解析失败 (page=%d): %s", page, exc)
        return None


def _page_time_range(data: dict) -> tuple[datetime | None, datetime | None]:
    """返回本页帖子的 (最新时间, 最早时间)。"""
    times = []
    for item in data.get("re", []):
        t = item.get("post_publish_time", "")
        try:
            times.append(datetime.strptime(t, "%Y-%m-%d %H:%M:%S"))
        except ValueError:
            pass
    if not times:
        return None, None
    return max(times), min(times)


def find_start_page(stock_code: str) -> int:
    """
    二分搜索找到第一个 "帖子时间 <= END_DATE" 的页码。
    帖子按时间倒序排列（页码越大 = 帖子越旧）。
    """
    logger.info("二分搜索：定位 %s 所在页...", END_DATE.date())
    lo, hi = 1, MAX_API_PAGE

    while lo < hi:
        mid = (lo + hi) // 2
        data = _fetch_raw(stock_code, mid)
        if not data:
            hi = mid
            continue

        newest, _ = _page_time_range(data)
        if newest is None:
            hi = mid
            continue

        if newest > END_DATE:
            lo = mid + 1
        else:
            hi = mid

        logger.debug("  page=%d newest=%s → lo=%d hi=%d", mid, newest, lo, hi)
        time.sleep(0.3)

    logger.info("起始页定位完成：page=%d", lo)
    return lo


def _extract_post_ids(data: dict) -> tuple[list[str], bool]:
    """
    从帖子列表 JSON 里提取在 START_DATE..END_DATE 范围内的 post_id。
    返回 (post_ids, any_before_start)。
    """
    post_ids = []
    any_before_start = False

    for item in data.get("re", []):
        raw_time = item.get("post_publish_time", "")
        try:
            post_time = datetime.strptime(raw_time, "%Y-%m-%d %H:%M:%S")
        except ValueError:
            continue

        if post_time < START_DATE:
            any_before_start = True
            continue
        if post_time > END_DATE:
            continue

        post_id = str(item.get("post_id", "")).strip()
        if post_id:
            post_ids.append(post_id)

    return post_ids, any_before_start


def collect_post_ids(
    stock_code: str,
    max_article_pages: int | None = None,
    delay: tuple[float, float] = (0.5, 1.0),
) -> list[str]:
    """
    Layer 1：从帖子列表收集 post_id，返回去重后的列表。
    """
    start_page = find_start_page(stock_code)
    all_ids: list[str] = []
    page = start_page
    pages_scraped = 0
    consecutive_early = 0

    logger.info("从第 %d 页开始收集帖子 ID...", start_page)

    with tqdm(desc=f"帖子列表 {stock_code}", unit="页",
              total=max_article_pages) as pbar:
        while True:
            if max_article_pages is not None and pages_scraped >= max_article_pages:
                logger.info("已收集 %d 页帖子列表（达到限制），停止。", pages_scraped)
                break
            if page > MAX_API_PAGE:
                logger.info("已超过最大页数，停止。")
                break

            data = _fetch_raw(stock_code, page)
            if data is None:
                page += 1
                pages_scraped += 1
                continue

            items = data.get("re", [])
            if not items:
                logger.info("第 %d 页为空（API末尾），停止。", page)
                break

            ids, any_before = _extract_post_ids(data)
            all_ids.extend(ids)
            pages_scraped += 1

            _, oldest = _page_time_range(data)
            pbar.set_postfix(
                列表页=page,
                已收帖=len(all_ids),
                最旧=oldest.strftime("%Y-%m") if oldest else "?",
            )
            pbar.update(1)

            if any_before:
                consecutive_early += 1
                if consecutive_early >= 3:
                    logger.info("连续 3 页有早于 %s 帖子，停止。", START_DATE.date())
                    break
            else:
                consecutive_early = 0

            page += 1
            time.sleep(random.uniform(*delay))

    # 去重（保持顺序）
    seen = set()
    unique_ids = []
    for pid in all_ids:
        if pid not in seen:
            seen.add(pid)
            unique_ids.append(pid)

    logger.info("Layer 1 完成：共 %d 个帖子 ID", len(unique_ids))
    return unique_ids


def collect_post_ids_by_pages(
    stock_code: str,
    n_pages: int,
    delay: tuple[float, float] = (0.5, 1.0),
) -> list[str]:
    """
    页数模式 Layer 1：从第 1 页开始顺序抓取 n_pages 页帖子列表。
    不使用二分搜索，直接从最新帖子开始。
    仍按 START_DATE..END_DATE 过滤 post_id。
    """
    all_ids: list[str] = []
    logger.info("页数模式：从第 1 页开始抓取前 %d 页...", n_pages)

    with tqdm(range(1, n_pages + 1), desc=f"帖子列表 {stock_code}",
              unit="页", total=n_pages) as pbar:
        for page in pbar:
            data = _fetch_raw(stock_code, page)
            if data is None:
                time.sleep(random.uniform(*delay))
                continue

            items = data.get("re", [])
            if not items:
                logger.info("第 %d 页为空，停止。", page)
                break

            ids, _ = _extract_post_ids(data)
            all_ids.extend(ids)

            _, oldest = _page_time_range(data)
            pbar.set_postfix(
                列表页=page,
                已收帖=len(all_ids),
                最旧=oldest.strftime("%Y-%m") if oldest else "?",
            )

            time.sleep(random.uniform(*delay))

    # 去重（保持顺序）
    seen = set()
    unique_ids = []
    for pid in all_ids:
        if pid not in seen:
            seen.add(pid)
            unique_ids.append(pid)

    logger.info("Layer 1 完成（页数模式）：共 %d 个帖子 ID", len(unique_ids))
    return unique_ids


# ══════════════════════════════════════════════════════════════════════════════
# Layer 2a：楼主正文
# ══════════════════════════════════════════════════════════════════════════════

def _strip_html(html_text: str) -> str:
    """去除 HTML 标签并解码 HTML 实体，返回纯文本。"""
    import html as html_module
    text = re.sub(r"<[^>]+>", " ", html_text)
    text = html_module.unescape(text)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def fetch_post_body(
    stock_code: str,
    post_id: str,
    session: requests.Session,
) -> dict | None:
    """
    Layer 2a：从帖子 HTML 页面提取楼主正文（post_article.post_content）。
    返回 {user_id, reply_time, reply_content} 或 None。
    时间不在 START_DATE..END_DATE 范围内则返回 None。
    """
    url = f"https://guba.eastmoney.com/news,{stock_code},{post_id}.html"
    try:
        r = session.get(url, headers=HTML_HEADERS, timeout=20)
        html = r.text
    except Exception as exc:
        logger.warning("获取帖子页面失败 (post_id=%s): %s", post_id, exc)
        return None

    # 用括号计数法提取 post_article JSON
    idx = html.find("var post_article")
    if idx < 0:
        return None

    try:
        brace_start = html.index("{", idx)
        depth, end = 0, brace_start
        for i, ch in enumerate(html[brace_start:], brace_start):
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    end = i
                    break
        obj = json.loads(html[brace_start:end + 1])
    except Exception:
        return None

    raw_time = obj.get("post_publish_time", "")
    try:
        t = datetime.strptime(raw_time, "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None

    if not (START_DATE <= t <= END_DATE):
        return None

    post_content_html = obj.get("post_content", "")
    content = _strip_html(post_content_html)
    if not content:
        content = _strip_html(obj.get("post_title", ""))
    if not content:
        return None

    user = obj.get("post_user", {})
    user_id = str(user.get("user_id", ""))

    return {
        "user_id":       user_id,
        "reply_time":    raw_time,
        "reply_content": content,
    }


# ══════════════════════════════════════════════════════════════════════════════
# Layer 2b：回复列表（通过 Playwright page.evaluate 发请求，绕过 bot 检测）
# ══════════════════════════════════════════════════════════════════════════════

async def _page_fetch_getData(
    page,
    stock_code: str,
    post_id: str,
    page_num: int,
) -> dict | None:
    """
    用 page.evaluate() 在浏览器上下文内发 getData 请求。
    由于请求来自真实浏览器（有指纹 cookies + 正确 TLS），能绕过 bot 检测。
    """
    api_params = {
        "postid":   post_id,
        "sort":     "1",
        "sorttype": "1",
        "p":        str(page_num),
        "ps":       str(REPLY_PAGE_SIZE),
    }
    param_encoded = urlencode(api_params)
    body_str = urlencode({
        "param":   param_encoded,
        "plat":    "Web",
        "path":    REPLY_PATH,
        "env":     "2",
        "origin":  "",
        "version": "2022",
        "product": "Guba",
    })
    url = f"{GATEWAY_URL}?code={stock_code}&path={REPLY_PATH}"

    try:
        result = await page.evaluate("""
            async (args) => {
                const resp = await fetch(args.url, {
                    method: 'POST',
                    headers: {
                        'Content-Type': 'application/x-www-form-urlencoded',
                        'Accept': 'application/json, text/plain, */*',
                        'X-Requested-With': 'XMLHttpRequest',
                    },
                    body: args.body,
                    credentials: 'include',
                });
                return await resp.json();
            }
        """, {"url": url, "body": body_str})
        return result
    except Exception as exc:
        logger.warning("Playwright getData失败 (post_id=%s page=%d): %s", post_id, page_num, exc)
        return None


def _extract_rows_from_re(re_list: list, result: list[dict]) -> None:
    """
    从回复列表的 re 结构里递归提取 reply 行。
    re_list 的每个 item 可能本身是回复（有 reply_text），
    也可能有 child_replys（子回复）。
    提取结果 append 到 result。
    """
    for item in re_list:
        if not isinstance(item, dict):
            continue

        # 如果 item 本身是一条回复
        raw_time = item.get("reply_time") or item.get("reply_publish_time") or ""
        content  = item.get("reply_text", "").strip()
        user_id  = str(item.get("user_id", ""))

        if raw_time and content:
            try:
                t = datetime.strptime(raw_time, "%Y-%m-%d %H:%M:%S")
                if START_DATE <= t <= END_DATE:
                    result.append({
                        "user_id":       user_id,
                        "reply_time":    raw_time,
                        "reply_content": content,
                    })
            except ValueError:
                pass

        # 递归处理子回复
        children = item.get("child_replys", [])
        if children:
            _extract_rows_from_re(children, result)


async def _fetch_replies_playwright(
    page,
    stock_code: str,
    post_id: str,
    delay: tuple[float, float] = (0.8, 1.5),
) -> list[dict]:
    """
    Layer 2b：通过 Playwright 获取一个帖子的所有回复（翻页直到取完）。
    返回 [{user_id, reply_time, reply_content}, ...] 列表。
    """
    first = await _page_fetch_getData(page, stock_code, post_id, 1)
    if first is None:
        return []

    re_list = first.get("re", [])
    if not isinstance(re_list, list):
        return []

    total_count = first.get("reply_total_count") or first.get("count") or 0
    total_pages = math.ceil(total_count / REPLY_PAGE_SIZE) if total_count > 0 else 1

    rows: list[dict] = []
    _extract_rows_from_re(re_list, rows)

    for pg in range(2, total_pages + 1):
        await asyncio.sleep(random.uniform(*delay))
        data = await _page_fetch_getData(page, stock_code, post_id, pg)
        if data is None:
            continue

        re_pg = data.get("re", [])
        if not isinstance(re_pg, list) or not re_pg:
            break

        _extract_rows_from_re(re_pg, rows)

    return rows


# ══════════════════════════════════════════════════════════════════════════════
# 主函数
# ══════════════════════════════════════════════════════════════════════════════

async def _scrape_layer2(
    stock_code: str,
    post_ids: list,
    session: requests.Session,
    delay_reply: tuple[float, float],
) -> list[dict]:
    """
    Layer 2 的异步实现：
    - 启动一个 Playwright 浏览器，加载股吧页面以自动注册设备指纹
    - 用 page.evaluate() 发 getData 请求（自带浏览器 cookies + TLS，可绕过 bot 检测）
    - Layer 2a（楼主正文）仍用 requests（不需要认证）
    """
    from playwright.async_api import async_playwright

    all_rows: list[dict] = []

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        context = await browser.new_context(user_agent=UA, locale="zh-CN")
        page = await context.new_page()

        # 加载股吧列表页，触发浏览器自动发 webreport → 设置指纹 cookies
        logger.info("正在启动 Playwright 浏览器并注册设备指纹...")
        webreport_ok = asyncio.Event()

        async def on_resp(response):
            if "webreport" in response.url and not webreport_ok.is_set():
                try:
                    d = await response.json()
                    if d.get("returnCode") == "0":
                        webreport_ok.set()
                except Exception:
                    pass

        page.on("response", on_resp)
        await page.goto(
            f"https://guba.eastmoney.com/list,{stock_code}.html",
            wait_until="domcontentloaded",
            timeout=60000,
        )
        try:
            await asyncio.wait_for(webreport_ok.wait(), timeout=15)
            logger.info("设备指纹注册成功，开始抓取回复...")
        except asyncio.TimeoutError:
            logger.warning("设备指纹注册超时，继续尝试...")
        await asyncio.sleep(2)

        # 逐帖处理
        with tqdm(post_ids, desc=f"帖子 {stock_code}", unit="post") as bar:
            for post_id in bar:
                post_rows: list[dict] = []

                # 2a: 楼主正文（sync requests，不需要浏览器）
                body_row = fetch_post_body(stock_code, post_id, session)
                if body_row:
                    post_rows.append(body_row)

                # 2b: 所有回复（通过 Playwright page.evaluate）
                replies = await _fetch_replies_playwright(
                    page, stock_code, post_id, delay=delay_reply
                )
                post_rows.extend(replies)

                all_rows.extend(post_rows)
                bar.set_postfix(
                    pid=post_id[-6:],
                    this=len(post_rows),
                    total=len(all_rows),
                )

                # 帖子间短暂延迟（异步不阻塞浏览器事件循环）
                await asyncio.sleep(random.uniform(0.3, 0.6))

        await browser.close()

    return all_rows


def scrape(
    stock_code: str,
    output_dir: str = "output",
    from_year: int = 2020,
    to_year: int = 2025,
    mode: str = "year",
    n_pages: int | None = None,
    max_article_pages: int | None = None,
    delay_article: tuple[float, float] = (0.5, 1.0),
    delay_reply: tuple[float, float] = (0.8, 1.5),
) -> tuple[str | None, pd.DataFrame]:
    """
    两层爬取主函数。

    Args:
        stock_code:         股票代码，如 '600519'
        output_dir:         输出目录
        from_year:          起始年份（含），默认 2020
        to_year:            结束年份（含），默认 2025
        mode:               'year'（年份模式，从 END_DATE 附近开始，支持全量）
                            'pages'（页数模式，从第 1 页开始，抓 n_pages 页）
        n_pages:            页数模式下要抓取的列表页数
        max_article_pages:  年份模式下限制帖子列表最多抓取页数（None = 全部）
        delay_article:      帖子列表页间延迟（秒）
        delay_reply:        回复页间延迟（秒）

    Returns:
        (csv路径, DataFrame)，若无数据则 (None, 空DataFrame)
    """
    os.makedirs(output_dir, exist_ok=True)
    _set_date_range(from_year, to_year)

    # ── 建立 Session（用于 Layer 1 和 Layer 2a）──────────────────────────────
    session = requests.Session()
    session.headers.update({
        "User-Agent": UA,
        "Accept-Language": "zh-CN,zh;q=0.9",
    })

    # ── Layer 1：收集 post_id ─────────────────────────────────────────────────
    if mode == "pages":
        if not n_pages:
            raise ValueError("pages 模式需要指定 n_pages 参数")
        logger.info("Layer 1: 页数模式 [%s] 前 %d 页，时间过滤：%s ~ %s",
                    stock_code, n_pages, START_DATE.date(), END_DATE.date())
        post_ids = collect_post_ids_by_pages(stock_code, n_pages, delay=delay_article)
    else:
        logger.info("Layer 1: 年份模式 [%s]，时间范围：%s ~ %s",
                    stock_code, START_DATE.date(), END_DATE.date())
        post_ids = collect_post_ids(
            stock_code,
            max_article_pages=max_article_pages,
            delay=delay_article,
        )

    if not post_ids:
        logger.warning("未获取到任何帖子 ID。")
        return None, pd.DataFrame()

    # ── Layer 2：异步 Playwright（回复）+ 同步 requests（正文）──────────────
    logger.info("Layer 2: 开始抓取 %d 个帖子的正文和回复...", len(post_ids))
    all_rows = asyncio.run(_scrape_layer2(stock_code, post_ids, session, delay_reply))

    if not all_rows:
        logger.warning("未获取到任何评论数据。")
        return None, pd.DataFrame()

    df = (
        pd.DataFrame(all_rows)[["user_id", "reply_time", "reply_content"]]
        .drop_duplicates()
        .sort_values("reply_time")
        .reset_index(drop=True)
    )

    stem = build_stem(stock_code, mode, from_year, to_year, n_pages, max_article_pages)
    out_path = os.path.join(output_dir, f"comments_{stem}.csv")
    df.to_csv(out_path, index=False, encoding="utf-8-sig")
    logger.info("已保存 %d 条评论 → %s", len(df), out_path)
    return out_path, df
