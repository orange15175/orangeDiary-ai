"""语义目录、生成契约与结果 DTO。

目录是安全边界的一部分：模型只能看到这里声明过的东西，所以目录本身也要有测试——
少写一个字段会让查询失败，多写一个底表名会把不该暴露的结构送进提示词。
"""

import unittest
from datetime import date
from decimal import Decimal

from app.text_to_sql import catalog, result_builder
from app.text_to_sql.generator import PlanError, parse_plan
from app.text_to_sql.read_executor import QueryResult

TODAY = date(2026, 11, 29)


class CatalogTests(unittest.TestCase):
    def test_only_authorised_views_are_declared(self):
        names = catalog.allowed_table_names()
        self.assertEqual(names, {"analytics_diet", "analytics_food"})
        self.assertNotIn("diet_record", names)
        self.assertNotIn("food_item", names)

    def test_prompt_never_mentions_base_tables(self):
        text = catalog.describe_for_prompt()
        self.assertNotIn("diet_record", text)
        self.assertNotIn("food_item", text)
        self.assertIn("analytics_diet", text)

    def test_every_column_is_declared_and_snake_case(self):
        seen = set()
        for table in catalog.TABLES:
            for column in table.columns:
                self.assertRegex(column.name, r"^[a-z][a-z0-9_]*$")
                key = f"{table.name}.{column.name}"
                self.assertNotIn(key, seen)
                seen.add(key)
                self.assertTrue(column.title)

    def test_user_scoped_flags(self):
        self.assertTrue(catalog.DIET.user_scoped)
        self.assertFalse(catalog.FOOD.user_scoped)

    def test_metrics_stay_in_catalog_not_in_prompt(self):
        metrics = catalog.describe_metrics()
        self.assertIn("COUNT(DISTINCT record_date)", metrics)
        self.assertIn("YEARWEEK", metrics)

    def test_output_precision_is_declared_first(self):
        # a11 那类平均值题模型自己取整到整数，与 gold 差 0.4。
        # 精度必须是全局第一条口径，不能只写在"平均每天"那一条里。
        metrics = catalog.describe_metrics()
        self.assertTrue(metrics.splitlines()[0].startswith("- 输出精度"))
        self.assertIn("ROUND(值, 2)", metrics)


class PlanParsingTests(unittest.TestCase):
    def test_plain_and_fenced_json(self):
        payload = (
            '{"sql": "SELECT record_date FROM analytics_diet", "params": {}, '
            '"assumptions": ["左闭右开"], "chart_hint": "line"}'
        )
        plan = parse_plan(payload, today=TODAY)
        self.assertEqual(plan.chart_hint, "line")
        fenced = "```json\n" + payload + "\n```"
        self.assertEqual(parse_plan(fenced, today=TODAY).sql, plan.sql)

    def test_unsupported_is_not_an_error_state(self):
        with self.assertRaises(PlanError) as ctx:
            parse_plan('{"unsupported": "与个人饮食数据无关"}', today=TODAY)
        self.assertEqual(ctx.exception.code, "unsupported")

    def test_invalid_json(self):
        with self.assertRaises(PlanError) as ctx:
            parse_plan("我觉得应该按周统计", today=TODAY)
        self.assertEqual(ctx.exception.code, "bad_json")

    def test_window_is_revalidated_by_backend(self):
        def params(start, end):
            return (
                '{"sql": "SELECT 1", "params": {"start_date": "%s", "end_date": "%s"}}' % (start, end)
            )

        with self.assertRaises(PlanError) as ctx:
            parse_plan(params("2026-11-02", "2026-11-01"), today=TODAY)
        self.assertEqual(ctx.exception.code, "bad_window")
        with self.assertRaises(PlanError):
            parse_plan(params("2024-01-01", "2026-01-01"), today=TODAY)  # 超过一年
        with self.assertRaises(PlanError):
            parse_plan(params("2026-11-01", "2026-12-31"), today=TODAY)  # 超过今天
    def test_single_day_window_is_accepted(self):
        """单日查询的两种写法都要认。

        实测缺陷：模型写 `record_date = :start_date`（只给开始）或起止同一天时，
        原来直接抛 bad_window，"8月10号我吃了什么"整题回落成普通聊天。
        单日归一成 [d, d+1) 右开区间，语义与 SQL 里的 `=` / `>=`+`<` 都相容。
        """
        only_start = parse_plan(
            '{"sql": "SELECT 1", "params": {"start_date": "2026-11-01"}}', today=TODAY
        )
        self.assertEqual(only_start.params, {"start_date": "2026-11-01", "end_date": "2026-11-02"})
        same_day = parse_plan(
            '{"sql": "SELECT 1", "params": {"start_date": "2026-11-01", "end_date": "2026-11-01"}}',
            today=TODAY,
        )
        self.assertEqual(same_day.params["end_date"], "2026-11-02")
        only_end = parse_plan(
            '{"sql": "SELECT 1", "params": {"end_date": "2026-11-05"}}', today=TODAY
        )
        self.assertEqual(only_end.params, {"start_date": "2026-11-05", "end_date": "2026-11-06"})

    def test_valid_window_is_normalised(self):
        plan = parse_plan(
            '{"sql": "SELECT 1", "params": {"start_date": "2026-11-01", "end_date": "2026-11-29"}}',
            today=TODAY,
        )
        self.assertEqual(plan.params["start_date"], "2026-11-01")

    def test_assumptions_and_hint_are_capped(self):
        plan = parse_plan(
            '{"sql": "SELECT 1", "assumptions": ["a", "b", "c", "d", "e", "f"], "chart_hint": "pie"}',
            today=TODAY,
        )
        self.assertEqual(len(plan.assumptions), 5)
        self.assertIsNone(plan.chart_hint)


