"""编排：目录 → 生成 → 校验 → 只读执行 → DTO → 解读。

失败策略分两类，不要混：

- **"这不是数据查询"**（模型说 unsupported、SQL 不合规）：返回 None，让调用方回落到
  原来的聊天链路。用户不该因为一句普通问题看到"查询失败"。
- **"是数据查询但没跑成"**（超时、结果过大）：返回带说明的回复，不冒充空结果。
  把失败说成"没有记录"是最坏的一种错误。
"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import date
from typing import Any

from app.services.model_gateway import ModelFailure
from app.text_to_sql import catalog, generator, result_builder
from app.text_to_sql.generator import PlanError
from app.text_to_sql.read_executor import ExecuteError, ReadExecutor
from app.text_to_sql.routing import looks_like_data_query
from app.text_to_sql.sql_validator import SqlValidationError, validate

log = logging.getLogger(__name__)

_EXECUTORS: dict[tuple[Any, ...], ReadExecutor] = {}
_LOCK = asyncio.Lock()


def available(settings) -> bool:
    """开关打开**且**配了只读连接串。没有只读账号就等于没有隔离，不允许降级。"""
    return bool(settings.text_to_sql_enabled and settings.text_to_sql_db_url.strip())


async def _executor_for(settings) -> ReadExecutor:
    key = (
        settings.text_to_sql_db_url,
        settings.text_to_sql_max_rows,
        settings.text_to_sql_timeout_ms,
        settings.text_to_sql_pool_size,
    )
    executor = _EXECUTORS.get(key)
    if executor is not None:
        return executor
    async with _LOCK:
        executor = _EXECUTORS.get(key)
        if executor is None:
            executor = ReadExecutor(
                settings.text_to_sql_db_url,
                max_rows=settings.text_to_sql_max_rows,
                timeout_ms=settings.text_to_sql_timeout_ms,
                pool_size=settings.text_to_sql_pool_size,
            )
            _EXECUTORS[key] = executor
    return executor


def _ms(since: float) -> int:
    return max(0, int((time.perf_counter() - since) * 1000))


def _prompt_version(scene: str = "data-sql") -> str:
    """生成场景的提示词版本。改了提示词版本号就该变，追踪里才对得上。

    变更分支要用自己的版本：以前它取的是 `data-sql` 的版本，
    trace 里同一列既是查询又是变更的版本号，排查时分不清是哪套提示词的问题。
    """
    from app.prompts.scenarios import SCENARIOS

    scenario = SCENARIOS.get(scene)
    return getattr(scenario, "version", None) or "unknown"


def _today() -> date:
    try:
        from zoneinfo import ZoneInfo

        from datetime import datetime

        return datetime.now(ZoneInfo("Asia/Shanghai")).date()
    except Exception:  # noqa: BLE001 - 时区库缺失时退回本机日期，不阻断查询
        return date.today()


def _fallback_text(data: dict[str, Any]) -> str:
    if data["status"] == "empty":
        return "这段时间没有符合条件的记录。"
    if data["status"] == "truncated":
        return f"结果较多，这里只展示前 {data['rowCount']} 行。"
    return f"已查询到 {data['rowCount']} 行结果，见下方表格。"


class TextToSqlService:
    def __init__(self, settings, user_id: int, *, executor: ReadExecutor | None = None) -> None:
        self._settings = settings
        self._user_id = int(user_id)
        self._executor = executor

    @staticmethod
    def handles(message: str) -> bool:
        return looks_like_data_query(message)

    async def answer(
        self, question: str, *, stats: dict[str, Any] | None = None
    ) -> dict[str, Any] | None:
        """返回回复与结果 DTO；返回 None 表示"这不是数据查询，回落到原链路"。

        `stats` 是可选的可变字典，用来把阶段性指标交回调用方写进追踪表。之所以用
        出参而不是返回值：中途放弃（模型说 unsupported、SQL 不合规）时也要留下指标，
        而那时函数体必须返回 None 让调用方回退。把这两件事挤进同一个返回值，
        迟早会把"没查询"和"查询失败"混成一件事。
        """
        if not available(self._settings):
            return None
        started = time.perf_counter()
        info = stats if stats is not None else {}
        info.update(
            {
                "kind": "query",
                "catalogVersion": catalog.CATALOG_VERSION,
                "promptVersion": _prompt_version(),
            }
        )
        try:
            plan = await generator.generate(self._settings, question, today=_today())
            info["generateMs"] = _ms(started)
            query = validate(
                plan.sql,
                plan.params,
                max_rows=self._settings.text_to_sql_max_rows,
            )
            info["tables"] = ",".join(query.tables)
        except (PlanError, SqlValidationError) as error:
            code = getattr(error, "code", "invalid")
            log.info(
                "TEXT_TO_SQL_SKIP code=%s detail=%s",
                code,
                getattr(error, "message", ""),
            )
            # unsupported = 模型认为不是数据问题；validation = 认为是的但 SQL 不合规。
            # 两者在评估里是不同的失败类，不能归成同一个"路由没命中"。
            info.update(
                {
                    "status": "unsupported" if code == "unsupported" else "invalid",
                    "failureCode": f"plan:{code}",
                    "generateMs": _ms(started),
                }
            )
            return None
        except ModelFailure as error:
            log.info("TEXT_TO_SQL_SKIP code=model_failure detail=%s", error.code)
            info.update(
                {"status": "failed", "failureCode": f"model:{error.code}", "generateMs": _ms(started)}
            )
            return None

        executor = self._executor or await _executor_for(self._settings)
        exec_started = time.perf_counter()
        try:
            result = await executor.run(query, self._user_id)
        except ExecuteError as error:
            log.warning("TEXT_TO_SQL_FAIL code=%s", error.code)
            info.update(
                {
                    "status": "failed",
                    "failureCode": f"exec:{error.code}",
                    "executeMs": _ms(exec_started),
                }
            )
            return {
                "reply": "这次数据查询没有成功（超时或结果过大），可以缩小时间范围再试一次。",
                "dataResult": None,
            }
        info["executeMs"] = _ms(exec_started)

        data = result_builder.build(result, assumptions=plan.assumptions, sql=query.sql)
        reply = await self._narrate(question, data, plan.assumptions)
        info.update({"status": data["status"], "rowCount": data["rowCount"]})
        log.info(
            "TEXT_TO_SQL ok rows=%s truncated=%s elapsedMs=%d totalMs=%d catalog=%s tables=%s",
            data["rowCount"],
            data["truncated"],
            data["elapsedMs"],
            int((time.perf_counter() - started) * 1000),
            catalog.CATALOG_VERSION,
            ",".join(query.tables),
        )
        return {
            "reply": reply,
            "dataResult": data,
            "dataQuery": {
                "catalogVersion": catalog.CATALOG_VERSION,
                "tables": list(query.tables),
                "assumptions": plan.assumptions,
            },
        }

    async def _narrate(self, question: str, data: dict[str, Any], assumptions: list[str]) -> str:
        if not self._settings.text_to_sql_narrate:
            return _fallback_text(data)
        try:
            text = await generator.narrate(self._settings, question, data, assumptions)
        except Exception as error:  # noqa: BLE001 - 解读失败不能吞掉已经拿到的数据
            log.info("TEXT_TO_SQL_NARRATE_FALLBACK error=%s", error.__class__.__name__)
            return _fallback_text(data)
        if not text:
            return _fallback_text(data)
        return text


async def close_executors() -> None:
    """进程退出/测试结束时释放连接池。"""
    async with _LOCK:
        executors = list(_EXECUTORS.values())
        _EXECUTORS.clear()
    for executor in executors:
        await executor.close()
