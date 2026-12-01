"""饮食版图运行时：在通用基座上处理启用开关与 saver 生命周期。

只做两件事：
1. 把 checkpoint 路径解析成绝对路径（不依赖调用者 cwd，逻辑在 record_task）；
2. 在 FastAPI lifespan 里打开/关闭一个进程级 saver，避免每请求重新 setup。

初始化失败直接抛 `WorkflowUnavailable`，由接口层转 503——不偷偷退回内存模式，
否则"重启可恢复"就成了假话。
"""

from __future__ import annotations

import logging
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path
from typing import AsyncIterator

from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

from app.workflows.diet_record.graph import RECURSION_LIMIT, build_graph
from app.workflows.diet_record.nodes import DietDeps
from app.workflows.diet_record.state import GRAPH_VERSION
from app.workflows.record_task.runtime import (
    BACKEND_ROOT,
    WorkflowUnavailable,
    compile_flow,
    resolve_checkpoint_path,
)

log = logging.getLogger("orange-diary-ai.diet-workflow")


class DietWorkflow:
    """进程级 saver 持有者。图按请求依赖重新编译，saver 复用。"""

    def __init__(self, saver, db_path: Path) -> None:
        self._saver = saver
        self.db_path = db_path

    @property
    def saver(self):
        """共享给其他记录类型（运动）复用，避免同一个 SQLite 文件开两个 saver。"""
        return self._saver

    def graph_for(self, deps: DietDeps):
        return compile_graph(self._saver, deps)


_workflow: DietWorkflow | None = None
_stack: AsyncExitStack | None = None


def compile_graph(saver, deps: DietDeps):
    return compile_flow(saver, lambda: build_graph(deps), GRAPH_VERSION)


@asynccontextmanager
async def open_graph(deps: DietDeps, db_path: Path) -> AsyncIterator[object]:
    """测试用：在局部作用域打开一个独立 saver。"""
    try:
        db_path.parent.mkdir(parents=True, exist_ok=True)
        async with AsyncSqliteSaver.from_conn_string(str(db_path)) as saver:
            yield compile_graph(saver, deps)
    except WorkflowUnavailable:
        raise
    except Exception as error:  # noqa: BLE001 - 存储层异常统一转 503
        raise WorkflowUnavailable(str(error)) from error


async def init_workflow(settings) -> None:
    """FastAPI lifespan 调用。失败不阻断启动，但任务接口会回 503。

    选择"启动不失败"是因为普通聊天/RAG 不依赖它；把整个服务拖起来反而更糟。
    """
    global _workflow, _stack
    if not getattr(settings, "ai_diet_workflow_enabled", False):
        log.info("饮食任务工作流未启用（AI_DIET_WORKFLOW_ENABLED=false）")
        return
    if _workflow is not None:
        return
    path = resolve_checkpoint_path(getattr(settings, "ai_diet_checkpoint_path", ""))
    stack = AsyncExitStack()
    try:
        saver = await stack.enter_async_context(AsyncSqliteSaver.from_conn_string(str(path)))
        _stack = stack
        _workflow = DietWorkflow(saver, path)
        log.info("饮食任务工作流已启用，checkpoint=%s", path)
    except Exception as error:  # noqa: BLE001 - 存储不可用不应拖垮启动
        await stack.aclose()
        log.error("饮食任务工作流初始化失败：%s", error.__class__.__name__)


async def close_workflow() -> None:
    global _workflow, _stack
    if _stack is not None:
        await _stack.aclose()
    _workflow = None
    _stack = None


def get_workflow() -> DietWorkflow:
    if _workflow is None:
        raise WorkflowUnavailable("饮食任务工作流不可用")
    return _workflow


def workflow_ready() -> bool:
    return _workflow is not None


__all__ = [
    "BACKEND_ROOT",
    "DietWorkflow",
    "RECURSION_LIMIT",
    "WorkflowUnavailable",
    "close_workflow",
    "compile_graph",
    "get_workflow",
    "init_workflow",
    "open_graph",
    "resolve_checkpoint_path",
    "workflow_ready",
]
