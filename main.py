"""
股吧评论爬取 & 情感分析 — 主入口

用法示例：
  # 年份模式（默认）：爬取 2020-2025 年的全部评论
  python main.py 600519

  # 年份模式：指定年份范围
  python main.py 600519 --from-year 2022 --to-year 2023

  # 年份模式 + 限制页数（调试用）
  python main.py 600519 --from-year 2024 --to-year 2025 --max-article-pages 5

  # 页数模式：从最新帖子开始，抓取前 10 页
  python main.py 600519 --pages 10

  # 仅情感分析（已有评论CSV，跳过爬取）
  python main.py 600519 --skip-scrape
"""

import argparse
import io
import logging
import os
import sys

# Windows 终端默认 GBK，强制 stdout/stderr 使用 UTF-8
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
elif hasattr(sys.stdout, "buffer"):
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
    sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding="utf-8", errors="replace")

from scraper import scrape, build_stem
from sentiment import analyze_file


def setup_logging(output_dir: str) -> None:
    os.makedirs(output_dir, exist_ok=True)
    handlers = [
        logging.StreamHandler(sys.stdout),
        logging.FileHandler(
            os.path.join(output_dir, "run.log"), encoding="utf-8"
        ),
    ]
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s  %(levelname)-7s  %(message)s",
        handlers=handlers,
    )


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="guba.eastmoney.com 股吧评论爬取与情感分析",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("stock_code", help="股票代码，例如 600519")
    p.add_argument(
        "--output-dir", default="output", help="输出目录（默认：output）"
    )
    p.add_argument(
        "--skip-scrape",
        action="store_true",
        help="跳过爬取步骤，直接对已有 comments_<code>.csv 做情感分析",
    )

    # ── 爬取模式（二选一）───────────────────────────────────────────────────
    mode_group = p.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--pages",
        type=int,
        default=None,
        metavar="N",
        help="【页数模式】从最新帖子开始，抓取帖子列表第 1~N 页（不做时间过滤起点二分搜索）",
    )

    # ── 年份模式参数（仅当未指定 --pages 时有效）────────────────────────────
    p.add_argument(
        "--from-year",
        type=int,
        default=2020,
        metavar="YYYY",
        help="【年份模式】起始年份（含），默认 2020",
    )
    p.add_argument(
        "--to-year",
        type=int,
        default=2025,
        metavar="YYYY",
        help="【年份模式】结束年份（含），默认 2025",
    )
    p.add_argument(
        "--max-article-pages",
        type=int,
        default=None,
        metavar="N",
        help="【年份模式】最多爬取帖子列表页数，不填则爬完目标年份全部数据",
    )

    return p.parse_args()


def main() -> None:
    args = parse_args()
    setup_logging(args.output_dir)
    logger = logging.getLogger(__name__)

    code = args.stock_code.strip()
    stem = build_stem(
        code,
        mode="pages" if args.pages is not None else "year",
        from_year=args.from_year,
        to_year=args.to_year,
        n_pages=args.pages,
        max_article_pages=args.max_article_pages,
    )
    comments_csv = os.path.join(args.output_dir, f"comments_{stem}.csv")

    # ── 步骤 1：爬取 ──────────────────────────────────────────────────────────
    if not args.skip_scrape:
        logger.info("═" * 50)
        logger.info("步骤 1/2  爬取评论  [%s]", code)
        logger.info("═" * 50)

        if args.pages is not None:
            scrape_kwargs = dict(
                stock_code=code,
                output_dir=args.output_dir,
                mode="pages",
                n_pages=args.pages,
                from_year=args.from_year,
                to_year=args.to_year,
            )
        else:
            scrape_kwargs = dict(
                stock_code=code,
                output_dir=args.output_dir,
                mode="year",
                from_year=args.from_year,
                to_year=args.to_year,
                max_article_pages=args.max_article_pages,
            )

        path, df = scrape(**scrape_kwargs)
        if path is None:
            logger.error("未爬取到数据，程序退出。")
            sys.exit(1)
        comments_csv = path
    else:
        if not os.path.exists(comments_csv):
            logger.error("找不到评论文件：%s", comments_csv)
            sys.exit(1)
        logger.info("跳过爬取，使用已有文件：%s", comments_csv)

    # ── 步骤 2：情感分析 ─────────────────────────────────────────────────────
    logger.info("═" * 50)
    logger.info("步骤 2/2  情感分析  [%s]", code)
    logger.info("═" * 50)

    sentiment_csv, _ = analyze_file(
        input_csv=comments_csv,
        output_dir=args.output_dir,
        stock_code=code,
    )

    print("[OK] 全部完成！")
    print(f"  评论数据  →  {comments_csv}")
    print(f"  情感分析  →  {sentiment_csv}")


if __name__ == "__main__":
    main()
