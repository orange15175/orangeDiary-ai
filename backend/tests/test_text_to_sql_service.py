"""服务层行为：开关、降级与"失败不冒充空结果"。

这里用假执行器，不连数据库——真实隔离由 tests/integration 覆盖，两者不要混。
"""

import asyncio
import dataclasses
import unittest
from datetime import date
from decimal import Decimal
from unittest import mock

from app.config import Settings
from app.text_to_sql import catalog
from app.text_to_sql import service as text_to_sql_service
from app.text_to_sql.generator import QueryPlan
from app.text_to_sql.read_executor import ExecuteError, QueryResult

BASE = Settings.from_env()
RO_URL = "mysql+asyncmy://ro:pw@127.0.0.1:3306/calorie_tracker"


def settings(**overrides):
    base = dataclasses.replace(
        BASE, text_to_sql_enabled=True, text_to_sql_db_url=RO_URL, text_to_sql_narrate=False
    )
    return dataclasses.replace(base, **overrides)


class FakeExecutor:
    def __init__(self, result=None, error=None):
        self.result = result
        self.error = error
        self.calls = []

    async def run(self, query, user_id):
        self.calls.append((query.sql, user_id))
        if self.error:
            raise self.error
        return self.result


def run(coro):
    return asyncio.run(coro)


class AvailabilityTests(unittest.TestCase):
    def test_flag_and_dsn_are_both_required(self):
        self.assertFalse(text_to_sql_service.available(settings(text_to_sql_enabled=False)))
        self.assertFalse(text_to_sql_service.available(settings(text_to_sql_db_url="  ")))
        self.assertTrue(text_to_sql_service.available(settings()))

    def test_disabled_service_returns_none_without_calling_model(self):
        with mock.patch.object(text_to_sql_service.generator, "generate") as generate:
            result = run(
                text_to_sql_service.TextToSqlService(settings(text_to_sql_enabled=False), 56).answer(
                    "我最近一周热量最高是哪天"
                )
            )
        self.assertIsNone(result)
        generate.assert_not_called()


class AnswerTests(unittest.TestCase):
    def test_success_builds_data_result(self):
        plan = QueryPlan(
            sql="SELECT record_date, SUM(kcal) AS kcal FROM analytics_diet",
            params={},
            assumptions=["左闭右开"],
        )
        executor = FakeExecutor(
            result=QueryResult(
                columns=("record_date", "kcal"),
                rows=[(date(2026, 11, 1), Decimal("1832.5"))],
                truncated=False,
                elapsed_ms=7,
            )
        )
        with mock.patch.object(
            text_to_sql_service.generator, "generate", mock.AsyncMock(return_value=plan)
        ):
            answer = run(
                text_to_sql_service.TextToSqlService(settings(), 56, executor=executor).answer(
                    "上个月我哪天的热量最高"
                )
            )
        self.assertIsNotNone(answer)
        self.assertEqual(answer["dataResult"]["status"], "ok")
        self.assertEqual(answer["dataResult"]["rows"][0]["kcal"], 1832.5)
        # 版本号要跟着目录内容变，但测试不该跟着改：断言"用的是当前目录版本"，
        # 再加一条格式约束，防止有人写成无意义的字符串。
        self.assertEqual(answer["dataQuery"]["catalogVersion"], catalog.CATALOG_VERSION)
        self.assertRegex(catalog.CATALOG_VERSION, r"^\d{4}-\d{2}-\d{2}\.\d+$")
        self.assertTrue(answer["reply"])
        self.assertEqual(executor.calls[0][1], 56, "user_id 必须由服务端注入")

    def test_unsupported_plan_falls_back(self):
        from app.text_to_sql.generator import PlanError

        with mock.patch.object(
            text_to_sql_service.generator,
            "generate",
            mock.AsyncMock(side_effect=PlanError("unsupported", "与个人数据无关")),
        ):
            answer = run(
                text_to_sql_service.TextToSqlService(settings(), 56, executor=FakeExecutor()).answer(
                    "最近热量最高是哪天"
                )
            )
        self.assertIsNone(answer, "不是数据查询时应该回到原链路，而不是回一句错误")

    def test_execution_failure_is_not_reported_as_empty(self):
        plan = QueryPlan(sql="SELECT record_date FROM analytics_diet", params={})
        executor = FakeExecutor(error=ExecuteError("timeout", "查询超时"))
        with mock.patch.object(
            text_to_sql_service.generator, "generate", mock.AsyncMock(return_value=plan)
        ):
            answer = run(
                text_to_sql_service.TextToSqlService(settings(), 56, executor=executor).answer(
                    "上个月我哪天的热量最高"
                )
            )
        self.assertIsNotNone(answer)
        self.assertIsNone(answer["dataResult"])
        self.assertIn("没有成功", answer["reply"])


if __name__ == "__main__":
    unittest.main()
