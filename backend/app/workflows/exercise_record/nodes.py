"""运动记录图的节点实现。

结构对齐饮食图：每次 interrupt 前只做可重放的读取与计算，写库只在 `save`。
两处业务差异：
- 运动没有"份量换算"，缺的是项目和时长，追问更短；
- 卡路里依赖用户体重，预览不冻结数字，由保存时现算，避免用户改体重后卡上过期。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, Awaitable, Callable

from langgraph.types import interrupt

from app.workflows.exercise_record.parse import (
    merge_slots,
    normalize_command,
    parse_distance,
    parse_duration,
    parse_exercise_name,
    preview_signature,
    strip_modify_verb,
)
from app.workflows.exercise_record.state import (
    NEED_DURATION,
    NEED_EXERCISE_NAME,
    SLOT_DURATION,
    SLOT_EXERCISE_NAME,
    STATUS_CANCELLED,
    STATUS_COMPLETED,
    STATUS_FAILED,
    STATUS_RUNNING,
    STATUS_WAITING_CONFIRMATION,
    STATUS_WAITING_INPUT,
)
from app.workflows.diet_record.parse import parse_record_date
from app.workflows.record_task.state import NEED_CANDIDATE, NEED_CONFIRMATION


@dataclass
class ExerciseDeps:
    """运行时注入：项目检索、保存、时钟。不放连接与用户对象。"""

    lookup_exercise: Callable[[str], Awaitable[list[dict[str, Any]]]]
    save_record: Callable[[dict[str, Any], dict[str, Any]], Awaitable[dict[str, Any]]]
    clock: Callable[[], datetime]


def _item_snapshot(item: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": item.get("id"),
        "name": item.get("name"),
        "category": item.get("category"),
        "caloriePerUnit": item.get("caloriePerUnit"),
        "unitType": item.get("unitType"),
        "metValue": item.get("metValue"),
    }


def build_nodes(deps: ExerciseDeps) -> dict[str, Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]]:
    async def validate(state: dict[str, Any]) -> dict[str, Any]:
        patch: dict[str, Any] = {}
        now = deps.clock()
        if not state.get("record_date"):
            # "昨天跑了30分钟"要落在昨天，不能因为没显式日期就算今天。
            description = str(state.get("description") or "")
            patch["record_date"] = (
                parse_record_date(description, now.date()) or now.date().isoformat()
            )

        effective = {**state, **patch}
        missing: list[str] = []
        if not effective.get("exercise_name"):
            missing.append(SLOT_EXERCISE_NAME)
        duration = effective.get("duration_min")
        if duration is None or float(duration) <= 0:
            missing.append(SLOT_DURATION)
        patch["missing_slots"] = missing
        patch["status"] = STATUS_WAITING_INPUT if missing else STATUS_RUNNING
        return patch

    async def ask_missing(state: dict[str, Any]) -> dict[str, Any]:
        missing = list(state.get("missing_slots") or [])
        waiting = NEED_EXERCISE_NAME if SLOT_EXERCISE_NAME in missing else NEED_DURATION
        message = _missing_message(missing, state)
        payload = interrupt(
            {
                "kind": waiting,
                "missingSlots": missing,
                "exerciseName": state.get("exercise_name"),
                "durationMin": state.get("duration_min"),
                "message": message,
            }
        )
        command = normalize_command(payload, waiting=waiting)
        kind = command.get("kind")

        if kind == "cancel":
            return {"status": STATUS_CANCELLED, "decision": "cancel", "missing_slots": []}
        if kind != "supplement":
            return {"ask": message, "error": {"code": "COMMAND_MISMATCH", "waiting": waiting}}

        patch = _parse_supplement(str(command.get("text") or ""), state)
        if not patch:
            return {"ask": message, "error": {"code": "SUPPLEMENT_UNPARSED", "waiting": waiting}}
        merged = merge_slots(state, patch)
        merged.pop("error", None)
        merged["ask"] = None
        return merged

    async def lookup_item(state: dict[str, Any]) -> dict[str, Any]:
        name = str(state.get("exercise_name") or "").strip()
        if not name:
            return {"exercise_candidates": [], "exercise_item_id": None}
        if state.get("matched_for") == name and state.get("exercise_candidates"):
            return {}
        candidates = list(await deps.lookup_exercise(name))
        patch: dict[str, Any] = {
            "matched_for": name,
            "match_type": "EXACT" if len(candidates) == 1 else ("AMBIGUOUS" if candidates else "NOT_FOUND"),
            "exercise_candidates": [_item_snapshot(item) for item in candidates],
        }
        if not candidates:
            # 没有匹配项就不能编 ID：清掉名字回到追问，让用户换个说法。
            patch.update(
                exercise_name=None,
                exercise_item_id=None,
                item_snapshot=None,
                error={"code": "EXERCISE_NOT_FOUND", "exerciseName": name},
            )
        elif len(candidates) == 1:
            patch.update(
                exercise_item_id=candidates[0].get("id"),
                item_snapshot=_item_snapshot(candidates[0]),
                error=None,
            )
        else:
            patch.update(exercise_item_id=None, item_snapshot=None, error=None)
        return patch

    async def choose_item(state: dict[str, Any]) -> dict[str, Any]:
        candidates = list(state.get("exercise_candidates") or [])
        message = "运动库里有几个相近的项目，选一个再继续。"
        payload = interrupt(
            {
                "kind": NEED_CANDIDATE,
                "exerciseName": state.get("exercise_name"),
                "candidates": candidates,
                "message": message,
            }
        )
        command = normalize_command(payload, waiting=NEED_CANDIDATE)
        kind = command.get("kind")

        if kind == "cancel":
            return {"status": STATUS_CANCELLED, "decision": "cancel"}
        if kind in ("select_exercise", "select"):
            target = command.get("exerciseItemId", command.get("itemId"))
            chosen = next(
                (item for item in candidates if str(item.get("id")) == str(target)),
                None,
            )
            if chosen is None:
                return {"ask": message, "error": {"code": "CANDIDATE_INVALID", "exerciseItemId": target}}
            return {
                "exercise_item_id": chosen.get("id"),
                "item_snapshot": _item_snapshot(chosen),
                "ask": None,
                "error": None,
            }
        if kind == "supplement":
            name = parse_exercise_name(str(command.get("text") or ""))
            if not name:
                return {"ask": message, "error": {"code": "SUPPLEMENT_UNPARSED", "waiting": NEED_CANDIDATE}}
            return {
                "exercise_name": name,
                "exercise_item_id": None,
                "item_snapshot": None,
                "exercise_candidates": [],
                "matched_for": None,
                "error": None,
            }
        return {"ask": message, "error": {"code": "COMMAND_MISMATCH", "waiting": NEED_CANDIDATE}}

    async def build_preview(state: dict[str, Any]) -> dict[str, Any]:
        signature = preview_signature(state)
        existed = state.get("preview")
        if isinstance(existed, dict) and existed.get("signature") == signature:
            return {"preview": existed, "status": STATUS_WAITING_CONFIRMATION}

        if not state.get("exercise_item_id"):
            return {"error": {"code": "PREVIEW_INCOMPLETE"}, "missing_slots": [SLOT_DURATION]}

        record_date = str(state.get("record_date") or deps.clock().date().isoformat())
        record_time = state.get("record_time")
        if not record_time:
            now = deps.clock()
            record_time = f"{record_date}T{now.strftime('%H:%M:%S')}"

        seq = int(state.get("preview_seq") or 0) + 1
        snapshot = state.get("item_snapshot") or {}
        preview = {
            "selectedExerciseId": state.get("exercise_item_id"),
            "exerciseName": snapshot.get("name") or state.get("exercise_name"),
            "durationMin": state.get("duration_min"),
            "distanceKm": state.get("distance_km"),
            "recordDate": record_date,
            "recordTime": record_time,
            "candidates": list(state.get("exercise_candidates") or []),
            "signature": signature,
            "version": seq,
        }
        return {
            "preview": preview,
            "preview_seq": seq,
            "preview_version": seq,
            "record_time": record_time,
            "operation_id": state.get("operation_id") or f"exercise:{state.get('task_id')}",
            "status": STATUS_WAITING_CONFIRMATION,
            "error": None,
        }

    async def wait_confirm(state: dict[str, Any]) -> dict[str, Any]:
        preview = state.get("preview") or {}
        payload = interrupt(
            {
                "kind": NEED_CONFIRMATION,
                "preview": preview,
                "previewVersion": state.get("preview_version"),
                "message": "请确认这条运动记录。",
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
                    "error": {"code": "PREVIEW_STALE", "expected": expected, "current": current},
                }
            return {"decision": "confirm", "status": STATUS_RUNNING}
        if kind == "modify":
            patch = _parse_modify(command.get("fields") or {}, state)
            if not patch:
                return {"error": {"code": "MODIFY_UNPARSED"}}
            merged = merge_slots(state, patch)
            merged["decision"] = "modify"
            merged["status"] = STATUS_RUNNING
            return merged
        if kind == "supplement":
            patch = _parse_supplement(str(command.get("text") or ""), state)
            if not patch:
                return {"error": {"code": "SUPPLEMENT_UNPARSED", "waiting": NEED_CONFIRMATION}}
            merged = merge_slots(state, patch)
            merged["decision"] = "modify"
            merged["status"] = STATUS_RUNNING
            return merged
        return {"error": {"code": "COMMAND_MISMATCH", "waiting": NEED_CONFIRMATION}}

    async def save(state: dict[str, Any]) -> dict[str, Any]:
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
        return {"status": STATUS_WAITING_CONFIRMATION}

    return {
        "validate": validate,
        "ask_missing": ask_missing,
        "lookup_item": lookup_item,
        "choose_item": choose_item,
        "build_preview": build_preview,
        "wait_confirm": wait_confirm,
        "save": save,
        "cancel": cancel,
        "stale": stale,
    }


def _missing_message(missing: list[str], state: dict[str, Any]) -> str:
    name = state.get("exercise_name")
    parts: list[str] = []
    if SLOT_EXERCISE_NAME in missing:
        parts.append("具体做了什么运动")
    if SLOT_DURATION in missing:
        parts.append(f"{name}运动了多久（比如 30 分钟）" if name else "运动了多久（比如 30 分钟）")
    return "还差一点信息：" + "、".join(parts) + "？"


def _parse_supplement(text: str, state: dict[str, Any]) -> dict[str, Any]:
    lowered = (text or "").strip()
    if not lowered:
        return {}
    # "改成40分钟"里的"改成"不是项目名：先剥掉动词再解析，否则会被当成
    # 一个叫「改成」的项目，把原有项目清空并弹回"做了什么运动"。
    stripped = strip_modify_verb(lowered)
    explicit_rename = stripped != lowered

    patch: dict[str, Any] = {}
    duration = parse_duration(stripped)
    if duration:
        patch["duration_min"] = duration
    distance = parse_distance(stripped)
    if distance:
        patch["distance_km"] = distance

    if explicit_rename:
        # 用户明说换项目（"换成游泳"）：项目变了，时长沿用原值。
        name = parse_exercise_name(stripped)
        if name and name != state.get("exercise_name"):
            patch["exercise_name"] = name
    elif not state.get("exercise_name"):
        name = parse_exercise_name(stripped)
        if name:
            patch["exercise_name"] = name
    elif duration or distance:
        # 已有项目时，剩余文字可能是在换项目（"改游泳"），只接受短名字。
        if len(stripped) <= 8:
            name = parse_exercise_name(stripped)
            if name and name != state.get("exercise_name"):
                patch.setdefault("exercise_name", name)
    return patch


def _parse_modify(fields: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
    """修改命令只接受白名单字段：卡路里由保存时按最新体重重算。"""
    allowed = {"exerciseName", "durationMin", "distanceKm", "recordDate"}
    if not isinstance(fields, dict):
        return {}
    patch: dict[str, Any] = {}
    for key, value in fields.items():
        if key not in allowed or value is None:
            continue
        if key == "exerciseName":
            patch["exercise_name"] = str(value).strip()
        elif key == "durationMin":
            try:
                minutes = int(float(value))
            except (TypeError, ValueError):
                continue
            if minutes > 0:
                patch["duration_min"] = minutes
        elif key == "distanceKm":
            try:
                distance = float(value)
            except (TypeError, ValueError):
                continue
            if distance > 0:
                patch["distance_km"] = distance
        elif key == "recordDate":
            try:
                patch["record_date"] = date.fromisoformat(str(value)).isoformat()
            except ValueError:
                continue
    return patch


__all__ = ["ExerciseDeps", "build_nodes"]
