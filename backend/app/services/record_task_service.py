"""记录类任务服务骨架：把状态图接到业务表、接口与保存事务上。

三条不能含糊的线（对应计划 §5）：

1. **图状态与业务表不共享事务**。任务行、命令回执、保存效果在 MySQL；
   槽位与中断在 SQLite checkpointer。以业务结果为准，图状态可补齐。
2. **保存是短事务**。锁任务行 → 查永久 effect → 校验预览版本 → 业务服务
   写入 → 落 effect 与完成结果 → 一次提交。重试命中 effect 直接返回原 recordId。
3. **命令先占位再跑图**。占位记录 from_checkpoint，崩溃后据它判断命令是否
   已被消费，避免同一条命令把图推进两次。

饮食与运动只差在"槽位怎么初始化、预览怎么落库"这两处，所以基类保留全部
流程逻辑，子类只实现 `_deps` / `_graph_for` / `_initial_state` / `_save_record`。
两类的 thread 前缀必须不同，否则会共用同一份 checkpoint 互相覆盖。

跨事务只传 `TaskRef` 这类普通值：ORM 实体在 rollback 后会 expire，带着它跨
`_write_tx` 再读属性会触发 lazy IO（异步下直接 MissingGreenlet）。
"""

from __future__ import annotations

import hashlib
import json
import logging
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, AsyncIterator, Awaitable, Callable

from langgraph.types import Command
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings
from app.core.errors import BusinessError
from app.core.limiter import APP_ZONE
from app.models.ai_task import (
    ACTIVE_STATUSES,
    AiWorkflowCommand,
    AiWorkflowEffect,
    AiWorkflowTask,
)
from app.schemas.ai_task import TaskResumeRequest
from app.services import health_summary
from app.workflows.record_task.state import (
    RECURSION_LIMIT,
    STATUS_CANCELLED,
    STATUS_COMPLETED,
    STATUS_EXPIRED,
    STATUS_FAILED,
    STATUS_RUNNING,
    STATUS_WAITING_CONFIRMATION,
    STATUS_WAITING_INPUT,
    WAITING_STATUSES,
)

log = logging.getLogger("orange-diary-ai.record-task")

_SAFE_FAILURE = {
    "SAVE_FAILED": "保存失败，请稍后重试；这次记录还没有写入。",
    "PREVIEW_STALE": "这条预览已经更新，请刷新后重新确认。",
    "FOOD_NOT_FOUND": "食物库里没有找到这个食物，换个说法或换一种食物试试。",
    "EXERCISE_NOT_FOUND": "运动库里没有找到这个项目，换个说法或换一项运动试试。",
    "COMMAND_MISMATCH": "当前在等另一类信息，请按提示回答。",
    "SUPPLEMENT_UNPARSED": "没太理解这条补充，可以说得再具体些，比如「100克」。",
}


@dataclass(frozen=True)
class RecordTaskProfile:
    """一种记录类型的静态配置。只放"值"，不放逻辑。"""

    task_type: str  # diet_record / exercise_record，落库与前端分流都用它
    id_prefix: str  # 任务号前缀，便于人眼看日志
    thread_prefix: str  # checkpoint thread 前缀，两类必须不同
    graph_version: str
    state_schema_version: int
    save_action: str  # effect 的 action_type
    card_action: str  # 前端卡片动作名
    preview_field: str  # 响应里预览字段名
    ttl_hours_setting: str  # 过期时长取哪个配置项
    active_conflict: str  # 已有活跃任务时的 409 文案
    confirm_reply: str
    done_reply: str


@dataclass(frozen=True)
class TaskRef:
    """任务行的只读快照。跨事务传递只用它，不再碰 ORM 实体。"""

    id: int
    task_id: str
    user_id: int
    conversation_id: str | None
    status: str
    version: int
    preview_version: int
    expires_at: datetime | None
    result_ref: int | None
    request_digest: str | None
    task_type: str


def _to_ref(row: AiWorkflowTask) -> TaskRef:
    return TaskRef(
        id=int(row.id),
        task_id=str(row.task_id),
        user_id=int(row.user_id),
        conversation_id=row.conversation_id,
        status=str(row.status),
        version=int(row.version),
        preview_version=int(row.preview_version),
        expires_at=row.expires_at,
        result_ref=row.result_ref,
        request_digest=getattr(row, "request_digest", None),
        task_type=str(getattr(row, "task_type", "") or ""),
    )


