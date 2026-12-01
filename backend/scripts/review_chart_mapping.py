"""图表映射评估的取证与"人判"辅助。

图表由列角色推导（日期+数值→折线，类别+数值→柱状），规则本身有单测，但
"人看图会不会误解"这件事模型自评不算数。所以这个脚本只做两件事：

1. 把每道题的**结果集形状**与**现行图形**摊成一张表，让判断成本降到"打勾"；
2. 标出可机械判定的疑点（单行给图、横轴重复、序列被截断、该给没给、柱子过多）。

它**不给结论**，也不产生"准确率"。输出 `var/chart_review.md`，
最后一列留空给人工填 ✓/✗。

用法：
    python scripts/review_chart_mapping.py --in var/chart_samples.json
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

BASE = Path(__file__).resolve().parents[1]


def _columns_text(columns: list[dict[str, Any]], distinct: dict[str, int]) -> str:
    parts = []
    for column in columns:
        role = column.get("role") or "?"
        unit = column.get("unit") or ""
        count = distinct.get(column["key"])
        suffix = f"/{count}" if count is not None else ""
        parts.append(f"{column['title']}({role}{suffix}{unit})")
    return "、".join(parts)


def _chart_text(chart: dict[str, Any] | None, row_count: int) -> str:
    if not chart:
        return "无（表格）"
    x = chart.get("x")
    series = chart.get("series") or []
    if chart.get("type") == "line":
        head = f"折线 x={x}（{row_count} 点）"
    else:
        head = f"柱状 x={x}（{row_count} 根）"
    names = "、".join(item.get("name") or item.get("key") or "" for item in series)
    return f"{head} 序列={names}"


_RANK_WORDS = ("最高", "最低", "最多", "最少", "前", "排名", "哪几天")


def _doubts(item: dict[str, Any]) -> list[str]:
    """只放能机械判定、且判断方向明确的疑点。判断方向不明的写进建议列。"""
    doubts: list[str] = []
    rows = int(item.get("rowCount") or 0)
    question = str(item.get("question") or "")
    columns = item.get("dataColumns") or []
    chart = item.get("chart")
    distinct = item.get("distinct") or {}
    numbers = [c for c in columns if c.get("role") == "number"]
    dates = [c for c in columns if c.get("role") == "date"]
    labels = [c for c in columns if c.get("role") == "string"]

    if not chart:
        if rows >= 3 and numbers and (dates or labels):
            # 同一天多条记录时横轴重复，退回表格是**正确**行为，不是"该给没给"。
            if dates and distinct.get(dates[0]["key"], rows) < rows:
                return doubts
            doubts.append("多行且有数值列，却没给图")
        return doubts

    if rows == 1:
        doubts.append("只有 1 行，给图没有意义")
    if chart.get("type") == "line" and dates:
        x = chart.get("x")
        count = distinct.get(x)
        if count is not None and count < rows:
            doubts.append(f"折线横轴 {x} 有重复值（{count} 个不同值 / {rows} 行），会连成锯齿")
        elif rows <= 10 and any(word in question for word in _RANK_WORDS):
            # 排名结果里的日期多半不连续，连成折线会暗示"中间那些天也在下降"。
            doubts.append(f"排名类结果只有 {rows} 行，折线把不相邻的日期连成了趋势")
    if len(numbers) > 2:
        doubts.append(f"数值列 {len(numbers)} 个，图上只画了 2 条，其余信息在表里")
    if chart.get("type") == "bar" and rows > 20:
        doubts.append(f"柱状 {rows} 根，横轴过长")
    return doubts


def _advice(item: dict[str, Any]) -> str:
    rows = int(item.get("rowCount") or 0)
    columns = item.get("dataColumns") or []
    chart = item.get("chart")
    numbers = [c for c in columns if c.get("role") == "number"]
    dates = [c for c in columns if c.get("role") == "date"]
    labels = [c for c in columns if c.get("role") == "string"]
    if not chart:
        if not numbers:
            return "无数值列，只能是表"
        if rows <= 1:
            return "单值答案，表更清楚"
        if dates:
            return "有日期+数值，按规则该是折线——疑似规则漏判"
        if labels:
            return "有类别+数值，按规则该是柱状——除非行数超过 20"
        return "看不出横轴，表更稳"
    if rows == 1:
        return "单行不该给图；建议只给表格 + 一句话结论"
    if chart.get("type") == "line":
        if rows <= 10 and any(word in str(item.get("question") or "") for word in _RANK_WORDS):
            return "排名/极值用柱状或直接给表；折线会让人误读成时间趋势"
        return "连续日期看趋势合理；确认横轴没有重复日期即可"
    return "排名/对比用柱状合理；确认分类名不是长句即可"


def main() -> int:
    parser = argparse.ArgumentParser(description="生成图表映射的人工判定表")
    parser.add_argument("--in", dest="source", default="var/chart_samples.json")
    parser.add_argument("--out", default="var/chart_review.md")
    args = parser.parse_args()

    source = Path(args.source)
    if not source.is_absolute():
        source = BASE / source
    if not source.exists():
        print(f"找不到 {source}，先跑 evaluate_sql.py --suite full", file=sys.stderr)
        return 2
    payload = json.loads(source.read_text(encoding="utf-8"))
    results = payload.get("results") or []

    lines = [
        "# 图表映射人工判定表",
        "",
        "列名后括号里是 `角色/去重值个数/单位`，例如 `总热量(number/31/kcal)`。",
        "「机器疑点」只列可机械判定的问题；判断方向不明的都放进「建议」。",
        "**最后一列请填 ✓（该给/给对了）或 ✗（不该给或给错了）**，也可以在后面补一句原因。",
        "",
        "| 题号 | 问题 | 行数 | 列 | 现行图 | 机器疑点 | 建议 | 请判 |",
        "|---|---|---|---|---|---|---|---|",
    ]

    counted = {"withChart": 0, "noChart": 0, "doubt": 0}
    for item in results:
        columns = item.get("dataColumns") or []
        if not columns:
            # 没出结果集（被拒、降级、失败）的题不参与图表评估。
            continue
        chart = item.get("chart")
        doubts = _doubts(item)
        counted["withChart" if chart else "noChart"] += 1
        if doubts:
            counted["doubt"] += 1
        question = str(item.get("question") or "").replace("|", "／")
        lines.append(
            "| {id} | {question} | {rows} | {columns} | {chart} | {doubts} | {advice} |  |".format(
                id=item.get("id"),
                question=question,
                rows=item.get("rowCount") or 0,
                columns=_columns_text(columns, item.get("distinct") or {}),
                chart=_chart_text(chart, int(item.get("rowCount") or 0)),
                doubts="；".join(doubts) or "—",
                advice=_advice(item),
            )
        )

    lines += [
        "",
        "## 计数（不是准确率）",
        "",
        f"- 出结果集：{counted['withChart'] + counted['noChart']} 题",
        f"- 给了图：{counted['withChart']} 题；只给表：{counted['noChart']} 题",
        f"- 带机器疑点：{counted['doubt']} 题（需人判的优先看这些）",
        "",
    ]

    out = Path(args.out)
    if not out.is_absolute():
        out = BASE / out
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("\n".join(lines), encoding="utf-8")
    print(f"已写入 {out}")
    print(
        f"有图 {counted['withChart']} / 无图 {counted['noChart']} / 疑点 {counted['doubt']}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
