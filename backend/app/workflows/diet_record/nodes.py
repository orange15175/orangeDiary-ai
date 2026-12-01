"""饮食记录图的节点实现。

每条 interrupt 都在独立节点里，且 interrupt 之前只允许"可重放的读取和计算"：
不写业务表、不扣配额、不生成 operationId（确认前就固定，见 build_preview）。

重放安全的两处细节：

1. `preview_seq` 用 `state["preview_seq"] + 1` 计算，重放读到的是同一个旧值，
   版本号不会因为重跑而跳号。
2. `record_time` 在首次生成预览时写进 state；恢复时直接复用，不会随当前时间漂移。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, Awaitable, Callable

from langgraph.types import interrupt

from app.workflows.diet_record.parse import (
    merge_slots,
    normalize_command,
    parse_amount,
    parse_food_name,
    parse_meal_type,
    parse_record_date,
    parse_record_date,
    preview_signature,
)
from app.workflows.diet_record.state import (
    NEED_CANDIDATE,
    NEED_CONFIRMATION,
    NEED_FOOD_NAME,
    NEED_WEIGHT,
    SLOT_AMOUNT,
    SLOT_FOOD_NAME,
    STATUS_CANCELLED,
    STATUS_COMPLETED,
    STATUS_FAILED,
    STATUS_RUNNING,
    STATUS_WAITING_CONFIRMATION,
    STATUS_WAITING_INPUT,
)

# 一次任务里允许的语义补全次数（本阶段不接模型，留作上限约束）
MAX_SEMANTIC_FILLS = 3


@dataclass
class DietDeps:
    """图运行时注入的依赖。不放连接与用户对象，只放已绑定的协程。"""

    lookup_food: Callable[[str], Awaitable[dict[str, Any]]]
    grams_for_serving: Callable[[str, float, str], Awaitable[int | None]]
    save_record: Callable[[dict[str, Any], dict[str, Any]], Awaitable[dict[str, Any]]]
    clock: Callable[[], datetime]


def _meal_type_now(now: datetime) -> str:
    hour = now.hour
    if hour < 10:
        return "breakfast"
    if hour < 14:
        return "lunch"
    if hour < 18:
        return "snack"
    return "dinner"


def _nutrients(snapshot: dict[str, Any], quantity_g: float) -> dict[str, Any]:
    """按食物库每 100g 值折算本次摄入。缺值写 None，不补 0。"""
    ratio = float(quantity_g) / 100.0

    def scaled(key: str) -> float | None:
        value = snapshot.get(key)
        if value is None:
            return None
        try:
            return round(float(value) * ratio, 2)
        except (TypeError, ValueError):
            return None

    return {
        "calorie": scaled("caloriePer100g"),
        "protein": scaled("proteinPer100g"),
        "fat": scaled("fatPer100g"),
        "carb": scaled("carbPer100g"),
    }


def _candidate_snapshot(candidate: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": candidate.get("id"),
        "name": candidate.get("name"),
        "caloriePer100g": candidate.get("caloriePer100g"),
        "proteinPer100g": candidate.get("proteinPer100g"),
        "fatPer100g": candidate.get("fatPer100g"),
        "carbPer100g": candidate.get("carbPer100g"),
    }


def build_nodes(deps: DietDeps) -> dict[str, Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]]:
    """构建节点表。闭包持有依赖，但状态里只存可序列化数据。"""

    async def _apply_amount_mapping(merged: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
        """有数量+单位但没有克数时，用食物库的份量映射换算；映射不到就保持缺参。"""
        if merged.get("quantity_g") is not None:
            return merged
        name = merged.get("food_name") or state.get("food_name")
        quantity = merged.get("quantity")
        unit = merged.get("unit")
        if not name or quantity is None or not unit:
            return merged
        grams = await deps.grams_for_serving(str(name), float(quantity), str(unit))
        if grams:
            merged["quantity_g"] = float(grams)
        return merged

    async def validate(state: dict[str, Any]) -> dict[str, Any]:
        """确定性校验：只补默认日期与餐次，不猜测用户没说过的量。

        有"个/碗"这类计数单位时先问食物库的份量映射：库里有 1 个鸡蛋 = 50g
        这种可靠映射就直接换算，不让用户做无意义的心算；映射不到才追问克数。
        """
        patch: dict[str, Any] = {}
        now = deps.clock()
        # 原始描述里已经说了"中午""昨天"，就不能用当前时钟覆盖它：
        # 凌晨 1 点记"中午吃了米饭"，按钟点会落到早餐，用户看到的是错的餐次。
        description = str(state.get("description") or "")
        if not state.get("record_date"):
            patch["record_date"] = (
                parse_record_date(description, now.date()) or now.date().isoformat()
            )
        if not state.get("meal_type"):
            patch["meal_type"] = parse_meal_type(description) or _meal_type_now(now)

        effective = {**state, **patch}
        if (
            not effective.get("quantity_g")
            and effective.get("food_name")
            and effective.get("quantity") is not None
            and effective.get("unit")
        ):
            grams = await deps.grams_for_serving(
                str(effective["food_name"]), float(effective["quantity"]), str(effective["unit"])
            )
            if grams:
                patch["quantity_g"] = float(grams)
                effective["quantity_g"] = float(grams)

        missing: list[str] = []
        if not effective.get("food_name"):
            missing.append(SLOT_FOOD_NAME)
        if not effective.get("quantity_g"):
            missing.append(SLOT_AMOUNT)
        patch["missing_slots"] = missing
        patch["status"] = STATUS_WAITING_INPUT if missing else STATUS_RUNNING
        return patch

    async def ask_missing(state: dict[str, Any]) -> dict[str, Any]:
        """缺参时暂停。恢复值先按当前等待类型解释，避免把"确认"当重量。"""
        missing = list(state.get("missing_slots") or [])
        waiting = NEED_FOOD_NAME if SLOT_FOOD_NAME in missing else NEED_WEIGHT
        message = _missing_message(missing, state)
        payload = interrupt(
            {
                "kind": waiting,
                "missingSlots": missing,
                "foodName": state.get("food_name"),
                "quantity": state.get("quantity"),
                "unit": state.get("unit"),
                "message": message,
            }
        )
        command = normalize_command(payload, waiting=waiting)
        kind = command.get("kind")

        if kind == "cancel":
            return {"status": STATUS_CANCELLED, "decision": "cancel", "missing_slots": []}
        if kind != "supplement":
            # 等待重量却收到结构化选择/确认：不回写任何槽位，让上层按 422 处理。
            return {"ask": message, "error": {"code": "COMMAND_MISMATCH", "waiting": waiting}}

        text = str(command.get("text") or "")
        patch = _parse_supplement(text, state)
        if not patch:
            return {
                "ask": message,
                "error": {"code": "SUPPLEMENT_UNPARSED", "waiting": waiting},
            }
        merged = merge_slots(state, patch)
        merged = await _apply_amount_mapping(merged, state)
        merged.pop("error", None)
        merged["ask"] = None
        return merged

    async def lookup_food(state: dict[str, Any]) -> dict[str, Any]:
        """查食物库。同一轮同一菜名只查一次，重放不重复打库。"""
        name = str(state.get("food_name") or "").strip()
        if not name:
            return {"food_candidates": [], "food_item_id": None}
        if state.get("matched_for") == name and state.get("food_candidates"):
            return {}
        match = await deps.lookup_food(name)
        candidates = list(match.get("candidates") or [])
        patch: dict[str, Any] = {
            "matched_for": name,
            "match_type": match.get("matchType"),
            "food_candidates": [_candidate_snapshot(item) for item in candidates],
        }
        if not candidates:
            # 没找到就把菜名清掉，回到"缺食物名"的追问；不能编 foodItemId。
            patch.update(
                food_name=None,
                food_item_id=None,
                food_snapshot=None,
                error={"code": "FOOD_NOT_FOUND", "foodName": name},
            )
        elif len(candidates) == 1:
            patch.update(
                food_item_id=candidates[0].get("id"),
                food_snapshot=_candidate_snapshot(candidates[0]),
                error=None,
            )
        else:
            patch.update(food_item_id=None, food_snapshot=None, error=None)
        return patch

    async def choose_food(state: dict[str, Any]) -> dict[str, Any]:
        """多候选时暂停等用户选。只接受候选集合内的 ID。"""
        candidates = list(state.get("food_candidates") or [])
        message = "食物库里有几个同名或相近的食物，选一个再继续。"
        payload = interrupt(
            {
                "kind": NEED_CANDIDATE,
                "foodName": state.get("food_name"),
                "candidates": candidates,
                "message": message,
            }
        )
        command = normalize_command(payload, waiting=NEED_CANDIDATE)
        kind = command.get("kind")

        if kind == "cancel":
            return {"status": STATUS_CANCELLED, "decision": "cancel"}
        if kind in ("select_food", "select"):
            target = command.get("foodItemId")
            chosen = next(
                (item for item in candidates if str(item.get("id")) == str(target)),
                None,
            )
            if chosen is None:
                return {"ask": message, "error": {"code": "CANDIDATE_INVALID", "foodItemId": target}}
            return {
                "food_item_id": chosen.get("id"),
                "food_snapshot": _candidate_snapshot(chosen),
                "ask": None,
                "error": None,
            }
        if kind == "supplement":
            text = str(command.get("text") or "").strip()
            name = parse_food_name(text) or text
            if not name:
                return {"ask": message, "error": {"code": "SUPPLEMENT_UNPARSED", "waiting": NEED_CANDIDATE}}
            # 换食物：清掉旧候选，让 validate 重新走 lookup。
            return {
                "food_name": name,
                "food_item_id": None,
                "food_snapshot": None,
                "food_candidates": [],
                "matched_for": None,
                "error": None,
            }
        return {"ask": message, "error": {"code": "COMMAND_MISMATCH", "waiting": NEED_CANDIDATE}}

    async def build_preview(state: dict[str, Any]) -> dict[str, Any]:
        """生成冻结的预览。签名一致则复用，避免用户确认一个已经过期的版本。"""
        signature = preview_signature(state)
        existed = state.get("preview")
        if isinstance(existed, dict) and existed.get("signature") == signature:
            return {"preview": existed, "status": STATUS_WAITING_CONFIRMATION}

        snapshot = state.get("food_snapshot") or {}
        quantity_g = float(state.get("quantity_g") or 0)
        if quantity_g <= 0 or not state.get("food_item_id"):
            return {"error": {"code": "PREVIEW_INCOMPLETE"}, "missing_slots": [SLOT_AMOUNT]}

        record_date = str(state.get("record_date") or deps.clock().date().isoformat())
        record_time = state.get("record_time")
        if not record_time:
            # 首次生成时冻结；恢复后沿用，不随当前时间变化。
            now = deps.clock()
            record_time = f"{record_date}T{now.strftime('%H:%M:%S')}"

        seq = int(state.get("preview_seq") or 0) + 1
        preview = {
            "selectedFoodId": state.get("food_item_id"),
            "foodName": snapshot.get("name") or state.get("food_name"),
            "quantityG": quantity_g,
            "mealType": state.get("meal_type"),
            "recordDate": record_date,
            "recordTime": record_time,
            "candidates": list(state.get("food_candidates") or []),
            "nutrients": _nutrients(snapshot, quantity_g),
            "signature": signature,
            "version": seq,
        }
        return {
            "preview": preview,
            "preview_seq": seq,
            "preview_version": seq,
            "record_time": record_time,
            # operationId 在确认前固定，保证重试不生成新 ID。
            "operation_id": state.get("operation_id") or f"diet:{state.get('task_id')}",
            "status": STATUS_WAITING_CONFIRMATION,
            "error": None,
        }

    async def wait_confirm(state: dict[str, Any]) -> dict[str, Any]:
        """暂停等确认。修改、取消、旧版本确认都在这一个中断点分流。"""
        preview = state.get("preview") or {}
        payload = interrupt(
            {
                "kind": NEED_CONFIRMATION,
                "preview": preview,
                "previewVersion": state.get("preview_version"),
                "message": "请确认这条饮食记录。",
            }
        )
        command = normalize_command(payload, waiting=NEED_CONFIRMATION)
        kind = command.get("kind")

        if kind == "cancel":
            return {"decision": "cancel", "status": STATUS_CANCELLED}
        if kind == "confirm":
            expected = command.get("previewVersion")
            current = state.get("preview_version")
            if expected is not None and str(expected) != str(current):
                return {
                    "decision": "confirm_stale",
                    "error": {
                        "code": "PREVIEW_STALE",
                        "expected": expected,
                        "current": current,
                    },
                }
            return {"decision": "confirm", "status": STATUS_RUNNING}
        if kind == "modify":
            fields = command.get("fields") or {}
            patch = _parse_modify(fields, state)
            if not patch:
                return {"error": {"code": "MODIFY_UNPARSED"}}
            merged = merge_slots(state, patch)
            merged["decision"] = "modify"
            merged["status"] = STATUS_RUNNING
            return merged
        if kind == "supplement":
            # 等待确认时说"改成150克"：按修改处理，不新建任务。
            text = str(command.get("text") or "")
            patch = _parse_supplement(text, state)
            if not patch:
                return {"error": {"code": "SUPPLEMENT_UNPARSED", "waiting": NEED_CONFIRMATION}}
            merged = merge_slots(state, patch)
            merged = await _apply_amount_mapping(merged, state)
            merged["decision"] = "modify"
            merged["status"] = STATUS_RUNNING
            return merged
        return {"error": {"code": "COMMAND_MISMATCH", "waiting": NEED_CONFIRMATION}}

    async def save(state: dict[str, Any]) -> dict[str, Any]:
        """保存出口。M1 用注入的保存器（模拟），M2 换成 Effect + DietService。"""
        preview = state.get("preview") or {}
        if not preview or state.get("decision") != "confirm":
            return {"status": STATUS_FAILED, "error": {"code": "SAVE_NOT_CONFIRMED"}}
        try:
            result = await deps.save_record(state, preview)
        except Exception as error:  # noqa: BLE001 - 只回安全错误码
            return {
                "status": STATUS_FAILED,
                "error": {"code": "SAVE_FAILED", "type": error.__class__.__name__},
            }
        return {
            "status": STATUS_COMPLETED,
            "record_id": result.get("id"),
            "record": result,
            "error": None,
        }

    async def cancel(state: dict[str, Any]) -> dict[str, Any]:
        return {"status": STATUS_CANCELLED, "decision": "cancel"}

    async def stale(state: dict[str, Any]) -> dict[str, Any]:
        # 旧版本确认：保持等待状态，让接口回 409 并让前端重载快照。
        return {"status": STATUS_WAITING_CONFIRMATION}

    return {
        "validate": validate,
        "ask_missing": ask_missing,
        "lookup_food": lookup_food,
        "choose_food": choose_food,
        "build_preview": build_preview,
        "wait_confirm": wait_confirm,
        "save": save,
        "cancel": cancel,
        "stale": stale,
    }


def _missing_message(missing: list[str], state: dict[str, Any]) -> str:
    food = state.get("food_name")
    parts: list[str] = []
    if SLOT_FOOD_NAME in missing:
        parts.append("具体吃了什么食物")
    if SLOT_AMOUNT in missing:
        if food:
            parts.append(f"{food}吃了多少克（或几个、几碗）")
        else:
            parts.append("吃了多少")
    return "还差一点信息：" + "、".join(parts) + "？"


def _parse_supplement(text: str, state: dict[str, Any]) -> dict[str, Any]:
    """把用户补充的一句话解析成槽位补丁。解析不出就返回空，由调用方提示重述。"""
    lowered = (text or "").strip()
    if not lowered:
        return {}
    patch: dict[str, Any] = {}

    amount = parse_amount(lowered)
    if amount:
        patch.update(amount)

    meal = parse_meal_type(lowered)
    if meal:
        patch["meal_type"] = meal
    else:
        # 只回"午餐"这类短词时上面已命中；"中午"也算。
        if "中午" in lowered:
            patch["meal_type"] = "lunch"
        elif "早上" in lowered or "早晨" in lowered:
            patch["meal_type"] = "breakfast"
        elif "晚上" in lowered or "夜里" in lowered:
            patch["meal_type"] = "dinner"

    try:
        base_date = date.fromisoformat(str(state["record_date"])) if state.get("record_date") else date.today()
    except ValueError:
        base_date = date.today()
    day = parse_record_date(lowered, base_date)
    if day:
        patch["record_date"] = day

    if not state.get("food_name"):
        # 同一句里可能既补菜名又补克数（"鸡蛋100克"），先剥掉数量再取名字。
        name = parse_food_name(lowered)
        if name:
            patch["food_name"] = name
    elif amount:
        # 已有菜名时，剩下的词可能是"换个说法"，但只接受明确的新菜名短语。
        remainder = parse_food_name(lowered) if len(lowered) <= 8 else None
        if remainder and remainder != state.get("food_name"):
            patch.setdefault("food_name", remainder)

    return patch


def _parse_modify(fields: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
    """修改命令只接受白名单字段，营养值一律由服务端重算。"""
    allowed = {"foodName", "quantityG", "mealType", "recordDate"}
    if not isinstance(fields, dict):
        return {}
    patch: dict[str, Any] = {}
    for key, value in fields.items():
        if key not in allowed or value is None:
            continue
        if key == "foodName":
            patch["food_name"] = str(value).strip()
        elif key == "quantityG":
            try:
                grams = float(value)
            except (TypeError, ValueError):
                continue
            if grams > 0:
                patch["quantity"] = grams
                patch["unit"] = "克"
                patch["quantity_g"] = grams
        elif key == "mealType":
            if str(value) in ("breakfast", "lunch", "dinner", "snack"):
                patch["meal_type"] = str(value)
        elif key == "recordDate":
            try:
                patch["record_date"] = date.fromisoformat(str(value)).isoformat()
            except ValueError:
                continue
    return patch
