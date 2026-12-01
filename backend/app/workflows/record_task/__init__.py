"""记录类任务的共用流程骨架。

- `state`：状态取值、等待类型、节点名
- `graph`：流程图接线
- `runtime`：检查点路径与图编译

具体记录类型（饮食/运动）各自提供状态 schema、节点实现与路由函数。
"""

from app.workflows.record_task.graph import build_flow_graph
from app.workflows.record_task.runtime import (
    WorkflowUnavailable,
    compile_flow,
    resolve_checkpoint_path,
)
from app.workflows.record_task.state import (
    ACTIVE_STATUSES,
    NEED_CANDIDATE,
    NEED_CONFIRMATION,
    NEED_INPUT,
    RECURSION_LIMIT,
    STATUS_CANCELLED,
    STATUS_COMPLETED,
    STATUS_EXPIRED,
    STATUS_FAILED,
    STATUS_RUNNING,
    STATUS_WAITING_CONFIRMATION,
    STATUS_WAITING_INPUT,
    TERMINAL_STATUSES,
    WAITING_STATUSES,
    FlowNames,
)

__all__ = [
    "ACTIVE_STATUSES",
    "FlowNames",
    "NEED_CANDIDATE",
    "NEED_CONFIRMATION",
    "NEED_INPUT",
    "RECURSION_LIMIT",
    "STATUS_CANCELLED",
    "STATUS_COMPLETED",
    "STATUS_EXPIRED",
    "STATUS_FAILED",
    "STATUS_RUNNING",
    "STATUS_WAITING_CONFIRMATION",
    "STATUS_WAITING_INPUT",
    "TERMINAL_STATUSES",
    "WAITING_STATUSES",
    "WorkflowUnavailable",
    "build_flow_graph",
    "compile_flow",
    "resolve_checkpoint_path",
]