class ResultBuilderTests(unittest.TestCase):
    def test_aggregate_aliases_get_chinese_titles(self):
        # 模型给聚合列起名是自由的，原样当下划线英文列头会像没做完的半成品。
        result = QueryResult(
            columns=("food_name", "total_kcal", "pct"),
            rows=[("米饭", Decimal("812"), Decimal("48.93")), ("鸡腿", Decimal("292"), Decimal("17.59"))],
            truncated=False,
            elapsed_ms=5,
        )
        titles = {column["key"]: (column["title"], column["unit"]) for column in result_builder.build(result)["columns"]}
        self.assertEqual(titles["food_name"], ("食物名称", None))
        self.assertEqual(titles["total_kcal"], ("总热量", "kcal"))
        self.assertEqual(titles["pct"], ("占比", "%"))

    def test_unknown_derived_alias_keeps_original_name(self):
        # 猜不出来就保持原名：宁可露出 total_score，也不要把两列不同含义都叫"热量"。
        result = QueryResult(
            columns=("food_name", "total_score"),
            rows=[("米饭", 1.5), ("鸡腿", 0.8)],
            truncated=False,
            elapsed_ms=5,
        )
        titles = {column["key"]: column["title"] for column in result_builder.build(result)["columns"]}
        self.assertEqual(titles["total_score"], "total_score")

    def test_decimal_becomes_float_and_null_stays_null(self):
        result = QueryResult(
            columns=("record_date", "kcal"),
            rows=[(date(2026, 11, 1), Decimal("1832.4567")), (date(2026, 11, 2), None)],
            truncated=False,
            elapsed_ms=12,
        )
        data = result_builder.build(result, assumptions=["左闭右开"], sql="SELECT 1")
        self.assertEqual(data["rows"][0]["kcal"], 1832.4567)
        self.assertIsNone(data["rows"][1]["kcal"], "NULL 不能被补成 0")
        self.assertEqual(data["chart"]["type"], "line")
        self.assertEqual(data["status"], "ok")

    def test_category_chart_and_no_chart(self):
        result = QueryResult(
            columns=("meal_type", "kcal"),
            rows=[("breakfast", 500.0), ("lunch", 800.0)],
            truncated=False,
            elapsed_ms=5,
        )
        self.assertEqual(result_builder.build(result).pop("chart")["type"], "bar")

        single = QueryResult(columns=("kcal",), rows=[(100.0,)], truncated=False, elapsed_ms=1)
        self.assertIsNone(result_builder.build(single)["chart"])

    def test_single_row_with_date_is_not_a_chart(self):
        # 一个点的折线图会被读成"那天摄入很低"，其实只是"只有一个答案"。
        result = QueryResult(
            columns=("record_date", "total_kcal"),
            rows=[(date(2026, 8, 14), 2380.0)],
            truncated=False,
            elapsed_ms=2,
        )
        self.assertIsNone(result_builder.build(result)["chart"])

    def test_picked_days_use_bar_not_line(self):
        # 最高的三天彼此不相邻，折线会暗示"中间那些天也在下降"。
        result = QueryResult(
            columns=("record_date", "total_kcal"),
            rows=[
                (date(2026, 8, 14), 2380.0),
                (date(2026, 9, 2), 2310.0),
                (date(2026, 10, 21), 2290.0),
            ],
            truncated=False,
            elapsed_ms=2,
        )
        chart = result_builder.build(result)["chart"]
        self.assertEqual(chart["type"], "bar")
        self.assertEqual(chart["x"], "record_date")

    def test_same_day_records_do_not_get_a_chart(self):
        # 同一天多条记录时横轴重复，折线来回折返。
        result = QueryResult(
            columns=("record_date", "kcal"),
            rows=[
                (date(2026, 10, 1), 300.0),
                (date(2026, 10, 1), 520.0),
                (date(2026, 10, 2), 700.0),
            ],
            truncated=False,
            elapsed_ms=2,
        )
        self.assertIsNone(result_builder.build(result)["chart"])

    def test_long_series_with_gaps_is_still_a_line(self):
        # 90 天里缺几天不改变"看趋势"的读法，不能因此退回柱状。
        import datetime as _dt

        start = _dt.date(2026, 8, 1)
        days = [start + _dt.timedelta(days=offset) for offset in range(20) if offset not in (3, 7)]
        result = QueryResult(
            columns=("record_date", "total_kcal"),
            rows=[(day, 1800.0) for day in days],
            truncated=False,
            elapsed_ms=2,
        )
        self.assertEqual(result_builder.build(result)["chart"]["type"], "line")

    def test_empty_and_truncated_status(self):
        empty = QueryResult(columns=("record_date", "kcal"), rows=[], truncated=False, elapsed_ms=3)
        built = result_builder.build(empty)
        self.assertEqual(built["status"], "empty")
        self.assertIsNone(built["chart"])

        truncated = QueryResult(
            columns=("record_date", "kcal"), rows=[(date(2026, 11, 1), 1.0)], truncated=True, elapsed_ms=3
        )
        self.assertEqual(result_builder.build(truncated)["status"], "truncated")


