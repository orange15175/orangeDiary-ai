"""模型场景封装：生成查询计划、解读已执行结果。

模型输出一律视为**不可信输入**：JSON 结构要逐字段校验，日期区间要重新算一遍，
SQL 还要过 AST 白名单。这里不做任何"模型说了算"的例外。
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any

from app.prompts.data_query_prompt import build_answer_context, build_sql_context
from app.services.model_gateway import ModelGateway
from app.text_to_sql import catalog

# 查询窗口上限：一年。再长就不是"看看最近数据"，而是导出，结果也没有意义。
MAX_WINDOW_DAYS = 366
MIN_QUERY_DATE = date(2020, 1, 1)
_CHART_HINTS = {"line", "bar", "table", "none"}


class PlanError(Exception):
    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(message)


@dataclass(frozen=True)
class QueryPlan:
    sql: str
    params: dict[str, Any] = field(default_factory=dict)
    assumptions: list[str] = field(default_factory=list)
    chart_hint: str | None = None


def _extract_json(text: str) -> dict[str, Any]:
    cleaned = text.strip()
    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", cleaned, flags=re.IGNORECASE)
    try:
        payload = json.loads(cleaned)
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", cleaned, flags=re.DOTALL)
        if not match:
            raise PlanError("bad_json", "模型没有返回 JSON") from None
        try:
            payload = json.loads(match.group(0))
        except json.JSONDecodeError as error:
            raise PlanError("bad_json", "模型返回的 JSON 无法解析") from error
    if not isinstance(payload, dict):
        raise PlanError("bad_json", "模型返回的不是 JSON 对象")
    return payload


def validate_window(params: dict[str, Any], today: date) -> dict[str, Any]:
    """日期由后端重新验证，不信任模型给的区间。"""
    start, end = params.get("start_date"), params.get("end_date")

    def parse(value: Any, label: str) -> date:
        if isinstance(value, date):
            return value
        if not isinstance(value, str):
            raise PlanError("bad_window", f"{label} 必须是 ISO 日期字符串")
        try:
            return date.fromisoformat(value)
        except ValueError as error:
            raise PlanError("bad_window", f"{label} 不是合法日期") from error

    if start is not None or end is not None:
        # 单日查询的两种等价写法都要认：模型常写 `record_date = :start_date` 只给开始，
        # 或者把起止都写成同一天。以前要求"必须同时给且 end > start"，实测直接把
        # "8月10号我吃了什么"整题判死（plan:bad_window），用户看到的是回落成普通聊天。
        if start is None:
            single = parse(end, "end_date")
            start_at, end_at = single, single + timedelta(days=1)
        elif end is None:
            start_at = parse(start, "start_date")
            end_at = start_at + timedelta(days=1)
        else:
            start_at, end_at = parse(start, "start_date"), parse(end, "end_date")
            if end_at < start_at:
                raise PlanError("bad_window", "结束日期不能早于开始日期")
            if end_at == start_at:
                end_at = start_at + timedelta(days=1)
        if (end_at - start_at).days > MAX_WINDOW_DAYS:
            raise PlanError("bad_window", "查询区间超过一年")
        if start_at < MIN_QUERY_DATE:
            raise PlanError("bad_window", "开始日期超出可用范围")
        if end_at > today + timedelta(days=1):
            raise PlanError("bad_window", "结束日期超出今天")
        params = {**params, "start_date": start_at.isoformat(), "end_date": end_at.isoformat()}
    return params


def parse_plan(content: str, *, today: date) -> QueryPlan:
    payload = _extract_json(content)
    if "unsupported" in payload:
        reason = str(payload.get("unsupported") or "").strip()
        raise PlanError("unsupported", reason[:200] or "该问题暂不支持数据查询")

    sql = payload.get("sql")
    if not isinstance(sql, str) or not sql.strip():
        raise PlanError("bad_plan", "模型没有给出 SQL")

    raw_params = payload.get("params") or {}
    if not isinstance(raw_params, dict):
        raise PlanError("bad_plan", "params 必须是对象")
    params = validate_window(dict(raw_params), today)

    assumptions = payload.get("assumptions") or []
    if not isinstance(assumptions, list):
        assumptions = []
    assumptions = [str(item)[:200] for item in assumptions[:5] if str(item).strip()]

    hint = payload.get("chart_hint")
    hint = hint if isinstance(hint, str) and hint in _CHART_HINTS else None
    return QueryPlan(sql=sql.strip(), params=params, assumptions=assumptions, chart_hint=hint)


async def generate(settings, question: str, *, today: date) -> QueryPlan:
    context = build_sql_context(
        today=today.isoformat(),
        min_date=MIN_QUERY_DATE.isoformat(),
        catalog_text=catalog.describe_for_prompt(),
        metrics_text=catalog.describe_metrics(),
        question=question,
    )
    body = {
        "model": "data-sql",
        "messages": [{"role": "user", "content": context}],
        "response_format": {"type": "json_object"},
    }
    result = await ModelGateway(settings).execute(body, "")
    message = (result.get("choices") or [{}])[0].get("message") or {}
    return parse_plan(message.get("content") or "", today=today)


async def generate_change(settings, question: str, *, today: date):
    """生成变更计划。返回 `change_plan.ChangePlan`。

    放在这里而不是 change_plan 里，是为了让"模型调用"集中在一个文件；
    解析与安全校验留在 change_plan，两者都能单独测。
    """
    from app.prompts.data_query_prompt import build_change_context
    from app.text_to_sql.change_plan import parse_change_plan

    context = build_change_context(
        today=today.isoformat(),
        min_date=MIN_QUERY_DATE.isoformat(),
        catalog_text=catalog.describe_for_prompt(),
        metrics_text=catalog.describe_metrics(),
        question=question,
    )
    body = {
        "model": "data-change",
        "messages": [{"role": "user", "content": context}],
        "response_format": {"type": "json_object"},
    }
    result = await ModelGateway(settings).execute(body, "")
    message = (result.get("choices") or [{}])[0].get("message") or {}
    return parse_change_plan(message.get("content") or "", today=today)


async def narrate(settings, question: str, result: dict[str, Any], assumptions: list[str]) -> str:
    body = {
        "model": "data-answer",
        "messages": [
            {"role": "user", "content": build_answer_context(question, result, assumptions)}
        ],
    }
    payload = await ModelGateway(settings).execute(body, "")
    message = (payload.get("choices") or [{}])[0].get("message") or {}
    return (message.get("content") or "").strip()
