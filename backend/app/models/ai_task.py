"""AI 工作流任务的业务持久化。

三张表的职责严格分开，不能合并：

- `ai_workflow_task`：任务是谁的、现在什么状态、预览到第几版。**不是**槽位真相，
  槽位在 LangGraph checkpoint 里；这张表是给列表/恢复/过期的展示投影。
- `ai_workflow_command`：一次恢复命令的回执。`(task_id, request_id)` 唯一，
  保证同一个请求重放时不会推进两次图。
- `ai_workflow_effect`：保存动作的永久结果。`(task_id, action_type)` 唯一，
  业务提交与它同事务。任务完成后也不清理，旧确认不能复活任务再写一条。

时间只存 MySQL datetime（本地时间），与项目其他表一致；接口输出时统一带时区。
"""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import (
    BigInteger,
    Index,
    DateTime,
    ForeignKey,
    Integer,
    JSON,
    String,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base
from app.models.user import BigIntPK

# 与 workflows/diet_record/state.py 的状态取值一一对应（避免模型层反向依赖工作流包）
TASK_STATUSES = (
    "RUNNING",
    "WAITING_INPUT",
    "WAITING_CONFIRMATION",
    "COMPLETED",
    "CANCELLED",
    "EXPIRED",
    "FAILED",
)
ACTIVE_STATUSES = ("RUNNING", "WAITING_INPUT", "WAITING_CONFIRMATION")


class AiWorkflowTask(Base):
    __tablename__ = "ai_workflow_task"
    __table_args__ = (
        UniqueConstraint("task_id", name="uk_ai_wf_task_id"),
        UniqueConstraint("user_id", "request_id", name="uk_ai_wf_task_user_request"),
        Index("ix_ai_workflow_task_user_type_status", "user_id", "task_type", "status"),
    )

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    # 对外暴露的任务号；thread_id 由服务端按它生成，不接受浏览器指定。
    task_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    # 新建请求的幂等键：同用户同 requestId 同摘要返回同一 taskId。
    request_id: Mapped[str | None] = mapped_column(String(64))
    # 同一 requestId 换了内容时必须 409，不能把旧任务当成新请求的结果返回。
    request_digest: Mapped[str | None] = mapped_column(String(64))
    user_id: Mapped[int] = mapped_column(
        BigIntPK, ForeignKey("user.id", ondelete="CASCADE"), nullable=False, index=True
    )
    conversation_id: Mapped[str | None] = mapped_column(String(64))
    # 记录类型：diet_record / exercise_record。两类任务各有自己的活跃任务，
    # 查询与恢复都按它选服务，不能靠任务号前缀猜。
    task_type: Mapped[str] = mapped_column(
        String(24), nullable=False, default="diet_record", server_default="diet_record"
    )
    graph_version: Mapped[str] = mapped_column(String(32), nullable=False)
    state_schema_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    status: Mapped[str] = mapped_column(String(24), nullable=False, index=True)
    # 任务版本：每成功处理一条命令 +1，用于 expectedVersion 的 CAS。
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    preview_version: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime)
    # 保存成功后的 diet_record.id，供"已完成后再次查询"直接返回原结果。
    result_ref: Mapped[int | None] = mapped_column(BigInteger)
    error_code: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now()
    )


class AiWorkflowCommand(Base):
    __tablename__ = "ai_workflow_command"
    __table_args__ = (
        UniqueConstraint("task_id", "request_id", name="uk_ai_wf_command_task_request"),
    )

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    task_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    request_id: Mapped[str] = mapped_column(String(64), nullable=False)
    # 摘要不同 = 同一 requestId 被拿去提交了别的命令，必须 409 而不是重放。
    payload_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    action: Mapped[str] = mapped_column(String(24), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="accepted")
    # 命令占位时图所在的 checkpoint；重启后据此判断"图是否已经消费过这条命令"。
    from_checkpoint: Mapped[str | None] = mapped_column(String(64))
    from_version: Mapped[int | None] = mapped_column(Integer)
    to_version: Mapped[int | None] = mapped_column(Integer)
    response: Mapped[dict | None] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())


class AiWorkflowEffect(Base):
    __tablename__ = "ai_workflow_effect"
    __table_args__ = (
        UniqueConstraint("task_id", "action_type", name="uk_ai_wf_effect_task_action"),
    )

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    task_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    action_type: Mapped[str] = mapped_column(String(24), nullable=False)
    # 确认前就固定的 operationId；重试不生成新值。
    operation_id: Mapped[str] = mapped_column(String(64), nullable=False)
    request_digest: Mapped[str] = mapped_column(String(64), nullable=False)
    record_id: Mapped[int | None] = mapped_column(BigInteger)
    result: Mapped[dict | None] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
