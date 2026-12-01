"""运动记录任务的状态定义。

与饮食任务共用流程骨架（`record_task`），但槽位独立：运动没有克数、餐次、
份量换算，只有项目、时长、可选距离。约束与饮食一致：状态必须 JSON 可序列化。
"""

from __future__ import annotations

from typing import Any, TypedDict

from app.workflows.record_task.state import (
    STATUS_CANCELLED,
    STATUS_COMPLETED,
    STATUS_EXPIRED,
    STATUS_FAILED,
    STATUS_RUNNING,
    STATUS_WAITING_CONFIRMATION,
    STATUS_WAITING_INPUT,
)

STATE_SCHEMA_VERSION = 1
GRAPH_VERSION = "exercise-record-v1"
TASK_TYPE = "exercise_record"

# 等待细分：恢复时决定一句话该解释成"补项目"还是"补时长"。
NEED_EXERCISE_NAME = "need_exercise_name"
NEED_DURATION = "need_duration"

SLOT_EXERCISE_NAME = "exercise_name"
SLOT_DURATION = "duration_min"


class ExerciseRecordState(TypedDict, total=False):
    # ---- 元信息 ----
    schema_version: int
    graph_version: str
    task_id: str
    user_id: int
    conversation_id: str | None
    status: str

    # ---- 槽位 ----
    description: str
    exercise_name: str | None
    duration_min: int | None
    distance_km: float | None
    record_date: str | None  # YYYY-MM-DD
    record_time: str | None  # ISO 本地时间，首次预览时冻结
    missing_slots: list[str]
    ask: str | None

    # ---- 项目匹配 ----
    exercise_candidates: list[dict[str, Any]]
    matched_for: str | None
    exercise_item_id: int | None
    item_snapshot: dict[str, Any] | None
    match_type: str | None

    # ---- 预览与确认 ----
    preview: dict[str, Any] | None
    preview_seq: int
    preview_version: int

    # ---- 出口 ----
    decision: str | None
    operation_id: str | None
    record_id: int | None
    record: dict[str, Any] | None

    # ---- 安全错误 ----
    error: dict[str, Any] | None
    last_command_id: str | None


def initial_state(
    *,
    task_id: str,
    user_id: int,
    conversation_id: str | None = None,
    description: str = "",
    exercise_name: str | None = None,
    duration_min: int | None = None,
    distance_km: float | None = None,
    record_date: str | None = None,
) -> ExerciseRecordState:
    return ExerciseRecordState(
        schema_version=STATE_SCHEMA_VERSION,
        graph_version=GRAPH_VERSION,
        task_id=task_id,
        user_id=user_id,
        conversation_id=conversation_id,
        status=STATUS_RUNNING,
        description=description,
        exercise_name=exercise_name,
        duration_min=duration_min,
        distance_km=distance_km,
        record_date=record_date,
        record_time=None,
        missing_slots=[],
        ask=None,
        exercise_candidates=[],
        matched_for=None,
        exercise_item_id=None,
        item_snapshot=None,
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


def public_snapshot(state: ExerciseRecordState) -> dict[str, Any]:
    """接口安全视图：与饮食卡结构对齐，前端可以复用同一套渲染逻辑。"""
    return {
        "taskId": state.get("task_id"),
        "status": state.get("status"),
        "version": state.get("preview_seq", 0) + 1,
        "previewVersion": state.get("preview_version", 0),
        "missingSlots": list(state.get("missing_slots") or []),
        "exerciseName": state.get("exercise_name"),
        "durationMin": state.get("duration_min"),
        "distanceKm": state.get("distance_km"),
        "recordDate": state.get("record_date"),
        "recordTime": state.get("record_time"),
        "exercisePreview": state.get("preview"),
        "exerciseCandidates": state.get("exercise_candidates") or [],
        "recordId": state.get("record_id"),
        "error": state.get("error"),
    }


__all__ = [
    "GRAPH_VERSION",
    "NEED_DURATION",
    "NEED_EXERCISE_NAME",
    "SLOT_DURATION",
    "SLOT_EXERCISE_NAME",
    "STATE_SCHEMA_VERSION",
    "TASK_TYPE",
    "ExerciseRecordState",
    "initial_state",
    "public_snapshot",
]
