"""记录任务接口（LangGraph 工作流）。

路径挂在 `/api/ai/tasks` 下，复用登录鉴权、功能开关与统一 JSON 壳。
任务查询一律限定 userId：别人的任务号返回 404，不泄露"存在性"。

两类任务共用 `/{task_id}` 与 `/{task_id}/resume`：服务按数据库里的 `task_type`
选择，不靠任务号前缀猜——前缀只是给人看日志用的。

`/active` 必须注册在 `/{task_id}` 之前，否则 `active` 会被当成任务号匹配。
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Header
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings
from app.core.errors import BusinessError, success
from app.db.session import get_session
from app.dependencies import get_current_user, get_settings
from app.models.ai_task import ACTIVE_STATUSES, AiWorkflowTask
from app.models.user import User
from app.schemas.ai_task import DietTaskCreateRequest, ExerciseTaskCreateRequest, TaskResumeRequest
from app.services.ai_task_service import DietTaskService
from app.services.exercise_task_service import ExerciseTaskService
from app.services.record_task_service import RecordTaskService
from app.workflows.record_task.runtime import WorkflowUnavailable

router = APIRouter(prefix="/api/ai/tasks", tags=["AI记录任务"])

_SERVICES = {
    DietTaskService.PROFILE.task_type: DietTaskService,
    ExerciseTaskService.PROFILE.task_type: ExerciseTaskService,
}


def _ensure_enabled(settings: Settings) -> None:
    """灰度开关关闭时路径直接 404，与 AI 聊天主开关的行为一致。"""
    if not settings.ai_diet_workflow_enabled:
        raise BusinessError(404, "接口不存在")


def _build(db: AsyncSession, settings: Settings, user: User, task_type: str) -> RecordTaskService:
    factory = _SERVICES.get(task_type)
    if factory is None:
        raise BusinessError(404, "任务不存在")
    return factory(db, settings, user.id)


async def _service_for_task(
    db: AsyncSession, settings: Settings, user: User, task_id: str
) -> RecordTaskService:
    """按任务类型选服务。查不到或不属于当前用户都当 404，不暴露存在性。"""
    task_type = await db.scalar(
        select(AiWorkflowTask.task_type).where(
            AiWorkflowTask.task_id == task_id,
            AiWorkflowTask.user_id == user.id,
        )
    )
    if task_type is None:
        raise BusinessError(404, "任务不存在")
    return _build(db, settings, user, str(task_type))


def _unavailable(error: Exception) -> BusinessError:
    # 存储不可用时明确 503：前端据此提示"稍后重试"，而不是显示"没有这道菜"。
    return BusinessError(503, "记录任务暂时不可用，请稍后再试")


@router.post("/diet-record", summary="新建饮食记录任务")
async def create_diet_task(
    payload: DietTaskCreateRequest,
    x_request_id: str | None = Header(default=None, alias="X-Request-Id"),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_session),
    settings: Settings = Depends(get_settings),
):
    _ensure_enabled(settings)
    try:
        result = await _build(
            db, settings, user, DietTaskService.PROFILE.task_type
        ).create(payload, x_request_id)
    except WorkflowUnavailable as error:
        raise _unavailable(error) from error
    return success(result)


@router.post("/exercise-record", summary="新建运动记录任务")
async def create_exercise_task(
    payload: ExerciseTaskCreateRequest,
    x_request_id: str | None = Header(default=None, alias="X-Request-Id"),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_session),
    settings: Settings = Depends(get_settings),
):
    _ensure_enabled(settings)
    try:
        result = await _build(
            db, settings, user, ExerciseTaskService.PROFILE.task_type
        ).create(payload, x_request_id)
    except WorkflowUnavailable as error:
        raise _unavailable(error) from error
    return success(result)


@router.get("/active", summary="获取当前活跃的记录任务")
async def active_task(
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_session),
    settings: Settings = Depends(get_settings),
):
    """返回最近更新的活跃任务（饮食或运动）。

    两类任务各自最多一个，但前端一次只显示一张待办卡：按 id 倒序取最近的那条，
    响应里带 `taskType` 由前端决定渲染哪种卡片。
    """
    _ensure_enabled(settings)
    task_type = await db.scalar(
        select(AiWorkflowTask.task_type)
        .where(
            AiWorkflowTask.user_id == user.id,
            AiWorkflowTask.status.in_(ACTIVE_STATUSES),
        )
        .order_by(AiWorkflowTask.id.desc())
        .limit(1)
    )
    if task_type is None:
        return success(None)
    try:
        result = await _build(db, settings, user, str(task_type)).active()
    except WorkflowUnavailable as error:
        raise _unavailable(error) from error
    return success(result)


@router.get("/{task_id}", summary="查询任务快照")
async def get_task(
    task_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_session),
    settings: Settings = Depends(get_settings),
):
    _ensure_enabled(settings)
    service = await _service_for_task(db, settings, user, task_id)
    try:
        result = await service.get(task_id)
    except WorkflowUnavailable as error:
        raise _unavailable(error) from error
    return success(result)


@router.post("/{task_id}/resume", summary="补充、选择、修改、确认或取消")
async def resume_task(
    task_id: str,
    payload: TaskResumeRequest,
    x_request_id: str | None = Header(default=None, alias="X-Request-Id"),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_session),
    settings: Settings = Depends(get_settings),
):
    _ensure_enabled(settings)
    service = await _service_for_task(db, settings, user, task_id)
    try:
        result = await service.resume(task_id, payload, x_request_id)
    except WorkflowUnavailable as error:
        raise _unavailable(error) from error
    return success(result)
