# 方案：两层评论爬虫重构

## 背景
当前 scraper.py 只爬取帖子列表，把 `post_title` 当成"评论"存储，实际上不是评论内容。
用户需要的是：
- 每个帖子的**楼主正文**（`post_content`，不是标题）
- 每个帖子的**所有回复评论**（全部翻页，不截断）
- 时间过滤：**评论时间在 2020-01-01 ~ 2025-12-31**
- 帖子列表范围：`--max-article-pages`（原 `--max-pages`）

## 架构设计

```
Layer 1: 帖子列表 API（已有）
  gbcdn.dfcfw.com/.../Articlelist.js?ps=100&p={page}&code={code}
  → 收集 post_id 列表

Layer 2a: 帖子详情 API（新增，获取楼主正文）
  gbcdn.dfcfw.com/.../ArticleDetail.js?post_id={id}
  → post_content（楼主正文）、post_publish_time、user_id

Layer 2b: 回复列表 API（新增，获取所有回复）
  gbcdn.dfcfw.com/.../ReplyList.js?post_id={id}&p={page}&ps=50
  → 每页50条回复，全部翻页

输出：comments_{code}.csv  [user_id, reply_time, reply_content]
```

## 实现步骤

### Step 1：写 find_reply_api.py（API探测脚本）

目的：确认回复列表 API 和帖子详情 API 的端点名称和字段名。

**测试内容：**
1. 从帖子列表第1页取一个真实 `post_id`
2. 尝试以下回复列表候选端点：
   - `webarticlereply_api_reply_ReplyList`
   - `webarticlereply_api_Reply_ReplyList`
   - `webarticlereply_api_ArticleReply_ReplyList`
3. 尝试以下帖子详情候选端点：
   - `webarticledetail_api_Article_ArticleDetail`
   - `webarticledetail_api_article_WebArticleDetail`
   - `webarticledetail_api_ArticleDetail_Detail`
4. 打印成功端点的第一个 item 的所有字段名，用于确认：
   - 时间字段名（`reply_time` / `post_time` / `publish_time`）
   - 内容字段名（`reply_content` / `post_content` / `content`）
   - 是否 `re[0]` 已包含楼主正文（若有，可省略 Step 2a）

### Step 2：修改 scraper.py

**修改点：**

1. **新增常量**（Step 1 运行后填入确认的端点名）：
   ```python
   REPLY_API_URL  = "https://gbcdn.dfcfw.com/gbapi/webarticlereply_api_reply_ReplyList.js"
   DETAIL_API_URL = "https://gbcdn.dfcfw.com/gbapi/webarticledetail_api_Article_ArticleDetail.js"
   REPLY_PAGE_SIZE = 50
   import math
   ```

2. **新增 `_get_with_retry(url)`**：替换裸 `requests.get`，支持 429/5xx 退避重试（最多3次）

3. **将 `_parse_items` 改为 `_extract_post_ids`**：
   - 返回 `(list[str], bool)` 而非 `(list[dict], bool)`
   - 收集 `post_id` 字符串，过滤 2020~2025 范围内的帖子

4. **将 `scrape()` 主循环提取为 `collect_post_ids()`**：
   - 参数：`stock_code, max_article_pages, delay`
   - 返回：`list[str]`（post_id 列表）

5. **新增 Layer 2a：`_fetch_post_detail(post_id)`**：
   ```python
   def _fetch_post_detail(post_id: str) -> dict | None:
       url = f"{DETAIL_API_URL}?post_id={post_id}"
       # 返回楼主发言 dict: {user_id, reply_time, reply_content}
       # 时间在 2020~2025 范围内才返回，否则返回 None
   ```

6. **新增 Layer 2b 三个函数**：
   ```python
   def _fetch_reply_page(post_id, page) -> dict | None
   def _parse_reply_page(data) -> list[dict]  # 过滤时间范围
   def fetch_post_replies(post_id, delay) -> list[dict]  # 翻页直到取完
   ```

   `fetch_post_replies` 早停条件：某页全部记录都早于 START_DATE。

7. **重写 `scrape()`**：
   ```python
   def scrape(stock_code, output_dir, max_article_pages, delay_article, delay_reply):
       # Layer 1: collect_post_ids → post_ids
       # Layer 2: for each post_id:
       #   rows = []
       #   detail = _fetch_post_detail(post_id)  → 楼主正文
       #   if detail: rows.append(detail)
       #   rows += fetch_post_replies(post_id)   → 所有回复
       #   all_rows.extend(rows)
       # 去重、按时间排序、保存 CSV
   ```

   进度：外层 tqdm 遍历 post_ids，postfix 显示当前 post_id 末6位 + 本帖回复数 + 累计总行数。

### Step 3：修改 main.py（最小改动）

- `--max-pages` → `--max-article-pages`（argparse 自动转为 `args.max_article_pages`）
- 传参：`scrape(..., max_article_pages=args.max_article_pages)`

### Step 4：验证

```bash
# 先跑 API 探测
python find_reply_api.py

# 小规模测试（2页帖子 ≈ 200个帖子）
python main.py 600519 --max-article-pages 2

# 检查输出
# output/comments_600519.csv 应包含 [user_id, reply_time, reply_content]
# reply_content 不应是帖子标题，而是正文或回复内容
```

## 关键文件

| 文件 | 改动 |
|------|------|
| `scraper.py` | 主要重构：新增 Layer 2a/2b，改写 scrape() |
| `main.py` | 2行改动：重命名 CLI 参数 |
| `find_reply_api.py` | 新建：API 端点探测 |
| `sentiment.py` | 不改动 |

## 规模估算

- 80页帖子列表 × 100条/页 = ~8000个帖子
- 每帖：1次详情请求 + 平均2次回复请求 ≈ 3次请求/帖
- 8000 × 3 × 1.2秒 ≈ **8小时**（需长时间运行）
- 建议先用 `--max-article-pages 5` 测试，确认无误后再跑完整80页

## 注意

- 帖子详情 API 和回复列表 API 的**确切端点名和字段名**在 `find_reply_api.py` 运行后才能确认
- 如果回复列表 `re[0]` 已包含楼主正文（部分论坛API会这样），可省略 `_fetch_post_detail`，减少请求量
