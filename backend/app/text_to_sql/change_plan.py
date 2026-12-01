"""变更计划：把模型输出变成"可预览、可复核、可执行"的结构，并守住写操作的安全边界。

这个模块**不碰数据库**，只做三件事：

1. 解析并重新校验模型给的 JSON（action / 目标 SELECT / 新值）。
2. 把目标 SELECT 交给只读校验器，并额外要求它能定位到单条记录（必须选出 id、
   不能聚合、只能查饮食视图）。
3. 用「目标行快照」算出前后值，生成前端渲染用的预览 DTO。

为什么写操作仍然要模型写 SQL：目标行必须由自然语言决定（"上周三那顿午饭"），
硬编码条件覆盖不了。但**写语句不由模型生成**——模型只产出"选哪些行 + 改成什么"，
UPDATE/DELETE 由服务层按固定模板逐行拼，条件永远带 `id = ? AND user_id = ?`。
模型给出的 SQL 最多决定"改哪些记录"，决定不了"怎么改"。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from app.text_to_sql.generator import PlanError, validate_window
from app.text_to_sql.sql_validator import ValidatedQuery, validate

ACTION_UPDATE = "update"
ACTION_DELETE = "delete"
ACTIONS = (ACTION_UPDATE, ACTION_DELETE)

# 允许修改的字段：份量、餐次、日期、食物。
# - 改份量按已有快照等比缩放，**不查食物库重算**，否则历史记录会跟着库变；
# - 改餐次不碰营养快照；
# - 改日期会把记录"搬家"，必须同时刷新新旧两天的汇总（漏刷会让原来的那天
#   继续显示已经不在的热量）；
# - 改食物是唯一**必须重算**的字段：食物换了，旧的营养快照就不是这条记录的值了。
#   重算用的是当前食物库每 100g 值 × 原份量，口径与"重建一条记录"一致；
#   代价是这条记录的营养值会与保存时的库值产生差异，所以预览里必须显示新旧热量。
UPDATABLE_FIELDS = ("quantity_g", "meal_type", "record_date", "food_name")

MEAL_TYPES = {"breakfast": "早餐", "lunch": "午餐", "dinner": "晚餐", "snack": "加餐"}

MIN_QUANTITY_G = Decimal("1")
MAX_QUANTITY_G = Decimal("3000")

# 能往回改多远。留三年是为了拒绝"改到 1970 年"这类明显错误，
# 不是为了业务限制；超出时提示用户而不是静默接受。
MAX_BACKDATE_DAYS = 366 * 3

_CENT = Decimal("0.01")

# 只允许把饮食视图当写目标；食物库是公共维度，永远只读。
WRITABLE_VIEWS = frozenset({"analytics_diet"})


@dataclass(frozen=True)
class ChangePlan:
    action: str
    target_sql: str
    target_params: dict[str, Any] = field(default_factory=dict)
    changes: dict[str, Any] = field(default_factory=dict)
    assumptions: list[str] = field(default_factory=list)


def _decimal(value: Any, label: str) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (int, float, str, Decimal)):
        raise PlanError("bad_changes", f"{label} 必须是数字")
    try:
        number = Decimal(str(value))
    except Exception as error:  # noqa: BLE001 - 任何转换失败都是模型给了非数字
        raise PlanError("bad_changes", f"{label} 不是合法数字") from error
    if not number.is_finite():
        raise PlanError("bad_changes", f"{label} 不是有限数字")
    return number


def _normalize_changes(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict) or not raw:
        raise PlanError("bad_changes", "没有给出要改成什么")
    unknown = set(raw) - set(UPDATABLE_FIELDS)
    if unknown:
        raise PlanError(
            "unsupported_field", f"暂不支持修改：{', '.join(sorted(unknown))}"
        )

    changes: dict[str, Any] = {}
    if "quantity_g" in raw:
        quantity = _decimal(raw["quantity_g"], "份量")
        if quantity < MIN_QUANTITY_G or quantity > MAX_QUANTITY_G:
            raise PlanError(
                "bad_changes", f"份量需要在 {MIN_QUANTITY_G}~{MAX_QUANTITY_G} 克之间"
            )
        changes["quantity_g"] = quantity.quantize(_CENT, rounding=ROUND_HALF_UP)
    if "meal_type" in raw:
        meal = str(raw["meal_type"]).strip().lower()
        if meal not in MEAL_TYPES:
            raise PlanError("bad_changes", "餐次只能是 breakfast/lunch/dinner/snack")
        changes["meal_type"] = meal
    if "record_date" in raw:
        text = str(raw["record_date"]).strip()
        try:
            changes["record_date"] = date.fromisoformat(text)
        except ValueError as error:
            raise PlanError("bad_changes", "日期格式应为 YYYY-MM-DD") from error
    if "food_name" in raw:
        name = str(raw["food_name"]).strip()
        if not name:
            raise PlanError("bad_changes", "食物名不能为空")
        if len(name) > 40:
            raise PlanError("bad_changes", "食物名过长")
        changes["food_name"] = name
    return changes


def parse_change_plan(content: str, *, today: date) -> ChangePlan:
    """解析模型返回的变更计划 JSON。

    复用 `generator._extract_json` 的处理（代码块、前后废话），但布局校验独立：
    变更计划多出 action/changes，少了就不该执行。
    """
    from app.text_to_sql.generator import _extract_json

    payload = _extract_json(content)
    if "unsupported" in payload:
        reason = str(payload.get("unsupported") or "").strip()
        raise PlanError("unsupported", reason[:200] or "这个变更暂不支持")

    action = str(payload.get("action") or "").strip().lower()
    if action not in ACTIONS:
        raise PlanError("bad_plan", "action 只能是 update 或 delete")

    target_sql = payload.get("target_sql")
    if not isinstance(target_sql, str) or not target_sql.strip():
        raise PlanError("bad_plan", "没有给出目标记录查询")

    raw_params = payload.get("target_params") or {}
    if not isinstance(raw_params, dict):
        raise PlanError("bad_plan", "target_params 必须是对象")
    params = validate_window(dict(raw_params), today)

    changes = _normalize_changes(payload.get("changes")) if action == ACTION_UPDATE else {}
    if "record_date" in changes:
        target_day = changes["record_date"]
        if target_day > today:
            raise PlanError("bad_changes", "不能把记录改到未来日期")
        if (today - target_day).days > MAX_BACKDATE_DAYS:
            raise PlanError("bad_changes", "日期超出可修改范围")

    assumptions = payload.get("assumptions") or []
    if not isinstance(assumptions, list):
        assumptions = []
    assumptions = [str(item)[:200] for item in assumptions[:5] if str(item).strip()]

    return ChangePlan(
        action=action,
        target_sql=target_sql.strip(),
        target_params=params,
        changes=changes,
        assumptions=assumptions,
    )


def validate_target(plan: ChangePlan, *, max_rows: int) -> ValidatedQuery:
    """目标查询必须是"能定位到具体记录行的 SELECT"。

    在只读校验之上多四条：必须选出 id、不能有聚合/分组、只能查可写视图、
    行数上限比查询更小（默认 20，超过就不是"改一条记录"了）。
    """
    query = validate(
        plan.target_sql,
        plan.target_params,
        max_rows=max_rows,
        require_columns=("id",),
        allow_aggregates=False,
    )
    if not set(query.tables) <= WRITABLE_VIEWS:
        raise PlanError("bad_target", "变更只能针对饮食记录")
    return query


# ---------------- 预览 ----------------

def _scale_snapshot(value: Decimal | None, ratio: Decimal) -> Decimal | None:
    """按新旧份量比例换算已有快照。

    刻意不用食物库现值重算：那会让"改份量"顺带把营养值换成今天的库值，
    历史记录就跟着库变化了。这里只做等比缩放，口径写进预览的说明里；
    极端情况下（原快照被取整过）与"重建一条记录"可能差 0.01。
    """
    if value is None:
        return None
    return (value * ratio).quantize(_CENT, rounding=ROUND_HALF_UP)


def quantity_ratio(old_quantity: Decimal, new_quantity: Decimal) -> Decimal:
    """新旧份量的比例，**不做四位小数截断**。

    `DietService.create_record` 里的 4 位截断是为了"克数/100"这种能整除的场景；
    这里是对已有快照做等比缩放，截断会引入可见误差：174 kcal 从 150g 改到 200g
    在 1.3333 下算成 231.99，而实际比例是 4/3，应为 232.00。用户刚输入的数字
    变成 231.99 是会被当成 bug 的。
    """
    if old_quantity == 0:
        return Decimal("0")
    return new_quantity / old_quantity


def _row_of(record: Any) -> dict[str, Any]:
    """兼容 ORM 对象与 dict（测试里用 dict 更省事）。"""
    if isinstance(record, dict):
        return record
    return {
        "id": record.id,
        "record_date": record.record_date,
        "meal_type": record.meal_type,
        "food_name": record.food_name_snapshot,
        "quantity_g": record.quantity_g,
        "kcal": record.calorie_snapshot,
        "protein_g": record.protein_snapshot,
        "fat_g": record.fat_snapshot,
        "carb_g": record.carb_snapshot,
    }


def _number(value: Any) -> float | None:
    if value is None:
        return None
    return float(Decimal(str(value)).quantize(_CENT, rounding=ROUND_HALF_UP))


def build_preview(
    records: list[Any],
    plan: ChangePlan,
    *,
    change_id: str,
    expires_at: datetime,
    food: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """生成预览 DTO。只做计算与序列化，不写库。

    `food` 是"换食物"要换成的那条食物库记录（由服务层查好传进来）。
    本模块不碰数据库，所以这里只做算术；查不到食物由服务层提前拒绝。
    """
    items: list[dict[str, Any]] = []
    delta_total = Decimal("0")
    has_delta = False

    wants_food = plan.action == ACTION_UPDATE and "food_name" in plan.changes
    if wants_food and not food:
        raise PlanError("bad_changes", "没有找到要换成的食物")

    for record in records:
        row = _row_of(record)
        quantity = Decimal(str(row.get("quantity_g") or 0))
        kcal = row.get("kcal")
        kcal_dec = Decimal(str(kcal)) if kcal is not None else None

        fields: list[dict[str, Any]] = []
        if plan.action == ACTION_UPDATE:
            new_quantity = plan.changes.get("quantity_g")
            if "quantity_g" in plan.changes:
                ratio = quantity_ratio(quantity, new_quantity)
                after_kcal = _scale_snapshot(kcal_dec, ratio)
                if kcal_dec is not None and after_kcal is not None:
                    delta_total += after_kcal - kcal_dec
                    has_delta = True
                fields.append(
                    {"key": "quantity_g", "title": "份量", "unit": "g",
                     "before": _number(quantity), "after": _number(new_quantity)}
                )
                fields.append(
                    {"key": "kcal", "title": "热量", "unit": "kcal",
                     "before": _number(kcal_dec), "after": _number(after_kcal)}
                )
            if "meal_type" in plan.changes:
                fields.append(
                    {"key": "meal_type", "title": "餐次", "unit": None,
                     "before": MEAL_TYPES.get(str(row.get("meal_type")), row.get("meal_type")),
                     "after": MEAL_TYPES[plan.changes["meal_type"]]}
                )
            if "record_date" in plan.changes:
                fields.append(
                    {"key": "record_date", "title": "日期", "unit": None,
                     "before": str(row.get("record_date") or ""),
                     "after": plan.changes["record_date"].isoformat()}
                )
            if wants_food:
                # 换食物时份量取"改完之后的份量"：同时说"换成牛肉 200 克"时，
                # 营养值要按 200 克算，不能按原来的克数算。
                new_quantity = Decimal(str(plan.changes.get("quantity_g", quantity)))
                food_kcal = _scale_snapshot(
                    Decimal(str(food["kcal_per_100g"])), new_quantity / Decimal("100")
                )
                if kcal_dec is not None and food_kcal is not None:
                    delta_total += food_kcal - kcal_dec
                    has_delta = True
                fields.append(
                    {"key": "food_name", "title": "食物", "unit": None,
                     "before": row.get("food_name"), "after": food["food_name"]}
                )
                fields.append(
                    {"key": "kcal", "title": "热量", "unit": "kcal",
                     "before": _number(kcal_dec), "after": _number(food_kcal)}
                )

        item = {
            "recordId": int(row["id"]),
            "recordDate": str(row.get("record_date") or ""),
            # 同时存原始值和中文标签：中文标签给前端显示，原始值给确认时的漂移复核。
            # 只存标签会让"改餐次后还能不能识别"依赖一处文案改动。
            "mealTypeKey": str(row.get("meal_type") or ""),
            "mealType": MEAL_TYPES.get(str(row.get("meal_type")), str(row.get("meal_type") or "")),
            "foodName": str(row.get("food_name") or ""),
            "quantityG": _number(quantity),
            "kcal": _number(kcal_dec),
            "fields": fields,
        }
        if plan.action == ACTION_UPDATE and "quantity_g" in plan.changes:
            ratio = quantity_ratio(quantity, plan.changes["quantity_g"])
            item["after"] = {
                "quantityG": _number(plan.changes["quantity_g"]),
                "kcal": _number(_scale_snapshot(kcal_dec, ratio)),
                "proteinG": _number(_scale_snapshot(row.get("protein_g"), ratio)),
                "fatG": _number(_scale_snapshot(row.get("fat_g"), ratio)),
                "carbG": _number(_scale_snapshot(row.get("carb_g"), ratio)),
            }
        if plan.action == ACTION_UPDATE and "meal_type" in plan.changes:
            item["after"] = {
                **(item.get("after") or {}),
                "mealType": plan.changes["meal_type"],
                "mealTypeLabel": MEAL_TYPES[plan.changes["meal_type"]],
            }
        if plan.action == ACTION_UPDATE and "record_date" in plan.changes:
            item["after"] = {
                **(item.get("after") or {}),
                "recordDate": plan.changes["record_date"].isoformat(),
            }
        if wants_food:
            # 换食物必须重算整套营养快照：旧快照是上一个食物的值，留着就是错的。
            # 这里把算好的值写进 after，确认时原样落库，不在写之前再算一遍。
            new_quantity = Decimal(str(plan.changes.get("quantity_g", quantity)))
            ratio = new_quantity / Decimal("100")
            item["after"] = {
                **(item.get("after") or {}),
                "foodName": food["food_name"],
                "foodItemId": int(food["food_id"]),
                "kcal": _number(_scale_snapshot(Decimal(str(food["kcal_per_100g"])), ratio)),
                "proteinG": _number(_scale_snapshot(food.get("protein_per_100g"), ratio)),
                "fatG": _number(_scale_snapshot(food.get("fat_per_100g"), ratio)),
                "carbG": _number(_scale_snapshot(food.get("carb_per_100g"), ratio)),
            }
        items.append(item)

    return {
        "changeId": change_id,
        "action": plan.action,
        "status": "PENDING",
        "expiresAt": expires_at.isoformat(),
        "itemCount": len(items),
        "items": items,
        # 只有改份量才会变热量；改餐次/删除时返回 None 而不是 0，免得前端显示"+0 kcal"。
        "kcalDelta": _number(delta_total) if has_delta else None,
        "assumptions": list(plan.assumptions),
        "warnings": (
            ["删除后无法恢复，需要重新记录"] if plan.action == ACTION_DELETE else []
        ),
    }


def _quantity_text(value: Decimal) -> str:
    """250.00 → "250"，200.50 → "200.5"：文案里不要出现无意义的 .0。"""
    text = format(value.normalize(), "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def summarize(plan: ChangePlan, preview: dict[str, Any]) -> str:
    """没有解读模型时的确定性文案。预览卡已经是主体，这里只说明改了什么。"""
    count = preview["itemCount"]
    if plan.action == ACTION_DELETE:
        return f"找到 {count} 条匹配的记录，确认后会删除。"
    parts = []
    if "quantity_g" in plan.changes:
        parts.append(f"把份量改为 {_quantity_text(plan.changes['quantity_g'])}g")
    if "meal_type" in plan.changes:
        parts.append(f"把餐次改为{MEAL_TYPES[plan.changes['meal_type']]}")
    if "record_date" in plan.changes:
        parts.append(f"把日期改为 {plan.changes['record_date'].isoformat()}")
    if "food_name" in plan.changes:
        parts.append(f"把食物换成{plan.changes['food_name']}（营养值按新食物重算）")
    return f"找到 {count} 条匹配的记录，确认后{'、'.join(parts)}。"
