"""记录类任务（饮食/运动/体重）的共用契约。

这里只放**与业务无关**的东西：任务状态、等待类型、流程节点名。
具体槽位、候选、预览结构由各记录类型自己定义，避免通用层猜业务。
"""

from __future__ import annotations

from dataclasses import dataclass

# 任务状态：与计划 §5 一致，所有记录类型共用同一套取值。
STATUS_RUNNING = "RUNNING"
STATUS_WAITING_INPUT = "WAITING_INPUT"
STATUS_WAITING_CONFIRMATION = "WAITING_CONFIRMATION"
STATUS_COMPLETED = "COMPLETED"
STATUS_CANCELLED = "CANCELLED"
STATUS_EXPIRED = "EXPIRED"
STATUS_FAILED = "FAILED"

ACTIVE_STATUSES = frozenset({STATUS_RUNNING, STATUS_WAITING_INPUT, STATUS_WAITING_CONFIRMATION})
WAITING_STATUSES = frozenset({STATUS_WAITING_INPUT, STATUS_WAITING_CONFIRMATION})
TERMINAL_STATUSES = frozenset({STATUS_COMPLETED, STATUS_CANCELLED, STATUS_EXPIRED, STATUS_FAILED})

# 等待类型：恢复时必须与当前等待类型匹配，不能把"确认"当成补参。
NEED_INPUT = "need_input"
NEED_CANDIDATE = "need_candidate"
NEED_CONFIRMATION = "need_confirmation"

# 一轮任务允许的节点执行上限：缺参→追问→补参 循环若干次也不会失控。
RECURSION_LIMIT = 30


@dataclass(frozen=True)
class FlowNames:
    """流程节点名。默认是一套通用叫法，旧图可覆盖以保持兼容。"""

    validate: str = "validate"
    ask: str = "ask_missing"
    lookup: str = "lookup_item"
    choose: str = "choose_item"
    preview: str = "build_preview"
    confirm: str = "wait_confirm"
    save: str = "save"
    cancel: str = "cancel"
    stale: str = "stale"

    def nodes(self) -> tuple[str, ...]:
        return (
            self.validate,
            self.ask,
            self.lookup,
            self.choose,
            self.preview,
            self.confirm,
            self.save,
            self.cancel,
            self.stale,
        )