class AnswerContextTests(unittest.TestCase):
    """解读段只喂前 40 行，表头却写全量行数——这个矛盾曾让模型编出"仅展示前 40 行"。"""

    def _context(self, rows: int, *, truncated: bool = False) -> str:
        from app.prompts.data_query_prompt import build_answer_context

        payload = {
            "status": "ok",
            "rowCount": rows,
            "truncated": truncated,
            "columns": [{"key": "record_date", "title": "日期", "role": "date"}],
            "rows": [{"record_date": f"2026-08-{(i % 28) + 1:02d}", "kcal": 100.0} for i in range(rows)],
        }
        return build_answer_context("每天吃了多少", payload, [])

    def test_partial_rows_are_declared_as_sampling(self):
        text = self._context(87)
        self.assertIn("其余 47 行", text)
        self.assertNotIn("已截断", text, "只给模型看 40 行不等于结果被截断")
        self.assertIn("不要说'仅展示前 N 行'", text)

    def test_truncated_result_says_user_sees_the_same(self):
        text = self._context(200, truncated=True)
        self.assertIn("已达上限被截断", text)

    def test_small_result_has_no_sampling_note(self):
        text = self._context(3)
        self.assertNotIn("其余", text)
        self.assertNotIn("截断", text)


class AnswerPromptWordingTests(unittest.TestCase):
    """解读提示词不能把实现细节教给模型复述。

    实测：旧版第 7 条写"（表格由前端渲染）"，模型把这句括号原样转述成
    "对比图需要前端用这 7 行日期与 total_kcal 渲染"——用户看到的是内部术语。
    约束只能写成禁止项，不能把机制当说明写在规则里。
    """

    def test_prompt_does_not_teach_rendering_wording(self):
        from app.prompts.data_query_prompt import DATA_ANSWER_PROMPT

        self.assertNotIn("表格由前端渲染", DATA_ANSWER_PROMPT)
        self.assertIn("不要描述呈现方式", DATA_ANSWER_PROMPT)

    def test_prompt_forbids_leaking_column_names(self):
        from app.prompts.data_query_prompt import DATA_ANSWER_PROMPT

        self.assertIn("不要解释字段名", DATA_ANSWER_PROMPT)

    def test_truncation_rule_matches_context_note(self):
        """基础提示词不能自己要求说"仅展示前 N 行"，那会和上下文里的禁令打架。"""
        from app.prompts.data_query_prompt import DATA_ANSWER_PROMPT

        self.assertNotIn('说明"仅展示前 N 行"', DATA_ANSWER_PROMPT)
        self.assertIn("已达上限被截断", DATA_ANSWER_PROMPT)


if __name__ == "__main__":
    unittest.main()
