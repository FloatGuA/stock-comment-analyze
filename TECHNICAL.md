# 技术说明文档

## 项目背景

本项目的目标是爬取东方财富股吧（guba.eastmoney.com）中指定股票的用户评论，并对评论内容做情感分析。初看这是一个普通的爬虫任务，但实际开发过程中遇到了一系列反爬机制，最终的解决方案与最初的设计有了很大差异。本文档记录整个实现过程、架构设计和关键问题的解决方式。

---

## 整体架构

最终实现采用**两层爬取架构 + Playwright 浏览器自动化**：

```
Layer 1：帖子列表（CDN 接口，无需认证）
  gbcdn.dfcfw.com → 收集 post_id 列表

Layer 2a：楼主正文（HTML 页面，无需认证）
  guba.eastmoney.com/news/{code},{post_id}.html
  → 解析页面内嵌 JS 变量 post_article.post_content

Layer 2b：回复列表（getData 代理接口，需要设备指纹）
  guba.eastmoney.com/api/getData
  → Playwright page.evaluate() 发请求（唯一可行方案）

情感分析：SnowNLP（中文情感模型）
  评分 > 0.65 → 正向(1)
  评分 < 0.35 → 负面(-1)
  其余        → 中立(0)
```

---

## 开发历程与遇到的难点

### 阶段一：帖子列表（顺利）

**目标**：获取帖子列表，拿到 `post_id`。

股吧列表页（`https://guba.eastmoney.com/list,{code},{page}.html`）的真实数据由 CDN 提供，不在 HTML 里，而是内嵌为一个 JavaScript 变量：

```javascript
var article_list={"re":[...],"count":9300};
```

用正则提取这个 JS 变量，再用 `json.loads()` 解析，即可得到帖子元数据（`post_id`、`post_publish_time`、`user_id` 等）。这一层没有任何反爬，普通的 `requests.get()` 即可。

**二分搜索起始页**：帖子按时间倒序排列，越靠后的页码帖子越老。为了定位到目标时间范围（如 2025 年）的起始位置，实现了 `find_start_page()` 函数，对页码做二分搜索，找到最早出现目标年份帖子的页码，避免从第 1 页顺序扫描（可节省大量请求）。

---

### 阶段二：获取评论内容（遇到第一个难点）

**问题**：帖子列表里的 `post_title` 只是帖子标题，不是用户的实际评论内容。

**解决**：每个帖子的楼主正文（`post_content`）存在帖子详情页的另一个内嵌 JS 变量 `post_article` 里。通过请求帖子 HTML 页面，用括号计数法（而不是正则）提取嵌套 JSON：

```python
idx = html.find("var post_article")
brace_start = html.index("{", idx)
depth, end = 0, brace_start
for i, ch in enumerate(html[brace_start:], brace_start):
    if ch == "{": depth += 1
    elif ch == "}":
        depth -= 1
        if depth == 0:
            end = i
            break
obj = json.loads(html[brace_start:end + 1])
```

使用括号计数而不是正则，是因为 `post_content` 里包含 HTML 标签（含嵌套引号），正则无法可靠地匹配。

另外，`post_content` 是 HTML 格式，需要去除标签并解码 HTML 实体（`&nbsp;` 等）：

```python
def _strip_html(html_text):
    import html as html_module
    text = re.sub(r"<[^>]+>", " ", html_text)
    text = html_module.unescape(text)   # 关键：处理 &nbsp; 等实体
    return re.sub(r"\s+", " ", text).strip()
```

这一层仍然用普通 `requests`，无反爬问题。

---

### 阶段三：获取回复列表（最复杂的难点）

**目标**：获取每个帖子下所有用户的回复（楼层评论）。

#### 3.1 定位 API 接口

通过浏览器开发者工具，发现回复列表通过一个 "getData 代理" 接口获取：

```
POST https://guba.eastmoney.com/api/getData?code={code}&path=reply/api/Reply/ArticleNewReplyList
Content-Type: application/x-www-form-urlencoded

param=postid%3D{post_id}%26sort%3D1%26sorttype%3D1%26p%3D1%26ps%3D30
&plat=Web&path=reply/api/Reply/ArticleNewReplyList&env=2&...
```

