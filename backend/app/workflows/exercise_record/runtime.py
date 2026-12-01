"""运动记录图的运行时：复用饮食任务已经打开的进程级 saver。

为什么不再开一个 saver：同一个 SQLite 文件开两个 AsyncSqliteSaver，写锁会互相
等待，checkpoint 也可能读到对方未提交的页。两类任务只是 thread 前缀不同，
共用一个 saver 完全够用，也避免"两个进程各有一份 checkpoint"的变体故障。
"""

from __future__ import annotations

from pathlib import Path

from app.workflows.exercise_record.graph import build_graph
from app.workflows.exercise_record.nodes import ExerciseDeps
from app.workflows.exercise_record.state import GRAPH_VERSION
from app.workflows.record_task.runtime import WorkflowUnavailable, compile_flow


class ExerciseWorkflow:
    """持有共享 saver，只负责按运动依赖编译图。"""

    def __init__(self, saver, db_path: Path) -> None:
        self._saver = saver
        self.db_path = db_path

    def graph_for(self, deps: ExerciseDeps):
        return compile_flow(self._saver, lambda: build_graph(deps), GRAPH_VERSION)


def get_workflow() -> ExerciseWorkflow:
    """取共享 saver。工作流未初始化时抛 WorkflowUnavailable（接口转 503）。"""
    from app.workflows.diet_record.runtime import get_workflow as diet_workflow

    holder = diet_workflow()
    return ExerciseWorkflow(holder.saver, holder.db_path)


def workflow_ready() -> bool:
    from app.workflows.diet_record.runtime import workflow_ready as diet_ready

    return diet_ready()


__all__ = ["ExerciseWorkflow", "GRAPH_VERSION", "WorkflowUnavailable", "get_workflow", "workflow_ready"]
