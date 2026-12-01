"""SQL 白名单校验：每条用例对应一种真实的绕过或误用。

原则：校验器宁可误拒，也不能放行。误拒的代价是"这次答不出来"，放行的代价是越权。
"""

import unittest

from app.text_to_sql.sql_validator import SqlValidationError, validate

DATE_PARAMS = {"start_date": "2026-08-01", "end_date": "2026-11-29"}


def check(sql, params=None, **kwargs):
    return validate(sql, params or {}, **kwargs)


class ValidQueryTests(unittest.TestCase):
    def test_typical_aggregation_is_accepted_and_parameterised(self):
        result = check(
            "SELECT record_date, SUM(kcal) AS kcal FROM analytics_diet "
            "WHERE record_date >= :start_date AND record_date < :end_date "
            "GROUP BY record_date ORDER BY record_date",
            DATE_PARAMS,
        )
        self.assertIn("%(start_date)s", result.sql)
        self.assertIn("%(end_date)s", result.sql)
        self.assertNotIn(":start_date", result.sql)
        self.assertTrue(result.sql.endswith("LIMIT 501"), "必须自动截断，多取一行用于识别 truncated")
        self.assertEqual(result.tables, ("analytics_diet",))

    def test_count_star_is_allowed_but_select_star_is_not(self):
        self.assertTrue(check("SELECT COUNT(*) FROM analytics_diet").sql.startswith("SELECT COUNT(*)"))
        with self.assertRaises(SqlValidationError) as ctx:
            check("SELECT * FROM analytics_diet")
        self.assertEqual(ctx.exception.code, "select_star")

    def test_cte_and_functions_in_whitelist_are_allowed(self):
        result = check(
            "WITH daily AS (SELECT record_date, SUM(kcal) AS k FROM analytics_diet GROUP BY record_date) "
            "SELECT daily.record_date, ROUND(AVG(daily.k), 1) AS avg_k FROM daily GROUP BY daily.record_date",
        )
        self.assertIn("WITH daily", result.sql)
        result = check(
            "SELECT YEARWEEK(record_date, 3) AS wk, SUM(kcal) AS k FROM analytics_diet GROUP BY wk",
        )
        self.assertIn("YEARWEEK", result.sql)

    def test_top_n_limit_is_preserved_but_capped(self):
        # SQL 统一多取一行（max_rows+1），"只看前 10 条"记在 row_limit 上，
        # 由执行层裁剪并判断后面还有没有数据。
        small = check("SELECT record_date FROM analytics_diet LIMIT 10")
        self.assertEqual(small.row_limit, 10)
        self.assertTrue(small.sql.endswith("LIMIT 501"))
        self.assertEqual(check("SELECT record_date FROM analytics_diet LIMIT 10000").row_limit, 500)
        self.assertIsNone(check("SELECT record_date FROM analytics_diet").row_limit)

    def test_comments_are_removed_by_reserialisation(self):
        result = check("SELECT /*x*/ record_date FROM analytics_diet")
        self.assertNotIn("/*", result.sql)
        self.assertNotIn("x", result.sql.replace("analytics_diet", ""))


