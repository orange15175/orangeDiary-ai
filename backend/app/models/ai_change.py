"""受控写操作（M4）的变更单。

一张表只干一件事：把"用户看到的预览"和"将要执行的写入"绑成同一个可审计对象。
三个字段承担主要约束：

- `change_id` 唯一：确认接口幂等键。重复确认读回同一条记录，不会写第二遍。
- `plan_json`：完整计划快照（目标 id、before 值、after 值、口径说明、生成用的 SQL）。
  确认时不重新问模型，也不重新解释用户的话——写的就是他看到的那份。
- `status` + `expires_at`：`PENDING` 才能确认；过期必须重新生成，不允许拿旧计划
  去改已经变过的数据。

不写进 `ai_workflow_task`：那张表的语义是"LangGraph 任务的投影"，槽位真相在
checkpoint 里。变更单没有多轮槽位收集，硬塞进去会让 `_respond_from_state` 去找
一个不存在的图状态。
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import JSON, DateTime, ForeignKey, Index, Integer, String, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base
from app.models.user import BigIntPK

CHANGE_PENDING = "PENDING"
CHANGE_APPLIED = "APPLIED"
CHANGE_CANCELLED = "CANCELLED"
CHANGE_EXPIRED = "EXPIRED"
CHANGE_STATUSES = (CHANGE_PENDING, CHANGE_APPLIED, CHANGE_CANCELLED, CHANGE_EXPIRED)

ACTION_UPDATE = "update"
ACTION_DELETE = "delete"


class AiDietChange(Base):
    __tablename__ = "ai_diet_change"
    __table_args__ = (
        UniqueConstraint("change_id", name="uk_ai_diet_change_id"),
        Index("ix_ai_diet_change_user_status", "user_id", "status"),
    )

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    # 对外暴露的变更单号，也是确认接口的路径参数与幂等键。
    change_id: Mapped[str] = mapped_column(String(64), nullable=False)
    user_id: Mapped[int] = mapped_column(
        BigIntPK, ForeignKey("user.id", ondelete="CASCADE"), nullable=False, index=True
    )
    conversation_id: Mapped[str | None] = mapped_column(String(64))
    action: Mapped[str] = mapped_column(String(16), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default=CHANGE_PENDING)
    # 计划快照：items（目标 id + before/after）、assumptions、target_sql。
    plan_json: Mapped[dict] = mapped_column(JSON, nullable=False)
    # 影响行数，展示与审计用；执行成功后才有值。
    applied_count: Mapped[int | None] = mapped_column(Integer)
    result_json: Mapped[dict | None] = mapped_column(JSON)
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    applied_at: Mapped[datetime | None] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now()
    )