响应是 JSON，其中 `re[]` 是回复列表，每条 item 有 `reply_text`、`reply_time`、`user_id`，还可能有 `child_replys`（子回复，需要递归处理）。

#### 3.2 第一道反爬：设备指纹注册

直接用 `requests` 发 getData 请求，响应是 `{"re": true}`（布尔值，不是列表），意味着 bot 检测触发。

调查发现，页面加载时浏览器会向 `anonflow2.eastmoney.com/backend/api/webreport` 发送一个"设备指纹注册"请求，body 中包含：

```json
{
  "canvasKey": "a3f2...",    // Canvas 渲染指纹
  "webglKey":  "b8e1...",    // WebGL 渲染指纹
  "fontKey":   "c91d...",    // 字体列表指纹
  "audioKey":  "d4a7...",    // AudioContext 指纹
  ...
}
```

这些值由浏览器 JavaScript 在客户端计算，Python 无法模拟。服务端收到后，设置两个 cookie（`gviem`、`nid18`），后续 getData 请求需要带上这两个 cookie 才能通过验证。

**第一次尝试**：用 curl-cffi（可模拟 TLS 指纹）请求 webreport — 失败，因为 `canvasKey` 等字段只有真实浏览器能计算，服务端返回 `returnCode: "1"`（注册失败）。

**解决方向**：必须用真实浏览器触发指纹注册，使用 **Playwright**。

#### 3.3 第二道反爬：TLS/HTTP2 指纹

用 Playwright 加载页面后，成功注册了设备指纹，拿到了 `gviem`/`nid18` cookie。然后把这两个 cookie 复制到 `requests.Session`，再发 getData 请求 —— 仍然失败，返回 `{"re": true}`。

**根本原因**：getData 接口不只检查 cookie，还检查**请求的 TLS/HTTP2 指纹**（JA3 hash 等）。Python 的 `requests` 库使用 Python-OpenSSL，其 TLS Client Hello 指纹与 Chrome 完全不同，服务端能识别出来。

即使 curl-cffi 可以模拟 Chrome 的 TLS 指纹，但在实际测试中对这个接口依然失效（可能服务端还有其他维度的检测）。

**最终解决方案**：彻底放弃在 Python 层发 getData 请求。所有 getData 调用都通过 `page.evaluate()` 在 **Playwright 浏览器上下文内部**执行：

```python
result = await page.evaluate("""
    async (args) => {
        const resp = await fetch(args.url, {
            method: 'POST',
            headers: { 'Content-Type': 'application/x-www-form-urlencoded', ... },
            body: args.body,
            credentials: 'include',    // 自动带上浏览器的 cookie
        });
        return await resp.json();
    }
""", {"url": url, "body": body_str})
```

这样请求来自真实的 Chrome 浏览器进程：TLS 指纹正确、设备指纹 cookie 已设置、HTTP2 栈也是原生 Chrome 的。服务端无法区分这与真实用户操作的区别。

#### 3.4 单浏览器会话处理所有帖子

启动 Playwright 浏览器有一定开销（约 1-2 秒），且设备指纹只需注册一次。因此设计为：

1. 启动**一个**浏览器实例
2. 加载一次股吧列表页（自动触发 webreport 请求完成指纹注册）
3. 等待 webreport 响应的 `returnCode == "0"` 再继续
4. 同一个 `page` 对象循环处理所有帖子的 getData 请求

这样既保证了指纹有效，又避免了反复启停浏览器的开销。

---

### 阶段四：回复数据结构（小坑）

回复列表 API 的字段名与预期不同：
- 字段名是 `reply_text`，不是 `reply_content`（踩坑过，需要特别注意）
- 每条 reply item 可能有 `child_replys` 字段，包含嵌套的子回复，必须递归处理

