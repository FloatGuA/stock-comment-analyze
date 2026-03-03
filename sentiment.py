"""
中文情感分析模块
使用 SnowNLP 对股吧评论进行情感打分，映射为：
  1  = 正向
  0  = 中立
 -1  = 负面
"""

import logging
import os

import pandas as pd
from snownlp import SnowNLP
from tqdm import tqdm

logger = logging.getLogger(__name__)

# SnowNLP 给出 0~1 的情感概率值，阈值映射规则：
#   score > POSITIVE_THRESHOLD  → 正向 (1)
#   score < NEGATIVE_THRESHOLD  → 负面 (-1)
#   otherwise                   → 中立 (0)
POSITIVE_THRESHOLD = 0.65
NEGATIVE_THRESHOLD = 0.35


def _score_to_label(score: float) -> int:
    if score > POSITIVE_THRESHOLD:
        return 1
    if score < NEGATIVE_THRESHOLD:
        return -1
    return 0


def analyze_text(text: str) -> int:
    """对单条文本进行情感分析，返回 1 / 0 / -1。"""
    if not isinstance(text, str) or not text.strip():
        return 0
    try:
        score = SnowNLP(text).sentiments
        return _score_to_label(score)
    except Exception as exc:
        logger.warning("情感分析异常 (%s): %s", text[:30], exc)
        return 0


def analyze_file(
    input_csv: str,
    output_dir: str = "output",
    stock_code: str | None = None,
) -> tuple[str, pd.DataFrame]:
    """
    读取评论 CSV，逐行分析情感，输出结果 CSV 并打印统计。

    Args:
        input_csv:   评论 CSV 路径（含 reply_content 列）
        output_dir:  输出目录
        stock_code:  股票代码（用于文件命名）

    Returns:
        (输出CSV路径, 结果DataFrame)
    """
    df = pd.read_csv(input_csv, encoding="utf-8-sig")
    if "reply_content" not in df.columns:
        raise ValueError("CSV 中缺少 'reply_content' 列")

    logger.info("开始情感分析，共 %d 条评论 ...", len(df))
    tqdm.pandas(desc="情感分析")
    df["sentiment"] = df["reply_content"].progress_apply(analyze_text)

    os.makedirs(output_dir, exist_ok=True)
    # 从输入文件名派生：comments_XXX.csv → sentiment_XXX.csv
    basename = os.path.basename(input_csv)
    if basename.startswith("comments_"):
        out_name = "sentiment_" + basename[len("comments_"):]
    else:
        out_name = f"sentiment_{stock_code or 'result'}.csv"
    out_path = os.path.join(output_dir, out_name)
    df.to_csv(out_path, index=False, encoding="utf-8-sig")
    logger.info("结果已保存 → %s", out_path)

    _print_statistics(df, stock_code)
    return out_path, df


def _print_statistics(df: pd.DataFrame, stock_code: str | None) -> None:
    """打印整体及逐年情感统计。"""
    total    = len(df)
    positive = (df["sentiment"] ==  1).sum()
    neutral  = (df["sentiment"] ==  0).sum()
    negative = (df["sentiment"] == -1).sum()

    title = f"股票 [{stock_code}]" if stock_code else "评论"
    sep = "=" * 52

    print(f"\n{sep}")
    print(f"  {title} 情感分析统计（2020-2025）")
    print(sep)
    print(f"  总评论数 : {total:>8,}")
    print(f"  正向 ( 1): {positive:>8,}  ({positive / total * 100:5.1f}%)")
    print(f"  中立 ( 0): {neutral:>8,}  ({neutral  / total * 100:5.1f}%)")
    print(f"  负面 (-1): {negative:>8,}  ({negative / total * 100:5.1f}%)")
    print(sep)

    if "reply_time" in df.columns:
        df = df.copy()
        df["year"] = pd.to_datetime(df["reply_time"], errors="coerce").dt.year
        years = sorted(df["year"].dropna().unique())

        if years:
            print(f"\n  {'年份':<6} {'总计':>6} {'正向':>6}  {'中立':>6}  {'负面':>6}")
            print(f"  {'-'*48}")
            for year in years:
                ydf = df[df["year"] == year]
                n   = len(ydf)
                pos = (ydf["sentiment"] ==  1).sum()
                neu = (ydf["sentiment"] ==  0).sum()
                neg = (ydf["sentiment"] == -1).sum()
                print(
                    f"  {int(year):<6} {n:>6,} "
                    f" {pos:>5,}({pos/n*100:4.0f}%)"
                    f"  {neu:>5,}({neu/n*100:4.0f}%)"
                    f"  {neg:>5,}({neg/n*100:4.0f}%)"
                )

    print(f"{sep}\n")
