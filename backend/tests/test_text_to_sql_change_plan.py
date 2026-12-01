"""变更计划的解析、目标校验与预览计算（纯逻辑，不连库）。

这些用例钉的是写操作的边界：模型能说什么、不能说什么，以及用户在卡上看到的
数字是怎么算出来的。执行与幂等在 test_text_to_sql_change_service.py。
"""

from __future__ import annotations

import json
import unittest
from datetime import date, datetime, timedelta
from decimal import Decimal

from app.text_to_sql import change_plan
from app.text_to_sql.change_plan import (
    ChangePlan,
    build_preview,
    parse_change_plan,
    quantity_ratio,
    summarize,
    validate_target,
)
from app.text_to_sql.generator import PlanError
from app.text_to_sql.sql_validator import SqlValidationError

TODAY = date(2026, 11, 29)


def plan_json(**overrides) -> str:
    payload = {
        "action": "update",
        "target_sql": (
            "SELECT id FROM analytics_diet "
            "WHERE record_date = :target_date AND meal_type = :meal_type"
        ),
        "target_params": {"target_date": "2026-11-26", "meal_type": "lunch"},
        "changes": {"quantity_g": 200},
        "assumptions": ["按 11-26 午餐理解"],
    }
    payload.update(overrides)
    return json.dumps(payload, ensure_ascii=False)


class ParseTests(unittest.TestCase):
    def test_update_plan_is_normalized(self):
        plan = parse_change_plan(plan_json(changes={"quantity_g": "200.456"}), today=TODAY)
        self.assertEqual(plan.action, "update")
        # 克数统一到两位小数，与 diet_record.quantity_g 的 Numeric(7,2) 对齐。
        self.assertEqual(plan.changes["quantity_g"], Decimal("200.46"))
        self.assertEqual(plan.assumptions, ["按 11-26 午餐理解"])

    def test_delete_plan_drops_changes(self):
        plan = parse_change_plan(
            plan_json(action="delete", changes={"quantity_g": 200}), today=TODAY
        )
        self.assertEqual(plan.action, "delete")
        self.assertEqual(plan.changes, {})

    def test_unsupported_is_reported(self):
        with self.assertRaises(PlanError) as caught:
            parse_change_plan('{"unsupported": "改不了日期"}', today=TODAY)
        self.assertEqual(caught.exception.code, "unsupported")

    def test_unknown_action_rejected(self):
        with self.assertRaises(PlanError):
            parse_change_plan(plan_json(action="insert"), today=TODAY)

    def test_missing_target_sql_rejected(self):
        with self.assertRaises(PlanError):
            parse_change_plan(plan_json(target_sql=""), today=TODAY)

    def test_update_without_changes_rejected(self):
        with self.assertRaises(PlanError):
            parse_change_plan(plan_json(changes={}), today=TODAY)

    def test_unwritable_field_rejected(self):
        # record_date / food_name 在 v2 已放开，这里用仍然禁止的字段（改目标体重）。
        with self.assertRaises(PlanError) as caught:
            parse_change_plan(plan_json(changes={"target_weight": 60}), today=TODAY)
        self.assertEqual(caught.exception.code, "unsupported_field")

    def test_record_date_accepted_and_bounded(self):
        plan = parse_change_plan(plan_json(changes={"record_date": "2026-11-20"}), today=TODAY)
        self.assertEqual(plan.changes["record_date"], date(2026, 11, 20))
        # 未来日期：改成"明天"没有业务意义，且可能是模型算错了相对时间。
        with self.assertRaises(PlanError) as caught:
            parse_change_plan(plan_json(changes={"record_date": "2026-12-01"}), today=TODAY)
        self.assertEqual(caught.exception.code, "bad_changes")
        # 长期往回改同样拒绝：这是防呆，不是业务限制。
        with self.assertRaises(PlanError):
            parse_change_plan(plan_json(changes={"record_date": "2010-01-01"}), today=TODAY)
        with self.assertRaises(PlanError):
            parse_change_plan(plan_json(changes={"record_date": "11-20"}), today=TODAY)

    def test_quantity_range_and_type(self):
        for value in (0, 5000, "很多", True):
            with self.subTest(value=value), self.assertRaises(PlanError):
                parse_change_plan(plan_json(changes={"quantity_g": value}), today=TODAY)

    def test_bad_meal_type_rejected(self):
        with self.assertRaises(PlanError):
            parse_change_plan(plan_json(changes={"meal_type": "宵夜"}), today=TODAY)

    def test_window_still_validated(self):
        # 单日窗口现在合法（见 generator.validate_window），但顺序颠倒仍然拒绝。
        with self.assertRaises(PlanError):
            parse_change_plan(
                plan_json(target_params={"start_date": "2026-11-05", "end_date": "2026-11-01"}),
                today=TODAY,
            )
        plan = parse_change_plan(
            plan_json(target_params={"start_date": "2026-11-01"}), today=TODAY
        )
        self.assertEqual(plan.target_params["end_date"], "2026-11-02")


