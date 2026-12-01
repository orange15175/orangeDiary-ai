"""饮食记录图：路由规则 + 通用流程接线。

流程骨架（校验 → 追问/查库/选择 → 预览 → 确认 → 保存）在
`app/workflows/record_task/graph.py`；这里只保留饮食特有的字段判断。

条件边的判断只读状态，不产生副作用；所有写操作集中在 `save`。这样恢复时
重放任意前置节点都不会写库。
"""

from __future__ import annotations

from typing import Any

from app.workflows.diet_record.nodes import DietDeps, build_nodes
from app.workflows.diet_record.state import (
    STATUS_CANCELLED,
    STATUS_FAILED,
    DietRecordState,
)
from app.workflows.record_task.graph import build_flow_graph
from app.workflows.record_task.state import RECURSION_LIMIT, FlowNames

# 保留旧节点名：已有检查点按 thread 记录 next 节点，改名会让待确认任务接不上。
FLOW = FlowNames(lookup="lookup_food", choose="choose_food")


def route_validate(state: dict[str, Any]) -> str:
    if state.get("decision") == "cancel" or state.get("status") == STATUS_CANCELLED:
        return FLOW.cancel
    if state.get("missing_slots"):
        return FLOW.ask
    if not state.get("food_item_id"):
        # 候选已查过且多于一个才进选择；否则重新查库。
        if len(state.get("food_candidates") or []) > 1 and state.get("matched_for") == state.get("food_name"):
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
    # modify / 补充：回到校验，重建预览后再暂停确认。
    return FLOW.validate


def build_graph(deps: DietDeps):
    """按注入的依赖编译图。saver 由 runtime 在外层 compile 时绑定。"""
    return build_flow_graph(
        schema=DietRecordState,
        nodes=build_nodes(deps),
        route_validate=route_validate,
        route_confirm=route_confirm,
        names=FLOW,
    )


__all__ = ["FLOW", "RECURSION_LIMIT", "build_graph", "route_confirm", "route_validate"]