```python
def _extract_rows_from_re(re_list, result):
    for item in re_list:
        content = item.get("reply_text", "").strip()  # 不是 reply_content！
        ...
        children = item.get("child_replys", [])
        if children:
            _extract_rows_from_re(children, result)  # 递归
```

---

### 阶段五：两种爬取模式

随着功能完善，加入了两种工作模式：

**年份模式（`mode="year"`）**：
- 使用二分搜索定位到目标年份的起始页（避免从第 1 页扫描到第 100+ 页）
- 从起始页往后顺序爬取，直到帖子时间都早于 START_DATE 为止
- 适合全量抓取多年数据

**页数模式（`mode="pages"`）**：
- 从第 1 页（最新帖子）开始，顺序抓取前 N 页
- 不做二分搜索，直接取最新内容
- 适合追踪近期舆情

两种模式都支持 `--from-year`/`--to-year` 时间过滤，即使在页数模式下也只保留时间范围内的评论。

---

## 代码结构

```
scraper.py
├── 常量定义（CDN URL、回复 API URL、UA 等）
├── _set_date_range()        — 更新全局时间范围
│
├── Layer 1：帖子列表
│   ├── _fetch_raw()         — 请求 CDN，解析 JS 变量为 dict
│   ├── _page_time_range()   — 返回本页帖子的时间范围
│   ├── find_start_page()    — 二分搜索，定位目标时间起始页
│   ├── _extract_post_ids()  — 提取页面内在时间范围内的 post_id
│   ├── collect_post_ids()   — 年份模式 Layer 1 主循环
│   └── collect_post_ids_by_pages() — 页数模式 Layer 1 主循环
│
├── Layer 2a：楼主正文
│   ├── _strip_html()        — 去 HTML 标签 + 解码 HTML 实体
│   └── fetch_post_body()    — 请求帖子 HTML，提取 post_content
│
├── Layer 2b：回复列表（Playwright）
│   ├── _page_fetch_getData() — page.evaluate() 发 getData 请求
│   ├── _extract_rows_from_re() — 递归提取回复行（含子回复）
│   └── _fetch_replies_playwright() — 翻页直到取完所有回复
│
└── 主函数
    ├── _scrape_layer2()     — 异步：启动 Playwright，逐帖处理
    └── scrape()             — 同步入口，调用 Layer 1 + asyncio.run(Layer 2)
```

---

## 关键技术决策

| 问题 | 方案 | 原因 |
|------|------|------|
| 回复列表 bot 检测 | Playwright `page.evaluate()` | 唯一能同时满足 TLS 指纹 + 设备指纹 cookie 的方案 |
| 指纹注册 | 加载真实页面触发浏览器自动执行 | `canvasKey` 等只有真实浏览器 JS 能计算 |
| 嵌套 JSON 提取 | 括号计数法 | `post_content` 含嵌套 HTML，正则不可靠 |
| HTML 实体 | `html.unescape()` | 去标签后 `&nbsp;` 等仍残留，需显式解码 |
| 异步与同步混用 | `asyncio.run()` 包装 Playwright | `scrape()` 保持同步接口，内部用 asyncio 处理 Playwright |
| 进度显示 | tqdm + Chinese postfix | 实时显示列表页/已收帖/最旧时间，方便监控长时间运行 |

---

## 性能与运行时间

| 步骤 | 耗时估算 |
|------|---------|
| 二分搜索（约 13 次请求） | ~15 秒 |
| Layer 1（每页 ~0.5-1 秒，80 页） | ~1 分钟 |
| Layer 2（每帖 ~1-3 秒，8000 帖） | ~4-7 小时 |

完整抓取一只股票 2020-2025 年全部数据，预计需要 **5-8 小时**。建议先用 `--max-article-pages 5` 验证效果，再跑完整数据。

---

## 依赖

| 库 | 用途 |
|----|------|
| `requests` | Layer 1（CDN 帖子列表）和 Layer 2a（帖子 HTML）|
| `playwright` | Layer 2b（回复列表，绕过 bot 检测）|
| `pandas` | 数据整理和 CSV 输出 |
| `tqdm` | 进度条 |
| `snownlp` | 中文情感分析 |
