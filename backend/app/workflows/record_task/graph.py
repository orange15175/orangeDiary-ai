"""记录类任务的通用流程图。

这里只描述**流程骨架**：校验 → 追问 / 查候选 / 选候选 → 预览 → 确认 → 保存。
每条边都不产生副作用，写库只发生在 `save` 节点；各记录类型只需提供
节点实现、两个路由函数和状态 schema。

为什么路由函数不放进通用层：它们要读具体字段（`food_item_id` / `exercise_item_id`），
放进通用层就得猜业务键名，反而更脆。
"""

from __future__ import annotations

from typing import Any, Callable, Mapping

from langgraph.graph import END, START, StateGraph

from app.workflows.record_task.state import RECURSION_LIMIT, FlowNames

Node = Callable[[dict[str, Any]], Any]
Router = Callable[[dict[str, Any]], str]


def build_flow_graph(
    *,
    schema: Any,
    nodes: Mapping[str, Node],
    route_validate: Router,
    route_confirm: Router,
    names: FlowNames = FlowNames(),
) -> StateGraph:
    """按统一的骨架接线。

    `nodes` 必须包含 `names.nodes()` 里的全部名字；缺一个就立即报错，
    而不是等到运行时才出现 "node not found"。
    """
    missing = [name for name in names.nodes() if name not in nodes]
    if missing:
        raise ValueError(f"记录流程缺少节点: {missing}")

    builder = StateGraph(schema)
    for name, node in nodes.items():
        builder.add_node(name, node)

    builder.add_edge(START, names.validate)
    builder.add_conditional_edges(
        names.validate,
        route_validate,
        {
            names.ask: names.ask,
            names.lookup: names.lookup,
            names.choose: names.choose,
            names.preview: names.preview,
            names.cancel: names.cancel,
        },
    )
    builder.add_edge(names.ask, names.validate)
    builder.add_edge(names.lookup, names.validate)
    builder.add_edge(names.choose, names.validate)
    builder.add_edge(names.preview, names.confirm)
    builder.add_conditional_edges(
        names.confirm,
        route_confirm,
        {
            names.save: names.save,
            names.cancel: names.cancel,
            names.stale: names.stale,
            names.validate: names.validate,
        },
    )
    builder.add_edge(names.save, END)
    builder.add_edge(names.cancel, END)
    builder.add_edge(names.stale, END)
    return builder


__all__ = ["RECURSION_LIMIT", "build_flow_graph"]