def _digest(payload: dict[str, Any]) -> str:
    """命令摘要只取业务字段，保证相同命令重放能命中同一条回执。"""
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _jsonable(value: Any) -> Any:
    """把 Decimal / datetime 转成 JSON 列能存的形态。

    业务服务返回的是 Decimal（quantityG、营养快照），直接塞进 MySQL 的 JSON 列
    会在 flush 时抛 "Object of type Decimal is not JSON serializable"。
    只在写库前转，不改动内存里的业务值。
    """
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, dict):
        return {key: _jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(item) for item in value]
    return value


def _iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=APP_ZONE).isoformat()
    return value.astimezone(APP_ZONE).isoformat()


def _to_datetime(value: Any) -> datetime:
    """预览里的 recordTime 是 ISO 字符串；入库用本地 naive datetime。"""
    parsed = datetime.fromisoformat(str(value))
    return parsed.replace(tzinfo=None) if parsed.tzinfo is not None else parsed


class RecordTaskService:
    """记录任务服务基类。子类只需给出 profile 与四个业务钩子。"""

    PROFILE: RecordTaskProfile

    def __init__(
        self,
        db: AsyncSession,
        settings: Settings,
        user_id: int,
        *,
        workflow=None,
    ) -> None:
        self._db = db
        self._settings = settings
        self._user_id = user_id
        self._workflow = workflow

    # ---------------- 子类钩子 ----------------

    def _deps(self) -> Any:
        raise NotImplementedError

    def _graph_for(self, deps: Any):
        raise NotImplementedError

    def _initial_state(self, task: TaskRef, payload: Any) -> dict[str, Any]:
        raise NotImplementedError

    async def save(self, state: dict[str, Any], preview: dict[str, Any]) -> dict[str, Any]:
        """图的保存节点入口：子类负责给出业务写入与摘要字段。"""
        raise NotImplementedError

    # ---------------- 依赖与运行时 ----------------

    @property
    def _wf(self):
        if self._workflow is not None:
            return self._workflow
        return self._default_workflow()

    def _default_workflow(self):
        raise NotImplementedError

    def _graph(self):
        return self._graph_for(self._deps())

    def _thread_config(self, task_id: str) -> dict[str, Any]:
        return {
            "configurable": {"thread_id": f"{self.PROFILE.thread_prefix}:{task_id}"},
            "recursion_limit": RECURSION_LIMIT,
        }

    @asynccontextmanager
    async def _write_tx(self) -> AsyncIterator[None]:
        """短事务：先结束只读留下的隐式事务，提交或回滚都在这里收口。

        结束只读事务用 commit 而不是 rollback：`expire_on_commit=False` 时 commit
        不会把 session 里的对象置为过期，而 rollback 会。若用 rollback，调用方
        手里的 User/FoodItem 在事务边界之后访问属性就会触发同步 lazy IO
        （异步下报 MissingGreenlet），这类错误离现场很远，很难查。
        """
        if self._db.in_transaction():
            await self._db.commit()
        try:
            yield
            await self._db.commit()
        except BaseException:
            await self._db.rollback()
            raise

    # ---------------- 新建 ----------------

    async def create(self, payload: Any, request_id: str | None = None) -> dict[str, Any]:
        request_id = (request_id or "").strip() or None
        digest = _digest(payload.model_dump(exclude_none=True))
        if request_id:
            existing = await self._task_by_request(request_id)
            if existing is not None:
                if existing.request_digest and existing.request_digest != digest:
                    raise BusinessError(409, "同一请求号提交了不同内容")
                return await self._respond_from_state(existing, bump=False)

        task = await self._create_row(payload, request_id, digest)
        snapshot = await self._invoke_new(task, payload)
        return await self._sync_and_respond(task, snapshot, bump=False)

    async def _create_row(
        self, payload: Any, request_id: str | None, digest: str
    ) -> TaskRef:
        try:
            async with self._write_tx():
                # 锁用户行后再查活跃任务：只锁 taskId 挡不住两个并发新建。
                await health_summary.lock_user(self._db, self._user_id)
                active = await self._active_row()
                if active is not None:
                    raise BusinessError(409, self.PROFILE.active_conflict)
                row = AiWorkflowTask(
                    task_id=f"{self.PROFILE.id_prefix}_{uuid.uuid4().hex[:20]}",
                    task_type=self.PROFILE.task_type,
                    request_id=request_id,
                    request_digest=digest,
                    user_id=self._user_id,
                    conversation_id=getattr(payload, "conversationId", None),
                    graph_version=self.PROFILE.graph_version,
                    state_schema_version=self.PROFILE.state_schema_version,
                    status=STATUS_RUNNING,
                    version=1,
                    preview_version=0,
                    expires_at=datetime.now(APP_ZONE).replace(tzinfo=None)
                    + timedelta(
                        hours=int(
                            getattr(self._settings, self.PROFILE.ttl_hours_setting, 24) or 24
                        )
                    ),
                )
                self._db.add(row)
                await self._db.flush()
                return _to_ref(row)
        except IntegrityError as error:
            raise BusinessError(409, "同一请求号已经创建过任务") from error

    async def _invoke_new(self, task: TaskRef, payload: Any):
        graph = self._graph()
        state = self._initial_state(task, payload)
        config = self._thread_config(task.task_id)
        await graph.ainvoke(state, config)
        return await graph.aget_state(config)

    # ---------------- 恢复 ----------------

    async def resume(
        self,
        task_id: str,
        command: TaskResumeRequest,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        task = await self._owned(task_id)
        if task.status == STATUS_COMPLETED:
            # 已完成：直接给原结果，不再让图前进。
            return await self._respond_from_state(task, bump=False)
        task = await self._expire_if_needed(task)
        if task.status not in WAITING_STATUSES:
            raise BusinessError(409, "这个任务当前不接受补充或确认")
        if command.expectedVersion is not None and command.expectedVersion != task.version:
            raise BusinessError(409, "任务已被修改，请刷新后重试")
        if (
            command.action == "confirm"
            and command.previewVersion is not None
            and int(command.previewVersion) != int(task.preview_version)
        ):
            # 旧版本确认在服务层就挡住：用户改完重量再点旧卡片，不能保存旧值。
            raise BusinessError(409, "预览版本已过期，请刷新后重新确认")

        graph = self._graph()
        config = self._thread_config(task.task_id)
        snapshot = await graph.aget_state(config)
        checkpoint_id = (snapshot.config or {}).get("configurable", {}).get("checkpoint_id")

        request_id = (request_id or "").strip() or uuid.uuid4().hex
        digest = _digest(command.model_dump(exclude_none=True))
        existing = await self._command(task.task_id, request_id)
        if existing is not None:
            if existing.payload_hash != digest:
                raise BusinessError(409, "同一请求号提交了不同命令")
            if existing.response:
                return existing.response
            if existing.from_checkpoint and existing.from_checkpoint != checkpoint_id:
                # 图已经消费过这条命令，只是响应没落库：以图状态为准，不再 resume。
                log.warning("命令已消费但回执缺失，按图状态收敛 task=%s", task_id)
                return await self._sync_and_respond(task, snapshot, bump=True)
        else:
            async with self._write_tx():
                self._db.add(
                    AiWorkflowCommand(
                        task_id=task.task_id,
                        request_id=request_id,
                        payload_hash=digest,
                        action=command.action,
                        status="accepted",
                        from_checkpoint=checkpoint_id,
                        from_version=task.version,
                    )
                )

        raw = self._raw_command(command)
        await graph.ainvoke(Command(resume=raw), config)
        snapshot = await graph.aget_state(config)
        response = await self._sync_and_respond(task, snapshot, bump=True)

        async with self._write_tx():
            record = await self._command(task.task_id, request_id)
            if record is not None:
                record.status = "completed"
                record.response = _jsonable(response)
                record.to_version = response.get("task", {}).get("version")
        return response

    @staticmethod
    def _raw_command(command: TaskResumeRequest) -> dict[str, Any]:
        payload: dict[str, Any] = {"action": command.action}
        for key in (
            "text",
            "foodItemId",
            "exerciseItemId",
            "fields",
            "previewVersion",
        ):
            value = getattr(command, key)
            if value is not None:
                payload[key] = value
        return payload

    # ---------------- 查询 ----------------

    async def active(self) -> dict[str, Any] | None:
        row = await self._active_row()
        if row is None:
            return None
        row = await self._expire_if_needed(row)
        if row.status not in ACTIVE_STATUSES:
            return None
        return await self._respond_from_state(row, bump=False)

    async def get(self, task_id: str) -> dict[str, Any]:
        task = await self._owned(task_id)
        task = await self._expire_if_needed(task)
        return await self._respond_from_state(task, bump=False)

    # ---------------- 保存 ----------------

    async def _save_with_effect(
        self,
        state: dict[str, Any],
        preview: dict[str, Any],
        *,
        digest_fields: dict[str, Any],
        write_fn: Callable[[], Awaitable[dict[str, Any]]],
    ) -> dict[str, Any]:
        """保存的公共外壳：锁行、查 effect、校验版本、落 effect、标完成。

        具体业务写入用 `write_fn` 传进来：它只负责调业务服务并返回记录，
        不碰任务行与 effect，避免两处各自管事务。
        """
        task_id = str(state.get("task_id") or "")
        preview_version = int(preview.get("version") or 0)
        try:
            async with self._write_tx():
                task = await self._db.scalar(
                    select(AiWorkflowTask)
                    .where(AiWorkflowTask.task_id == task_id)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
                if task is None or task.user_id != self._user_id:
                    raise BusinessError(404, "任务不存在")
                effect = await self._effect(task_id)
                if effect is not None:
                    return effect.result or {"id": effect.record_id}
                if task.status == STATUS_COMPLETED and task.result_ref:
                    return {"id": task.result_ref}
                if int(task.preview_version) != preview_version:
                    raise BusinessError(409, "预览版本已过期，请重新确认")

                record = await write_fn()
                self._db.add(
                    AiWorkflowEffect(
                        task_id=task_id,
                        action_type=self.PROFILE.save_action,
                        operation_id=str(state.get("operation_id") or task_id),
                        request_digest=_digest(digest_fields),
                        record_id=record.get("id"),
                        result=_jsonable(record),
                    )
                )
                task.status = STATUS_COMPLETED
                task.result_ref = record.get("id")
                task.error_code = None
                return record
        except IntegrityError:
            # 并发确认：另一个事务已经落了 effect，读回它的结果即可。
            await self._db.rollback()
            effect = await self._effect(task_id)
            if effect is not None:
                return effect.result or {"id": effect.record_id}
            raise BusinessError(409, "这条记录已经在保存，请刷新查看结果")

    # ---------------- 状态收敛 ----------------

    async def _sync_and_respond(self, task: TaskRef, snapshot, *, bump: bool) -> dict[str, Any]:
        values = dict(snapshot.values or {})
        status = str(values.get("status") or STATUS_RUNNING)
        if not values.get("ask"):
            values["ask"] = self._interrupt_message(snapshot)
        if status == STATUS_RUNNING:
            status = STATUS_WAITING_INPUT if snapshot.next else STATUS_FAILED
        error = values.get("error") or {}
        error_code = error.get("code") if isinstance(error, dict) else None

        async with self._write_tx():
            row = await self._db.scalar(
                select(AiWorkflowTask)
                .where(AiWorkflowTask.task_id == task.task_id)
                .execution_options(populate_existing=True)
            )
            if row is None:
                raise BusinessError(404, "任务不存在")
            row.status = status
            row.preview_version = int(values.get("preview_version") or 0)
            row.error_code = error_code
            if values.get("record_id"):
                row.result_ref = int(values["record_id"])
            if bump:
                row.version = int(row.version) + 1
            task = _to_ref(row)
        return self._response(task, values)

    async def _respond_from_state(self, task: TaskRef, *, bump: bool) -> dict[str, Any]:
        """按 checkpoint 现状修复任务投影后返回。没有 checkpoint 时用表里的终态。"""
        graph = self._graph()
        config = self._thread_config(task.task_id)
        snapshot = await graph.aget_state(config)
        if not snapshot.values:
            # 图状态已被清理（或从未写入）：保留已完成的业务结果，不复活任务。
            return self._response(task, {"status": task.status, "record_id": task.result_ref})
        if task.status in (STATUS_COMPLETED, STATUS_CANCELLED, STATUS_EXPIRED):
            return self._response(task, dict(snapshot.values or {}))
        return await self._sync_and_respond(task, snapshot, bump=bump)

    # ---------------- 行读取 ----------------

    async def _owned(self, task_id: str) -> TaskRef:
        row = await self._db.scalar(
            select(AiWorkflowTask)
            .where(AiWorkflowTask.task_id == task_id)
            # session 里可能留着被 rollback 置为过期的同一行；强制用本次查询回填，
            # 否则访问属性会触发同步 lazy IO（异步下报 MissingGreenlet）。
            .execution_options(populate_existing=True)
        )
        # 别人的任务一律 404：不能通过错误码差集判断任务是否存在。
        if row is None or row.user_id != self._user_id:
            raise BusinessError(404, "任务不存在")
        if str(getattr(row, "task_type", "") or "") != self.PROFILE.task_type:
            # 用错服务查别类任务，同样按不存在处理，避免跨类型串状态。
            raise BusinessError(404, "任务不存在")
        return _to_ref(row)

    async def _active_row(self) -> TaskRef | None:
        row = await self._db.scalar(
            select(AiWorkflowTask)
            .where(
                AiWorkflowTask.user_id == self._user_id,
                AiWorkflowTask.task_type == self.PROFILE.task_type,
                AiWorkflowTask.status.in_(ACTIVE_STATUSES),
            )
            .order_by(AiWorkflowTask.id.desc())
            .limit(1)
            .execution_options(populate_existing=True)
        )
        return _to_ref(row) if row is not None else None

    async def _task_by_request(self, request_id: str) -> TaskRef | None:
        row = await self._db.scalar(
            select(AiWorkflowTask)
            .where(
                AiWorkflowTask.user_id == self._user_id,
                AiWorkflowTask.request_id == request_id,
            )
            .execution_options(populate_existing=True)
        )
        return _to_ref(row) if row is not None else None

    async def _command(self, task_id: str, request_id: str) -> AiWorkflowCommand | None:
        return await self._db.scalar(
            select(AiWorkflowCommand).where(
                AiWorkflowCommand.task_id == task_id,
                AiWorkflowCommand.request_id == request_id,
            )
        )

    async def _effect(self, task_id: str) -> AiWorkflowEffect | None:
        return await self._db.scalar(
            select(AiWorkflowEffect).where(
                AiWorkflowEffect.task_id == task_id,
                AiWorkflowEffect.action_type == self.PROFILE.save_action,
            )
        )

    async def _expire_if_needed(self, task: TaskRef) -> TaskRef:
        if task.status not in ACTIVE_STATUSES or task.expires_at is None:
            return task
        if task.expires_at > datetime.now(APP_ZONE).replace(tzinfo=None):
            return task
        async with self._write_tx():
            row = await self._db.scalar(
                select(AiWorkflowTask)
                .where(AiWorkflowTask.task_id == task.task_id)
                .execution_options(populate_existing=True)
            )
            if row is not None and row.status in ACTIVE_STATUSES:
                row.status = STATUS_EXPIRED
                row.error_code = "TASK_EXPIRED"
                task = _to_ref(row)
        return task

    # ---------------- 响应 ----------------

    @staticmethod
    def _interrupt_message(snapshot) -> str | None:
        """中断点的追问文案在 interrupt value 里，不在已提交的 state 里。"""
        for item in getattr(snapshot, "interrupts", ()) or ():
            value = getattr(item, "value", None)
            if isinstance(value, dict) and value.get("message"):
                return str(value["message"])
        return None

    def _response(self, task: TaskRef, values: dict[str, Any]) -> dict[str, Any]:
        status = task.status
        preview = values.get("preview") if isinstance(values.get("preview"), dict) else None
        payload: dict[str, Any] = {
            "reply": self._reply_for(status, values),
            "conversationId": task.conversation_id,
            "taskType": self.PROFILE.task_type,
            "task": {
                "taskId": task.task_id,
                "taskType": self.PROFILE.task_type,
                "status": status,
                "version": int(task.version),
                "previewVersion": int(task.preview_version),
                "expiresAt": _iso(task.expires_at),
            },
            "knowledgeStatus": "skipped",
        }
        if status in WAITING_STATUSES and preview:
            payload["action"] = self.PROFILE.card_action
            payload[self.PROFILE.preview_field] = preview
        if task.result_ref:
            payload["record"] = values.get("record") or {"id": task.result_ref}
        if values.get("error"):
            payload["error"] = values["error"]
        return payload

    def _reply_for(self, status: str, values: dict[str, Any]) -> str:
        error = values.get("error") or {}
        if status == STATUS_WAITING_INPUT:
            return str(values.get("ask") or "还差一点信息，能再说具体些吗？")
        if status == STATUS_WAITING_CONFIRMATION:
            return self.PROFILE.confirm_reply
        if status == STATUS_COMPLETED:
            return self.PROFILE.done_reply
        if status == STATUS_CANCELLED:
            return "已取消这次记录，没有写入。"
        if status == STATUS_EXPIRED:
            return "这次记录已经过期，请重新说一次要记的内容。"
        code = str(error.get("code") or "")
        return _SAFE_FAILURE.get(code, "这次没能完成保存，请稍后再试。")


__all__ = [
    "RecordTaskProfile",
    "RecordTaskService",
    "TaskRef",
    "_SAFE_FAILURE",
    "_digest",
    "_iso",
    "_jsonable",
    "_to_datetime",
    "_to_ref",
]