class ValidateTargetTests(unittest.TestCase):
    def _plan(self, sql: str, params=None, action="update") -> ChangePlan:
        return ChangePlan(
            action=action,
            target_sql=sql,
            target_params={"target_date": "2026-11-26"} if params is None else params,
            changes={"quantity_g": Decimal("200")} if action == "update" else {},
        )

    def test_select_with_id_passes(self):
        query = validate_target(
            self._plan("SELECT id FROM analytics_diet WHERE record_date = :target_date"),
            max_rows=20,
        )
        self.assertIn("analytics_diet", query.tables)
        # max_rows+1 用于判断"是否还有更多"，变更目标同样保留这条规则。
        self.assertIn("LIMIT 21", query.sql)

    def test_write_statement_rejected(self):
        for sql in (
            "DELETE FROM analytics_diet WHERE record_date = :target_date",
            "UPDATE analytics_diet SET quantity_g = 1 WHERE record_date = :target_date",
        ):
            with self.subTest(sql=sql), self.assertRaises(SqlValidationError):
                validate_target(self._plan(sql), max_rows=20)

    def test_missing_id_rejected(self):
        with self.assertRaises(SqlValidationError) as caught:
            validate_target(
                self._plan("SELECT record_date FROM analytics_diet WHERE record_date = :target_date"),
                max_rows=20,
            )
        self.assertEqual(caught.exception.code, "missing_key_column")

    def test_aggregate_target_rejected(self):
        with self.assertRaises(SqlValidationError) as caught:
            validate_target(
                self._plan("SELECT COUNT(id) AS id FROM analytics_diet WHERE record_date = :target_date"),
                max_rows=20,
            )
        self.assertEqual(caught.exception.code, "aggregate_target")

    def test_food_view_not_writable(self):
        with self.assertRaises(PlanError):
            validate_target(
                self._plan("SELECT food_id AS id FROM analytics_food", params={}), max_rows=20
            )


