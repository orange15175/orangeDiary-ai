"""记录类任务的运行时基座：检查点路径解析与图编译。

不放具体图，也不管开关——各记录类型自己决定启用条件。
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Callable

log = logging.getLogger("orange-diary-ai.record-workflow")

BACKEND_ROOT = Path(__file__).resolve().parents[3]


class WorkflowUnavailable(RuntimeError):
    """检查点存储不可用。接口层据此返回 503，而不是假装任务已创建。"""


def resolve_checkpoint_path(configured: str | None, backend_root: Path = BACKEND_ROOT) -> Path:
    """配置值可以是绝对路径，也可以是相对 backend 根目录的路径。

    相对路径必须基于 backend 根解析：uvicorn 从仓库根启动和从 backend 启动
    都必须落到同一个文件，否则会出现"两个进程各有一份 checkpoint"。
    """
    raw = (configured or "").strip()
    path = Path(raw) if raw else Path("var") / "langgraph" / "checkpoints.sqlite"
    if not path.is_absolute():
        path = backend_root / path
    return path


def compile_flow(saver: Any, builder_fn: Callable[[], Any], name: str):
    """编译一张图并绑定同一个 saver。

    `builder_fn` 用闭包传依赖：图按请求重新编译，saver 复用，避免每请求重开文件。
    """
    return builder_fn().compile(checkpointer=saver, name=name)


__all__ = ["BACKEND_ROOT", "WorkflowUnavailable", "compile_flow", "resolve_checkpoint_path"]
