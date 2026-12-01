"""饮食记录工作流的状态定义。

约束（对应计划 §4）：

- 状态必须 JSON 可序列化。不放 AsyncSession、模型客户端、JWT、完整 User 对象。
- Decimal 与日期一律存字符串，避免 checkpointer 反序列化后类型漂移。
- `user_id` 由服务端注入，永不接受客户端传入。

`preview_seq` 与 `preview_version` 分开存：前者是单调计数器，后者是暴露给
用户/接口的版本号。重放节点时只读取 state 里的旧值做 +1，不会因为重跑而跳版本。
"""

from __future__ import annotations

from typing import Any, TypedDict

STATE_SCHEMA_VERSION = 1
GRAPH_VERSION = "diet-record-v1"

# 任务状态与等待类型统一放在 record_task 层：饮食/运动共用同一套取值。
from app.workflows.record_task.state import (  # noqa: E402 - 常量需紧跟版本号定义
    ACTIVE_STATUSES,
    STATUS_CANCELLED,
    STATUS_COMPLETED,
    STATUS_EXPIRED,
    STATUS_FAILED,
    STATUS_RUNNING,
    STATUS_WAITING_CONFIRMATION,
    STATUS_WAITING_INPUT,
    WAITING_STATUSES,
)

# 饮食特有的等待细分：恢复时按它决定把一句话解释成"补重量"还是"补食物名"。
NEED_WEIGHT = "need_weight"
NEED_FOOD_NAME = "need_food_name"
NEED_CANDIDATE = "need_candidate"
NEED_CONFIRMATION = "need_confirmation"

# 缺参槽位名，与 intent 层的 missing_slots 保持同一套叫法
SLOT_FOOD_NAME = "food_name"
SLOT_AMOUNT = "amount_g"
SLOT_MEAL = "meal_type"

MEAL_TYPES = ("breakfast", "lunch", "dinner", "snack")


class DietRecordState(TypedDict, total=False):
    # ---- 元信息 ----
    schema_version: int
    graph_version: str
    task_id: str
    user_id: int
    conversation_id: str | None
    status: str

    # ---- 槽位（用户原始表达 + 规范化结果）----
    description: str
    food_name: str | None
    quantity: float | None
    unit: str | None
    quantity_g: float | None
    meal_type: str | None
    record_date: str | None  # YYYY-MM-DD
    record_time: str | None  # ISO 本地时间，预览生成时冻结
    missing_slots: list[str]
    # 本轮给用户的追问原文，接口直接回传，避免前后端各写一套文案
    ask: str | None

    # ---- 食物匹配 ----
    food_candidates: list[dict[str, Any]]
    matched_for: str | None
    food_item_id: int | None
    food_snapshot: dict[str, Any] | None
    match_type: str | None

    # ---- 预览与确认 ----
    preview: dict[str, Any] | None
    preview_seq: int
    preview_version: int

    # ---- 出口 ----
    decision: str | None  # confirm / modify / cancel / confirm_stale
    operation_id: str | None
    record_id: int | None
    record: dict[str, Any] | None

    # ---- 可安全回传的错误 ----
    error: dict[str, Any] | None
    last_command_id: str | None


def initial_state(
    *,
    task_id: str,
    user_id: int,
    conversation_id: str | None = None,
    description: str = "",
    food_name: str | None = None,
    quantity: float | None = None,
    unit: str | None = None,
    quantity_g: float | None = None,
    meal_type: str | None = None,
    record_date: str | None = None,
) -> DietRecordState:
    """新建任务的起始状态。槽位可以来自意图分类，也可以全空由后续补参填。"""
    return DietRecordState(
        schema_version=STATE_SCHEMA_VERSION,
        graph_version=GRAPH_VERSION,
        task_id=task_id,
        user_id=user_id,
        conversation_id=conversation_id,
        status=STATUS_RUNNING,
        description=description,
        food_name=food_name,
        quantity=quantity,
        unit=unit,
        quantity_g=quantity_g,
        meal_type=meal_type,
        record_date=record_date,
        record_time=None,
        missing_slots=[],
        ask=None,
        food_candidates=[],
        matched_for=None,
        food_item_id=None,
        food_snapshot=None,
        match_type=None,
        preview=None,
        preview_seq=0,
        preview_version=0,
        decision=None,
        operation_id=None,
        record_id=None,
        record=None,
        error=None,
        last_command_id=None,
    )


def public_snapshot(state: DietRecordState) -> dict[str, Any]:
    """给接口/前端的安全视图：不含 user_id，不泄露内部错误堆栈。"""
    return {
        "taskId": state.get("task_id"),
        "status": state.get("status"),
        "version": state.get("preview_seq", 0) + 1,
        "previewVersion": state.get("preview_version", 0),
        "missingSlots": list(state.get("missing_slots") or []),
        "foodName": state.get("food_name"),
        "quantityG": state.get("quantity_g"),
        "mealType": state.get("meal_type"),
        "recordDate": state.get("record_date"),
        "recordTime": state.get("record_time"),
        "recordPreview": state.get("preview"),
        "foodCandidates": state.get("food_candidates") or [],
        "recordId": state.get("record_id"),
        "error": state.get("error"),
    }
