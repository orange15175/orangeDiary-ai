"""把查询结果变成前端可渲染的 DTO：列角色、行、截断标记、图表建议。

两条约束：

- **图表由列类型决定，不由模型决定**。模型给的 `chart_hint` 只是建议，这里按
  真实列（日期/类别 + 数值）复核，不合适就退回表格。
- **NULL 不能变成 0**。序列化时保留 `None`，前端显示"未记录"；补 0 会把"没数据"
  说成"吃了 0 千卡"。
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import date, datetime, time
from decimal import Decimal
from typing import Any

from app.text_to_sql import catalog
from app.text_to_sql.read_executor import QueryResult

_ROLE_BY_DTYPE = {"date": "date", "time": "time", "number": "number", "string": "string"}

# 派生列的别名 → 中文标题。模型给聚合列起名是自由的（total_kcal / sum_kcal / avg_kcal），
# 之前一律原样当标题，用户看到的就是下划线英文列头（total_kcal、pct），像没做完的半成品。
# 这里只翻译**结构确定**的别名：聚合前缀 + 目录里存在的字段名。猜不出来的保持原名，
# 不要为了好看硬编中文（宁可露出 total_kcal，也不要把两列不同含义都叫"热量"）。
_AGG_PREFIXES = {
    "total": "总",
    "sum": "总",
    "avg": "平均",
    "mean": "平均",
    "max": "最高",
    "min": "最低",
}
_RATIO_ALIASES = {"pct", "percent", "percentage", "ratio", "share", "proportion"}
_COUNT_ALIASES = {"cnt", "count", "num", "total_cnt", "total_count"}
_OTHER_ALIASES = {"days": ("天数", "天"), "day_count": ("天数", "天")}


@dataclass(frozen=True)
class ColumnMeta:
    key: str
    title: str
    role: str
    unit: str | None = None


def _catalog_column(name: str):
    lowered = name.lower()
    for table in catalog.TABLES:
        for column in table.columns:
            if column.name == lowered:
                return column
    return None


def _derived_title(name: str) -> tuple[str, str | None] | None:
    """聚合别名翻中文：`total_kcal` → （总热量, kcal）、`pct` → （占比, %）。

    只认两种结构：`<聚合前缀>_<目录字段>`（也接受 `_total` 后缀写法）与固定的比率/计数别名。
    """
    lowered = name.lower()
    if lowered in _RATIO_ALIASES:
        return "占比", "%"
    if lowered in _COUNT_ALIASES:
        return "条数", "条"
    if lowered in _OTHER_ALIASES:
        return _OTHER_ALIASES[lowered]

    for prefix, zh in _AGG_PREFIXES.items():
        head, sep, base = lowered.partition("_")
        if sep and head == prefix and base:
            column = _catalog_column(base)
            if column is not None:
                return f"{zh}{column.title}", column.unit
        base, sep, tail = lowered.rpartition("_")
        if sep and tail == prefix and base:
            column = _catalog_column(base)
            if column is not None:
                return f"{zh}{column.title}", column.unit
    return None


def _column_meta(name: str, sample: Any) -> ColumnMeta:
    column = _catalog_column(name)
    if column is not None:
        return ColumnMeta(
            key=name,
            title=column.title,
            role=_ROLE_BY_DTYPE.get(column.dtype, "string"),
            unit=column.unit,
        )
    # 派生列（AVG(...) AS avg_kcal）：角色只能按首个样本值推断。
    derived = _derived_title(name)
    if isinstance(sample, bool):
        role = "string"
    elif isinstance(sample, (int, float, Decimal)):
        role = "number"
    elif isinstance(sample, (date, datetime)):
        role = "date"
    elif isinstance(sample, time):
        role = "time"
    else:
        role = "string"
    if derived is not None:
        return ColumnMeta(key=name, title=derived[0], role=role, unit=derived[1])
    return ColumnMeta(key=name, title=name, role=role)


def json_value(value: Any) -> Any:
    if value is None:
        return None
    if isinstance(value, Decimal):
        return float(round(value, 4))
    if isinstance(value, datetime):
        return value.isoformat(sep=" ")
    if isinstance(value, (date, time)):
        return value.isoformat()
    if isinstance(value, (bytes, bytearray)):
        return None
    return value


def _as_date(value: Any) -> date | None:
    """图表的趋势判断只在"这一列确实是日期"时成立；解析不出来就当不是。"""
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str) and len(value) >= 10:
        try:
            return date.fromisoformat(value[:10])
        except ValueError:
            return None
    return None


def _looks_like_trend(values: list[Any]) -> bool:
    """日期横轴是否该用折线。

    折线隐含"相邻两点之间是连续变化"，所以两种情况不画折线：
    - 同一天出现多次（Top-N 记录列表），连起来是锯齿；
    - 行数少且日期不连续——那是"挑出来的几天"（最高的三天、最低的五天），
      折线会让人以为中间那些天也在下降。

    跨度长的序列（≥15 天）允许有空缺：90 天的折线里缺几天不会改变"看趋势"的读法。
    """
    days = [_as_date(value) for value in values]
    if any(day is None for day in days) or len(days) < 2:
        return False
    if len(set(days)) != len(days):
        return False
    days.sort()
    gaps = {(later - earlier).days for earlier, later in zip(days, days[1:])}
    if len(gaps) == 1:
        return True
    return len(days) >= 15


def _series(columns: list[ColumnMeta]) -> list[dict[str, Any]]:
    return [
        {"key": column.key, "name": column.title, "unit": column.unit} for column in columns[:2]
    ]


def _chart(columns: list[ColumnMeta], rows: list[dict[str, Any]]) -> dict[str, Any] | None:
    """日期连续 → 折线；类别对比 → 柱状；其余不画。

    刻意不画的情况：
    - **只有一行**：一个点的折线图看着像"那天很低"，比"没有图"更容易误读；
    - **同一天多条记录**：横轴重复，折线会来回折返。
    """
    numbers = [column for column in columns if column.role == "number"]
    if not numbers or len(rows) < 2:
        return None
    dates = [column for column in columns if column.role == "date"]
    if dates:
        values = [row.get(dates[0].key) for row in rows]
        if _looks_like_trend(values):
            return {"type": "line", "x": dates[0].key, "series": _series(numbers)}
        if len({str(value) for value in values}) == len(values):
            # 挑出来的几天：柱状能表达"谁高谁低"，又不暗示时间连续。
            return {"type": "bar", "x": dates[0].key, "series": _series(numbers)}
        return None
    labels = [column for column in columns if column.role == "string"]
    if labels:
        distinct = {row.get(labels[0].key) for row in rows}
        if 1 < len(distinct) <= 20:
            return {"type": "bar", "x": labels[0].key, "series": _series(numbers)}
    return None


def build(result: QueryResult, *, assumptions: list[str] | None = None, sql: str = "") -> dict[str, Any]:
    columns = [
        _column_meta(name, result.rows[0][index] if result.rows else None)
        for index, name in enumerate(result.columns)
    ]
    rows = [
        {column.key: json_value(value) for column, value in zip(columns, row)}
        for row in result.rows
    ]
    payload = json.dumps({"sql": sql, "rows": len(rows)}, ensure_ascii=False, sort_keys=True)
    return {
        "status": "truncated" if result.truncated else ("empty" if not rows else "ok"),
        "columns": [
            {"key": column.key, "title": column.title, "role": column.role, "unit": column.unit}
            for column in columns
        ],
        "rows": rows,
        "rowCount": len(rows),
        "truncated": result.truncated,
        # 空结果不画图：一张没有点的折线图比"没有记录"这句话更容易被误读成 0 摄入。
        "chart": _chart(columns, rows) if rows else None,
        "assumptions": assumptions or [],
        # 只回查询指纹，不回 SQL 原文：SQL 里可能有用户数据，也不该给前端拼条件。
        "queryId": hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16],
        "elapsedMs": result.elapsed_ms,
    }
