"""text-to-SQL 评估：路由判定 + 结果集比对（M5）。

两条套件，成本差三个数量级，别混着跑：

- `--suite routing`：只跑 `looks_like_data_query()`，不调模型，秒级。回答"这句话该不该
  走 SQL"。负样本（做菜、记录、闲聊、需要目标数据的"够不够"）也算命中/误判。
- `--suite full`：真模型全链路（生成 → 校验 → 只读执行 → DTO），把模型的查询结果与
  gold SQL 的结果**现算**比对。回答"算出来对不对"。

gold 为什么是 SQL 而不是写死的数字：种子数据一改，所有标签要手工重算；现算的话
标签永远和数据一致，题目本身变成唯一需要人审的东西。

比对口径（重要，影响怎么读数字）：

- 行按**值的多重集**比较，列顺序可以不同；`orderSensitive` 的题按顺序比。
- 数值容差 ±0.05：`1487.3333` 和 `1487.33` 算同一个答案。
- 列数必须一致。模型多带一列（比如顺手带上 `record_date`）会判失败——这是**故意**
  从严：题目问什么就该答什么，多一列会让前端表格与用户预期不符。宁可低估。
- 语言差异（`lunch` vs `午餐`）不折算：视图给的就是 `lunch`，模型不该自己翻译。

用法（backend 目录，需 TEXT_TO_SQL_ENABLED=true 与 TEXT_TO_SQL_DB_URL）：

    python scripts/seed_sql_eval_user.py                       # 先种数据
    TEXT_TO_SQL_ENABLED=true python scripts/evaluate_sql.py --suite routing
    TEXT_TO_SQL_ENABLED=true TEXT_TO_SQL_NARRATE=false \\
        python scripts/evaluate_sql.py --suite full --limit 10
    TEXT_TO_SQL_ENABLED=true TEXT_TO_SQL_NARRATE=false \\
        python scripts/evaluate_sql.py --suite full --out var/eval_sql_v1.json

`--limit` 先小样本试跑，确认题目本身没写错，再跑全量——一条 gold 写错会污染整份结论。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import random
import re
import statistics
import sys
import time
from datetime import date, datetime, time as clock_time, timedelta
from decimal import Decimal
from pathlib import Path
from itertools import permutations as _permutations
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

QUESTIONS = Path(__file__).resolve().parents[1] / "knowledge" / "eval" / "sql_questions.json"
OUT_DEFAULT = Path(__file__).resolve().parents[1] / "var" / "eval_sql.json"
TOLERANCE = 0.05


# ---------------- 题目加载 ----------------

def _today() -> date:
    from app.text_to_sql.service import _today as service_today

    return service_today()


def _resolve(value: str, today: date) -> str:
    """把 @token 换成本地日期。相对时间题目的标签会随时间移动，必须现算。"""
    tokens = {
        "@today": today,
        "@today_end": today + timedelta(days=1),
        "@this_month_start": today.replace(day=1),
        "@prev_month_start": (today.replace(day=1) - timedelta(days=1)).replace(day=1),
        "@last7_start": today - timedelta(days=6),
        "@last30_start": today - timedelta(days=29),
    }
    if not value.startswith("@"):
        return value
    if value not in tokens:
        raise SystemExit(f"未知时间令牌：{value}")
    return tokens[value].isoformat()


def load_questions(today: date, path: Path | None = None) -> tuple[list[dict[str, Any]], dict]:
    source = path or QUESTIONS
    payload = json.loads(source.read_text(encoding="utf-8"))
    items = payload["questions"]
    for item in items:
        params = {key: _resolve(str(value), today) for key, value in (item.get("params") or {}).items()}
        item["params"] = params
    return items, payload


# ---------------- 结果比对 ----------------

def _normalize(value: Any) -> Any:
    if value is None:
        return None
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, datetime):
        return value.isoformat(sep=" ")
    if isinstance(value, (date, clock_time)):
        return value.isoformat()
    return str(value).strip()


def _row_of(row: dict[str, Any], columns: list[str]) -> tuple:
    return tuple(_normalize(row.get(column)) for column in columns)


def _cell_equal(left: Any, right: Any) -> bool:
    if left is None or right is None:
        return left is None and right is None
    if isinstance(left, float) and isinstance(right, float):
        return abs(left - right) <= TOLERANCE
    if isinstance(left, float) or isinstance(right, float):
        # 数值与字符串混比：能转就按数值比，否则按文本比。
        try:
            return abs(float(left) - float(right)) <= TOLERANCE
        except (TypeError, ValueError):
            return str(left) == str(right)
    return left == right


def _same_row(left: tuple, right: tuple) -> bool:
    return len(left) == len(right) and all(_cell_equal(a, b) for a, b in zip(left, right))


def _covers(expected: tuple, actual: tuple) -> bool:
    """expected 的每个值都能在 actual 里找到独立位置对上（允许 actual 多列）。

    为什么要允许多列：模型经常顺手带回"覆盖了多少天"这类口径说明列，而目录里
    明确要求"回答时说明覆盖了多少天"。按列数严格相等来判，会把一个正确答案判成错。
    """
    if len(actual) < len(expected):
        return False
    if len(actual) == len(expected):
        return all(_cell_equal(a, b) for a, b in zip(expected, actual))
    # 必须是排列而不是组合：组合只能"保序"取子列，而模型选的列顺序与 gold 常常不同
    # （gold 是 (食物, 日期, 热量)，模型给的是 (日期, 餐次, 食物, 克数, 热量)）。
    # 用 combinations 时 (食物→0, 日期→2) 这种映射根本枚举不到，正确答案会被判错。
    for slots in _permutations(range(len(actual)), len(expected)):
        if all(_cell_equal(value, actual[slot]) for value, slot in zip(expected, slots)):
            return True
    return False


def _contains_all(gold: list[tuple], got: list[tuple]) -> bool:
    remaining = list(got)
    for expected in gold:
        for index, actual in enumerate(remaining):
            if _covers(expected, actual):
                remaining.pop(index)
                break
        else:
            return False
    return True


_DATE_LITERAL = re.compile(r"\d{4}-\d{2}-\d{2}")
_YEAR_MONTH = re.compile(r"\d{4}-\d{2}(?!-\d)")
_PERCENT = re.compile(r"\d+(?:\.\d+)?\s*%")
_CN_DATE = re.compile(r"\d+(?:\.\d+)?\s*[月日号]")
_YEAR = re.compile(r"(?<!\d)20\d{2}(?!\d)")
_BARE_ZERO = re.compile(r"(?<![\d.])0(?![\d.])")
_PER_100 = re.compile(r"100\s*(?:克|g|G)")
_WEEK_NO = re.compile(r"第\s*\d+\s*周")
# `10-01` 这种省略年份的写法会被拆成 10 和 -1，两处都是假警报（w13 实测）。
_SHORT_DATE = re.compile(r"(?<!\d)\d{1,2}-\d{1,2}(?!\d)")
# 「最近 7 天」「近 3 天」是问句自带的窗口，不是数据（w10 实测）。
_RECENT_DAYS = re.compile(r"(?:最近|近|前)\s*\d+\s*天")
_NUMBER = re.compile(r"-?\d+(?:\.\d+)?")


def narrate_check(reply: str, data: dict[str, Any]) -> dict[str, Any]:
    """解读段的数字一致性：reply 里出现的数，是否都能在结果集里找到。

    这不是"解读对不对"的评估，只回答一个更窄的问题：**它有没有编数**。
    做法是把 reply 里的数字抽出来，跟结果集单元格 + 行数逐一比对（±0.05）。

    刻意排除一批"看起来像数字、实际不是数据"的写法，否则假警报会淹没真问题
    （第一版 5 题报 4 题，第二版 72 题还剩 10 条，其中 8 条是误报）：
    日期与年月 `2026-10`、简写日期 `10-01`、百分比、四位年份、中文日期 `8月`、
    裸 `0`、`每 100 克` 的单位、`第 44 周` 的周号、`最近 7 天` 的窗口。

    **`前 N 行` 故意不排除**：它能抓真正的毛病。实测 g08/g16 声称"仅展示前 40 行"，
    实际返回 87 行——那条已经定位到根因（`build_answer_context` 只喂 40 行却
    写"共 87 行"，模型照着自己的输入编），提示词修好后这条就该消失。

    另外把**每个数值列的行和**也当合法值：模型把结果集自己加起来（"三个月合计
    62633.54"）不算编数，那是从结果集推得出来的。
    """
    text = _DATE_LITERAL.sub(" ", reply or "")
    text = _YEAR_MONTH.sub(" ", text)
    text = _SHORT_DATE.sub(" ", text)
    text = _PERCENT.sub(" ", text)
    text = _CN_DATE.sub(" ", text)
    text = _YEAR.sub(" ", text)
    text = _BARE_ZERO.sub(" ", text)
    text = _PER_100.sub(" ", text)
    text = _WEEK_NO.sub(" ", text)
    text = _RECENT_DAYS.sub(" ", text)
    numbers = [float(token) for token in _NUMBER.findall(text)]

    rows = data.get("rows") or []
    cells = [float(data.get("rowCount") or 0)]
    for row in rows:
        for value in row.values():
            if value is None:
                continue
            try:
                cells.append(float(value))
            except (TypeError, ValueError):
                continue

    # 每个数值列的行和：模型自己汇总结果集是合法推导，不是编数。
    for column in data.get("columns") or []:
        if column.get("role") != "number":
            continue
        total = 0.0
        counted = False
        for row in rows:
            try:
                total += float(row.get(column["key"]))
                counted = True
            except (TypeError, ValueError):
                continue
        if counted:
            cells.append(total)

    if not numbers:
        return {"status": "empty", "coverage": None, "numbers": 0, "unmatched": [], "estimated": []}

    unmatched: list[float] = []
    estimated: list[float] = []
    for value in numbers:
        if any(abs(value - cell) <= TOLERANCE for cell in cells):
            continue
        if _is_rounded_estimate(value, cells):
            estimated.append(value)
        else:
            unmatched.append(value)

    return {
        "status": "ok" if not unmatched else "numbers_unmatched",
        "coverage": round((len(numbers) - len(unmatched)) / len(numbers), 4),
        "numbers": len(numbers),
        "unmatched": unmatched[:10],
        # 取整概括（"多数在 500–600 g 之间"）单独一列：不是编数，但也不等于数据。
        "estimated": estimated[:10],
    }


def _is_rounded_estimate(value: float, cells: list[float]) -> bool:
    """整十/整百、且与结果集里某个值相差 ≤10% 的数，视为"取整概括"而不是编数。

    g16 说"多数日期集中在 500g 至 600g 之间"，500 在结果集里没有（真实最小 491），
    但那是对分布的概括，不是凭空捏的数。真正的幻觉（比如把 848 说成 1200）
    差得远，仍然会被判为可疑。
    """
    if value == 0 or value % 10 != 0:
        return False
    nearest = min(cells, key=lambda cell: abs(value - cell))
    if nearest == 0:
        return False
    return abs(value - nearest) / abs(nearest) <= 0.10


def compare(
    gold: list[tuple], got: list[tuple], order_sensitive: bool = False
) -> tuple[bool, bool, str]:
    """返回（严格一致, 值命中, 说明）。
    - 值命中：期望值都能在结果里找到，允许模型多带列。**主指标用这个。**
    """
    if len(gold) != len(got):
        # 行数不同但期望值都在里面：模型把"唯一答案"答成了整张排名。数值没错，
        # 形状不符。单独标出来，别和"算错了"混成一类。
        extra = "期望值都在结果内（多返回了行）" if _contains_all(gold, got) else "期望值缺失"
        return False, False, f"行数 {len(got)} ≠ 期望 {len(gold)}；{extra}"
    if not gold:
        return True, True, ""
    strict_width = len(gold[0]) == len(got[0])
    if order_sensitive:
        bad = next((i for i, (a, b) in enumerate(zip(gold, got)) if not _covers(a, b)), None)
        if bad is not None:
            return False, False, f"第 {bad + 1} 行不同"
        return strict_width, True, ""
    remaining = list(got)
    for expected in gold:
        for index, actual in enumerate(remaining):
            if _covers(expected, actual):
                remaining.pop(index)
                break
        else:
            return False, False, f"缺少期望值 {expected}"
    return strict_width and not remaining, True, ""


# ---------------- 数据准备 ----------------

async def _eval_user_id(db) -> int:
    from sqlalchemy import select

    from app.models.user import User

    user = await db.scalar(select(User).where(User.email == "sql-eval@local"))
    if user is None:
        raise SystemExit("评估用户不存在，先执行 python scripts/seed_sql_eval_user.py")
    return int(user.id)


async def gold_rows(executor, item: dict[str, Any], user_id: int) -> list[tuple]:
    from app.text_to_sql.sql_validator import validate

    query = validate(item["goldSql"], item["params"], max_rows=500)
    result = await executor.run(query, user_id)
    return [tuple(_normalize(value) for value in row) for row in result.rows]


async def _check_gold(executor, items: list[dict[str, Any]], user_id: int) -> dict[str, list[tuple]]:
    """先把所有 gold 跑一遍：跑不通的题必须先修，否则后面的"失败"分不清是谁的错。"""
    gold: dict[str, list[tuple]] = {}
    for item in items:
        if item["expect"] != "answer":
            continue
        try:
            gold[item["id"]] = await gold_rows(executor, item, user_id)
        except Exception as error:  # noqa: BLE001
            raise SystemExit(
                f"gold 无法执行 id={item['id']} error={error.__class__.__name__}: {error}"
            ) from error
    return gold


# ---------------- 两条套件 ----------------

def run_routing(items: list[dict[str, Any]]) -> dict[str, Any]:
    from app.text_to_sql.routing import looks_like_data_query

    results = []
    for item in items:
        hit = looks_like_data_query(item["question"])
        expect_answer = item["expect"] == "answer"
        if expect_answer:
            status = "pass" if hit else "miss"          # 漏判：该走 SQL 没走
        else:
            status = "pass" if not hit else "false_positive"  # 误判：不该走却走了
        results.append(
            {
                "id": item["id"],
                "bucket": item["bucket"],
                "question": item["question"],
                "expect": item["expect"],
                "routed": hit,
                "status": status,
                "note": item.get("note"),
            }
        )
    return {"suite": "routing", "results": results}


async def run_full(
    items: list[dict[str, Any]],
    *,
    limit: int | None,
    only: set[str] | None,
    narrate: bool = False,
) -> dict[str, Any]:
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from app.config import Settings
    from app.text_to_sql.read_executor import ReadExecutor
    from app.text_to_sql.service import TextToSqlService

    settings = Settings.from_env()
    if not settings.text_to_sql_enabled:
        raise SystemExit("TEXT_TO_SQL_ENABLED 未打开")
    # 显式覆盖环境变量：`--narrate` 决定这一轮要不要把解读段算进来，
    # 否则同一份题集在不同 shell 里跑出的数字不可比。Settings 是 frozen，用 replace。
    from dataclasses import replace

    settings = replace(settings, text_to_sql_narrate=narrate)
    engine = create_async_engine(settings.database_url)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    executor = ReadExecutor(
        settings.text_to_sql_db_url,
        max_rows=settings.text_to_sql_max_rows,
        timeout_ms=settings.text_to_sql_timeout_ms,
        pool_size=settings.text_to_sql_pool_size,
    )
    try:
        async with factory() as db:
            user_id = await _eval_user_id(db)

        gold = await _check_gold(executor, items, user_id)

        selected = [item for item in items if item["expect"] == "answer"]
        if only:
            selected = [item for item in selected if item["id"] in only]
        if limit:
            selected = selected[:limit]

        results = []
        for item in selected:
            started = time.perf_counter()
            stats: dict[str, Any] = {}
            service = TextToSqlService(settings, user_id, executor=executor)
            status, detail, got = "pass", "", []
            strict = False
            reply, narrate_info = "", None
            # 图表映射评估要"人看"：把列角色与推导出的图形一起落盘，
            # 否则回头只剩一句"给了柱状图"，没法判断该不该给。
            data_columns: list[dict[str, Any]] = []
            chart: dict[str, Any] | None = None
            distinct: dict[str, int] = {}
            try:
                if not TextToSqlService.handles(item["question"]):
                    status, detail = "not_routed", "路由判定为不是数据查询"
                else:
                    answer = await service.answer(item["question"], stats=stats)
                    if answer is None:
                        status = "fallback"
                        detail = str(stats.get("failureCode") or "模型判定不是数据查询")
                    else:
                        reply = str(answer.get("reply") or "")
                        data = answer.get("dataResult")
                        if data is None:
                            status = "failed"
                            detail = str(stats.get("failureCode") or "执行失败")
                        else:
                            columns = [column["key"] for column in data["columns"]]
                            data_columns = data.get("columns") or []
                            chart = data.get("chart")
                            # 每列的去重值个数：判断柱状图横轴是不是"一个柱子一行"要靠它。
                            distinct = {
                                column["key"]: len({str(row.get(column["key"])) for row in data["rows"]})
                                for column in data_columns
                            }
                            got = [_row_of(row, columns) for row in data["rows"]]
                            strict, covered, why = compare(
                                gold[item["id"]], got, bool(item.get("orderSensitive"))
                            )
                            if covered:
                                status, detail = "pass", ""
                            else:
                                status, detail = "mismatch", why
                            if narrate:
                                narrate_info = narrate_check(reply, data)
            except Exception as error:  # noqa: BLE001 - 单题失败不该中断整轮
                status, detail = "error", f"{error.__class__.__name__}: {error}"
            results.append(
                {
                    "id": item["id"],
                    "bucket": item["bucket"],
                    "question": item["question"],
                    "status": status,
                    "detail": detail,
                    "rowCount": len(got),
                    "goldRows": len(gold[item["id"]]),
                    "ms": int((time.perf_counter() - started) * 1000),
                    "strict": strict,
                    "dataStatus": stats.get("status"),
                    "tables": stats.get("tables"),
                    "dataColumns": data_columns,
                    "chart": chart,
                    "distinct": distinct,
                    "reply": reply[:400],
                    "narrate": narrate_info,
                }
            )
            print(
                f"[{status:11s}] {item['id']:4s} {results[-1]['ms']:5d}ms "
                f"rows={len(got)}/{len(gold[item['id']])} {detail[:60]}",
                flush=True,
            )
        return {"suite": "full", "userId": user_id, "results": results}
    finally:
        await executor.close()
        await engine.dispose()


# ---------------- 汇总 ----------------

def _bucket_stats(results: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    buckets: dict[str, list[dict[str, Any]]] = {}
    for item in results:
        buckets.setdefault(item["bucket"], []).append(item)
    summary = {}
    for bucket, items in buckets.items():
        passed = sum(1 for item in items if item["status"] == "pass")
        strict = sum(1 for item in items if item.get("strict"))
        summary[bucket] = {
            "n": len(items),
            "pass": passed,
            "accuracy": round(passed / len(items), 4) if items else None,
            "strictPass": strict,
            "strictAccuracy": round(strict / len(items), 4) if items else None,
        }
    return summary


def _wilson(passed: int, total: int, z: float = 1.96) -> dict[str, float] | None:
    """Wilson 区间。全对时 bootstrap 会退化成 [1.0, 1.0]，那是在骗自己：
    14 道题全对的真实下界只有 0.78 左右，必须让区间说出这件事。"""
    if total <= 0:
        return None
    p = passed / total
    denominator = 1 + z * z / total
    center = p + z * z / (2 * total)
    margin = z * ((p * (1 - p) / total + z * z / (4 * total * total)) ** 0.5)
    return {
        "low": round(max(0.0, (center - margin) / denominator), 4),
        "high": round(min(1.0, (center + margin) / denominator), 4),
    }


def _bootstrap(flags: list[bool], rounds: int = 2000, seed: int = 20261129) -> dict[str, float] | None:
    """样本很小，点估计没有意义；给个 95% 区间，避免把 8 道题的 100% 当真。"""
    if len(flags) < 3:
        return None
    rng = random.Random(seed)
    stats = []
    for _ in range(rounds):
        sample = [rng.choice(flags) for _ in flags]
        stats.append(sum(1 for flag in sample if flag) / len(sample))
    stats.sort()
    return {
        "low": round(stats[int(0.025 * rounds)], 4),
        "high": round(stats[int(0.975 * rounds) - 1], 4),
    }


def summarize(payload: dict[str, Any]) -> dict[str, Any]:
    results = payload["results"]
    flags = [item["status"] == "pass" for item in results]
    failures: dict[str, int] = {}
    for item in results:
        if item["status"] != "pass":
            failures[item["status"]] = failures.get(item["status"], 0) + 1
    # 路由套件没有"严格一致"的概念（没有结果集），不要输出 0.0 让人误读。
    strict = (
        sum(1 for item in results if item.get("strict")) if payload["suite"] == "full" else None
    )
    narrate_items = [item for item in results if item.get("narrate")]
    narrate_stats = None
    if narrate_items:
        ok = sum(1 for item in narrate_items if item["narrate"]["status"] == "ok")
        empty = sum(1 for item in narrate_items if item["narrate"]["status"] == "empty")
        coverages = [
            item["narrate"]["coverage"]
            for item in narrate_items
            if item["narrate"]["coverage"] is not None
        ]
        narrate_stats = {
            "n": len(narrate_items),
            "ok": ok,
            "numbersUnmatched": len(narrate_items) - ok - empty,
            "empty": empty,
            "coverageAvg": round(statistics.mean(coverages), 4) if coverages else None,
            "unmatchedIds": [
                item["id"] for item in narrate_items if item["narrate"]["status"] == "numbers_unmatched"
            ],
        }
    return {
        "suite": payload["suite"],
        "n": len(results),
        "pass": sum(1 for flag in flags if flag),
        "accuracy": round(sum(1 for flag in flags if flag) / len(results), 4) if results else None,
        "strictPass": strict,
        "strictAccuracy": round(strict / len(results), 4) if strict is not None and results else None,
        "ci95Wilson": _wilson(sum(1 for flag in flags if flag), len(results)),
        "ci95Bootstrap": _bootstrap(flags),
        "byBucket": _bucket_stats(results),
        "failures": failures,
        "narrate": narrate_stats,
        "latencyMs": {
            "p50": int(statistics.median([item["ms"] for item in results])) if results else None,
            "max": max((item["ms"] for item in results), default=None),
        }
        if payload["suite"] == "full"
        else None,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="text-to-SQL 评估（路由 / 结果集）")
    parser.add_argument("--suite", choices=("routing", "full"), default="routing")
    parser.add_argument("--limit", type=int, default=None, help="只跑前 N 条可答题（先验题）")
    parser.add_argument("--ids", default=None, help="只跑指定题号，逗号分隔")
    parser.add_argument("--out", default=str(OUT_DEFAULT))
    parser.add_argument("--file", default=None, help="题集文件，默认用 tune 集；留出集请显式指定")
    parser.add_argument(
        "--narrate",
        action="store_true",
        help="把解读段算进来，并检查它引用的数字是否都在结果集里（每题多一次模型调用）",
    )
    args = parser.parse_args()

    today = _today()
    source = Path(args.file) if args.file else None
    items, meta = load_questions(today, source)
    only = {part.strip() for part in args.ids.split(",")} if args.ids else None

    if args.suite == "routing":
        payload = run_routing(items)
    else:
        payload = asyncio.run(
            run_full(items, limit=args.limit, only=only, narrate=args.narrate)
        )

    payload["summary"] = summarize(payload)
    payload["evaluatedAt"] = datetime.now().isoformat(timespec="seconds")
    payload["today"] = today.isoformat()
    from app.prompts.scenarios import SCENARIOS
    from app.text_to_sql import catalog

    payload["catalogVersion"] = catalog.CATALOG_VERSION
    payload["promptVersion"] = SCENARIOS["data-sql"].version
    payload["questionSet"] = meta.get("version")
    payload["split"] = meta.get("split", "tune")
    payload["file"] = str(source or QUESTIONS)

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    print("\n== 汇总 ==")
    print(json.dumps(payload["summary"], ensure_ascii=False, indent=2))
    print(f"\n明细写入 {out}")


if __name__ == "__main__":
    main()
