"""运动记录任务（LangGraph）。

与饮食任务共用 `record_task` 的流程骨架：缺参追问、候选选择、确认前中断、
预览版本校验、确认后唯一写入口。
"""

from app.workflows.exercise_record.graph import build_graph
from app.workflows.exercise_record.state import (
    GRAPH_VERSION,
    TASK_TYPE,
    ExerciseRecordState,
    initial_state,
    public_snapshot,
)

__all__ = [
    "GRAPH_VERSION",
    "TASK_TYPE",
    "ExerciseRecordState",
    "build_graph",
    "initial_state",
    "public_snapshot",
]