class PreviewTests(unittest.TestCase):
    record = {
        "id": 11,
        "record_date": date(2026, 11, 26),
        "meal_type": "lunch",
        "food_name": "米饭",
        "quantity_g": Decimal("150.00"),
        "kcal": Decimal("174.00"),
        "protein_g": Decimal("3.90"),
        "fat_g": Decimal("0.45"),
        "carb_g": Decimal("38.70"),
    }

    def _preview(self, plan: ChangePlan, records=None, food=None):
        return build_preview(
            records or [self.record],
            plan,
            change_id="dc_test",
            expires_at=datetime(2026, 11, 29, 20, 0),
            food=food,
        )

    def test_food_swap_recomputes_snapshot(self):
        plan = ChangePlan(action="update", target_sql="", changes={"food_name": "面条"})
        preview = self._preview(
            plan,
            food={
                "food_id": 2,
                "food_name": "面条",
                "kcal_per_100g": Decimal("137.00"),
                "protein_per_100g": Decimal("4.50"),
                "fat_per_100g": Decimal("0.70"),
                "carb_per_100g": Decimal("28.40"),
            },
        )
        after = preview["items"][0]["after"]
        # 150g 面条：137 × 1.5 = 205.5。这里必须按新食物重算，不能沿用 174。
        self.assertEqual(after["foodName"], "面条")
        self.assertEqual(after["kcal"], 205.5)
        self.assertEqual(after["foodItemId"], 2)
        # 卡片上要同时看到"换成什么"和"热量怎么变"，否则用户不知道自己在确认什么。
        keys = {field["key"] for field in preview["items"][0]["fields"]}
        self.assertIn("food_name", keys)
        self.assertIn("kcal", keys)

    def test_food_swap_requires_lookup(self):
        # 查不到食物时 build_preview 必须拒绝，不能"只改名字不改营养"。
        plan = ChangePlan(action="update", target_sql="", changes={"food_name": "面条"})
        with self.assertRaises(PlanError):
            self._preview(plan)

    def test_quantity_change_scales_snapshot(self):
        plan = ChangePlan(
            action="update", target_sql="", changes={"quantity_g": Decimal("200")}
        )
        preview = self._preview(plan)
        item = preview["items"][0]
        after = item["after"]
        # 150g→200g 即 4/3 倍：174 → 232，蛋白 3.9 → 5.2。
        self.assertEqual(after["quantityG"], 200.0)
        self.assertEqual(after["kcal"], 232.0)
        self.assertEqual(after["proteinG"], 5.2)
        self.assertAlmostEqual(preview["kcalDelta"], 58.0, places=2)
        self.assertEqual(item["fields"][0]["before"], 150.0)
        self.assertEqual(preview["status"], "PENDING")

    def test_meal_change_has_no_kcal_delta(self):
        plan = ChangePlan(action="update", target_sql="", changes={"meal_type": "dinner"})
        preview = self._preview(plan)
        self.assertIsNone(preview["kcalDelta"])
        self.assertEqual(preview["items"][0]["fields"][0]["before"], "午餐")
        self.assertEqual(preview["items"][0]["fields"][0]["after"], "晚餐")
        self.assertEqual(preview["items"][0]["after"]["mealType"], "dinner")

    def test_delete_has_warning_and_no_fields(self):
        plan = ChangePlan(action="delete", target_sql="")
        preview = self._preview(plan)
        self.assertEqual(preview["items"][0]["fields"], [])
        self.assertTrue(preview["warnings"])
        self.assertIsNone(preview["kcalDelta"])

    def test_missing_nutrition_stays_none(self):
        record = {**self.record, "kcal": None}
        plan = ChangePlan(
            action="update", target_sql="", changes={"quantity_g": Decimal("200")}
        )
        preview = self._preview(plan, [record])
        # NULL 不能被换算成 0，否则卡片上会显示"热量 0 → 0"。
        self.assertIsNone(preview["items"][0]["after"]["kcal"])

    def test_ratio_is_exact(self):
        # 不做 4 位截断：1.3333 会把 174 kcal 算成 231.99。
        ratio = quantity_ratio(Decimal("150"), Decimal("200"))
        scaled = (Decimal("174") * ratio).quantize(Decimal("0.01"))
        self.assertEqual(scaled, Decimal("232.00"))

    def test_summary_text(self):
        plan = ChangePlan(
            action="update",
            target_sql="",
            changes={"quantity_g": Decimal("200"), "meal_type": "dinner"},
        )
        text = summarize(plan, {"itemCount": 1})
        self.assertIn("把份量改为 200g", text)
        self.assertIn("把餐次改为晚餐", text)
        self.assertNotIn("200.0g", text)


class MealTypeMapTests(unittest.TestCase):
    def test_updatable_fields_are_exactly_four(self):
        # 放宽这个集合等于放开新的写能力，必须是有意识的改动。
        # 2026-11-29 v2 起加了 record_date（改日期）与 food_name（换食物）。
        self.assertEqual(
            change_plan.UPDATABLE_FIELDS,
            ("quantity_g", "meal_type", "record_date", "food_name"),
        )


if __name__ == "__main__":
    unittest.main()
