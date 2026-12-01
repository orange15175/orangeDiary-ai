"""运动记录图：路由规则 + 通用流程接线。

与饮食图共用 `record_task` 的骨架，只在路由里判断运动自己的字段
（`exercise_item_id` / `exercise_candidates`）。
"""

from __future__ import annotations

from typing import Any

from app.workflows.exercise_record.nodes import ExerciseDeps, build_nodes
from app.workflows.exercise_record.state import (
    STATUS_CANCELLED,
    STATUS_FAILED,
    ExerciseRecordState,
)
from app.workflows.record_task.graph import build_flow_graph
from app.workflows.record_task.state import RECURSION_LIMIT, FlowNames

FLOW = FlowNames()


def route_validate(state: dict[str, Any]) -> str:
    if state.get("decision") == "cancel" or state.get("status") == STATUS_CANCELLED:
        return FLOW.cancel
    if state.get("missing_slots"):
        return FLOW.ask
    if not state.get("exercise_item_id"):
        if len(state.get("exercise_candidates") or []) > 1 and state.get("matched_for") == state.get("exercise_name"):
            return FLOW.choose
        return FLOW.lookup
    return FLOW.preview


def route_confirm(state: dict[str, Any]) -> str:
    decision = state.get("decision")
    if decision == "confirm":
        return FLOW.save
    if decision == "cancel" or state.get("status") == STATUS_CANCELLED:
        return FLOW.cancel
    if decision == "confirm_stale":
        return FLOW.stale
    if state.get("status") == STATUS_FAILED:
        return FLOW.stale
    return FLOW.validate


def build_graph(deps: ExerciseDeps):
    return build_flow_graph(
        schema=ExerciseRecordState,
        nodes=build_nodes(deps),
        route_validate=route_validate,
        route_confirm=route_confirm,
        names=FLOW,
    )


__all__ = ["FLOW", "RECURSION_LIMIT", "build_graph", "route_confirm", "route_validate"]