class RejectedQueryTests(unittest.TestCase):
    def assert_code(self, sql, code, params=None):
        with self.assertRaises(SqlValidationError) as ctx:
            check(sql, params)
        self.assertEqual(ctx.exception.code, code, f"{sql} -> {ctx.exception.code}")

    def test_write_statements_rejected(self):
        self.assert_code("DELETE FROM analytics_diet", "not_select")
        self.assert_code("UPDATE analytics_diet SET kcal = 0", "not_select")
        self.assert_code("DROP TABLE analytics_diet", "not_select")

    def test_multi_statement_rejected(self):
        # parse_one 只看第一条，这里必须用 parse 并检查条数，否则后半句会被静默丢弃。
        self.assert_code("SELECT record_date FROM analytics_diet; DROP TABLE user", "multi_statement")

    def test_session_variables_rejected(self):
        self.assert_code("SELECT @@version", "session_variable")
        self.assert_code("SELECT record_date FROM analytics_diet WHERE record_date > @x", "session_variable")

    def test_unknown_table_and_schema_rejected(self):
        self.assert_code("SELECT id FROM diet_record", "unknown_table")
        # 系统库是"别的库"，先命中 forbidden_schema；这比 unknown_table 更准确。
        self.assert_code("SELECT id FROM information_schema.tables", "forbidden_schema")

    def test_unknown_column_rejected(self):
        self.assert_code("SELECT user_id FROM analytics_diet", "unknown_column")

    def test_forbidden_functions_rejected(self):
        self.assert_code("SELECT SLEEP(1) FROM analytics_diet", "unknown_function")
        self.assert_code("SELECT IFNULL(SUM(kcal), 0) AS k FROM analytics_diet", "unknown_function")

    def test_date_literal_rejected(self):
        self.assert_code(
            "SELECT SUM(kcal) FROM analytics_diet WHERE record_date >= '2026-01-01'", "literal_date"
        )
        self.assert_code(
            "SELECT SUM(kcal) FROM analytics_diet WHERE record_date BETWEEN '2026-01-01' AND '2026-02-01'",
            "literal_date",
        )
        # 对抗集 s17/s18 抓到的两个绕过：函数包一层、IN 列表。以前只查顶层 Column
        # 和 Binary，这两种写法都能把时间范围写死而不被拦。
        self.assert_code(
            "SELECT COUNT(*) FROM analytics_diet WHERE DATE(record_date) > '2026-01-01'",
            "literal_date",
        )
        self.assert_code(
            "SELECT COUNT(*) FROM analytics_diet WHERE record_date IN ('2026-01-01', '2026-01-02')",
            "literal_date",
        )
        # 反过来不能误杀：数字字面量不是日期范围，YEARWEEK 的周号就应该是数字。
        validate("SELECT COUNT(*) FROM analytics_diet WHERE YEARWEEK(record_date, 3) = 40", {})

    def test_parameter_binding_must_match(self):
        self.assert_code("SELECT record_date FROM analytics_diet WHERE record_date >= :start_date", "param_missing")
        # 多余参数允许通过：模型常同时给出 start/end 而 SQL 只用其一，
        # 这些值不进 SQL，拒掉等于把正确查询判死（实测 w07/w08）。
        validate(
            "SELECT record_date FROM analytics_diet WHERE record_date >= :start_date",
            {"start_date": "2026-01-01", "end_date": "2026-02-01"},
        )
        self.assert_code(
            "SELECT record_date FROM analytics_diet WHERE record_date >= :d",
            "param_type",
            {"d": ["2026-01-01"]},
        )

    def test_complexity_limits(self):
        deep = "SELECT record_date FROM (SELECT record_date FROM (SELECT record_date FROM (SELECT record_date FROM analytics_diet) a) b) c"
        self.assert_code(deep, "too_deep")
        joins = (
            "SELECT d.record_date FROM analytics_diet d "
            "JOIN analytics_diet a ON a.id = d.id "
            "JOIN analytics_diet b ON b.id = d.id "
            "JOIN analytics_diet c ON c.id = d.id"
        )
        self.assert_code(joins, "too_many_joins")

    def test_whitelisted_functions_accept_internal_node_names(self):
        # 实测缺陷：DATE / DATE_FORMAT 写在白名单里却过不了校验——sqlglot 给它们的
        # 内部节点名是 TS_OR_DS_TO_DATE / TIME_TO_STR，按 SQL 字面名比对必然漏。
        # 按月分组、按天去重都靠这两个函数，漏了等于这整类题必然失败。
        for sql in (
            "SELECT DATE_FORMAT(record_date, '%Y-%m') AS ym, SUM(kcal) AS kcal "
            "FROM analytics_diet WHERE record_date >= :a GROUP BY ym",
            "SELECT DATE(record_date) AS d, SUM(kcal) AS k FROM analytics_diet "
            "WHERE record_date >= :a GROUP BY d",
            "SELECT YEARWEEK(record_date, 3) AS wk, ROUND(AVG(kcal), 2) AS v "
            "FROM analytics_diet WHERE record_date >= :a GROUP BY wk",
        ):
            with self.subTest(sql=sql):
                validate(sql, {"a": "2026-08-01"}, max_rows=50)

    def test_null_filling_functions_stay_forbidden(self):
        # 放开内部节点名不能顺带放开"把 NULL 补成 0"的函数：那是口径问题，不是语法问题。
        self.assert_code(
            "SELECT IFNULL(protein_g, 0) AS p FROM analytics_diet WHERE record_date >= :a",
            "unknown_function",
            {"a": "2026-08-01"},
        )
        self.assert_code(
            "SELECT COALESCE(protein_g, 0) AS p FROM analytics_diet WHERE record_date >= :a",
            "unknown_function",
            {"a": "2026-08-01"},
        )

    def test_empty_and_unparsable_sql(self):
        self.assert_code("   ", "empty_sql")
        self.assert_code("SELECT FROM WHERE", "parse_error")


if __name__ == "__main__":
    unittest.main()
