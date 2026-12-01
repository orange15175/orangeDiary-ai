"""AI 助手接口，路径与 `AiController` 一致。

流式那支有两个容易被"优化"掉的细节：

- `media_type` 必须显式带 `charset=utf-8`。少了它，反向代理或客户端会按
  ISO-8859-1 解中文 token（实测"控制钠的摄入"变成 "??????"），而且这种乱码
  只在流式出现，非流式接口看起来完全正常，排查时极易漏掉。
- `X-Accel-Buffering: no` 是为了让 nginx 不攒包。默认缓冲会把逐字输出变成
  "憋几秒再一次性刷出来"，用户以为卡死了。
"""
from __future__ import annotations

import json
import logging

from fastapi import APIRouter, Depends, Query
from sqlalchemy import select
from fastapi.responses import StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings
from app.core.errors import BusinessError, success
from app.core.javacompat import local_datetime_string
from app.db.session import get_session
from app.dependencies import get_current_user, get_settings
from app.models.ai import AiConversation, AiConversationMessage
from app.models.ai_change import AiDietChange
from app.models.user import User
from app.schemas.ai import AiChatRequest, AiFeedbackRequest
from app.services.ai_conversation import (
    ConversationService,
    load_change_preview,
    load_data_result,
)
from app.services.ai_feedback import AiFeedbackService
from app.services.ai_service import AiChatService
from app.services.ai_source_snapshot import AiSourceSnapshotService
from app.text_to_sql import change_service
from app.text_to_sql.change_service import DietChangeService

log = logging.getLogger("orange-diary-ai.api.ai")

# 单次历史响应里，结果快照的总字节预算。40 条消息各带一张 500 行表时能到几 MB，
# 手机端拉一次历史要几秒——按"新→旧"给预算，超出的旧结果不再下发，
# 并如实告诉前端"这条的表格没带回来"，而不是让它静默消失。
_HISTORY_DATA_RESULT_BUDGET = 1_500_000


def _data_summary(raw: str | None) -> dict | None:
    """预算外结果的轻量摘要：只给"有没有、几行几列"，不给行内容。

    有了它，前端就能显示"这张表有 87 行 × 5 列，点开加载"，而不是一句
    "表格较大，未随历史加载"——后者等于告诉用户数据丢了。
    """
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    return {
        "status": data.get("status"),
        "rowCount": data.get("rowCount"),
        "columnCount": len(data.get("columns") or []),
        "truncated": bool(data.get("truncated")),
    }


def _history_data_results(rows: list) -> list[tuple[dict | None, bool]]:
    """返回与 rows 对齐的 (结果, 是否因预算被略过)。"""
    resolved: list[tuple[dict | None, bool]] = []
    used = 0
    for row in reversed(rows):
        raw = row.data_result
        if not raw:
            resolved.append((None, False))
            continue
        if used + len(raw.encode("utf-8")) > _HISTORY_DATA_RESULT_BUDGET:
            resolved.append((None, True))
            continue
        used += len(raw.encode("utf-8"))
        resolved.append((load_data_result(raw), False))
    resolved.reverse()
    return resolved

async def _history_change_previews(rows: list, db: AsyncSession) -> list[dict | None]:
    """历史里的变更卡：预览内容用当时的快照，状态用变更单的当前状态。

    只信数据库里的 status，不信快照里的 "PENDING"——卡片是当时的，状态的真相在
    变更单上。变更单查不到（理论上不会）按已过期处理，宁可让用户重新发起，
    也不给一张点下去必失败的按钮。
    """
    previews = [load_change_preview(row.change_preview) for row in rows]
    ids = [preview["changeId"] for preview in previews if preview and preview.get("changeId")]
    statuses: dict[str, str] = {}
    if ids:
        rows_db = (
            await db.execute(
                select(AiDietChange.change_id, AiDietChange.status).where(
                    AiDietChange.change_id.in_(ids)
                )
            )
        ).all()
        statuses = {change_id: status for change_id, status in rows_db}
    resolved: list[dict | None] = []
    for preview in previews:
        if preview is None:
            resolved.append(None)
            continue
        status = statuses.get(preview.get("changeId") or "", "EXPIRED")
        resolved.append({**preview, "status": status})
    return resolved


router = APIRouter(prefix="/api/ai", tags=["AI助手"])


def _ensure_enabled(settings: Settings) -> None:
    """`FEATURES_AI_CHAT_ENABLED=false` 时三个端点都当作不存在。

    对齐 Java：控制器带 `@ConditionalOnProperty`，关掉后路径直接 404，
    不会返回"AI 已关闭"这种需要前端额外分支的响应。
    """
    if not settings.ai_chat_enabled:
        raise BusinessError(404, "接口不存在")


def _service(
    db: AsyncSession, settings: Settings, user: User
) -> AiChatService:
    return AiChatService(
        db,
        settings,
        user.id,
        # 管理员免次数：演示账号被自己的配额拦在门口是最难看的故障。
        is_admin=(user.role == "admin"),
        conversation_service=ConversationService(db, settings),
    )


@router.post("/chat")
async def chat(
    payload: AiChatRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_session),
    settings: Settings = Depends(get_settings),
):
    _ensure_enabled(settings)
    return success(
        await _service(db, settings, user).chat(
            payload.message, task_id=payload.taskId, expected_version=payload.expectedVersion
        )
    )


@router.post("/chat/stream")
async def chat_stream(
    payload: AiChatRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_session),
    settings: Settings = Depends(get_settings),
):
    _ensure_enabled(settings)
    service = _service(db, settings, user)
    return StreamingResponse(
        service.chat_stream(
            payload.message, task_id=payload.taskId, expected_version=payload.expectedVersion
        ),
        media_type="text/event-stream; charset=utf-8",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.get("/conversation/messages")
async def history(
    limit: int = Query(40),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_session),
    settings: Settings = Depends(get_settings),
):
    _ensure_enabled(settings)
    rows = await ConversationService(db, settings).recent_messages(user.id, limit)
    # 回答附带当时的来源快照（永久保存），这样索引更新后旧回答仍可追溯引用。
    snapshots = await AiSourceSnapshotService(db).by_messages([row.id for row in rows])
    feedback = AiFeedbackService(db)
    ratings = await feedback.mine_for_messages([row.id for row in rows], user.id)
    counts = await feedback.counts([row.id for row in rows])
    data_results = _history_data_results(rows)
    change_previews = await _history_change_previews(rows, db)
    return success(
        [
            {
                "messageId": row.id,
                "role": row.role,
                "content": row.content,
                "createdAt": local_datetime_string(row.created_at),
                "sources": snapshots.get(row.id, []),
                # 数据查询类回答带当时的表格快照；普通回答这里是 null，前端按需渲染。
                "dataResult": data_result,
                "dataResultOmitted": omitted,
                # 被预算略过时给摘要：让前端能显示"几行几列、点开加载"，
                # 完整内容走 /conversation/messages/{id}/result 单独取。
                "dataSummary": _data_summary(row.data_result) if omitted else None,
                "changePreview": change_preview,
                "rating": ratings.get(row.id),
                "upCount": counts.get(row.id, {}).get("up", 0),
                "downCount": counts.get(row.id, {}).get("down", 0),
            }
            for row, (data_result, omitted), change_preview in zip(
                rows, data_results, change_previews
            )
        ]
    )


@router.get("/conversation/messages/{message_id}/result", summary="按需取一条历史回答的表格")
async def message_result(
    message_id: int,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_session),
    settings: Settings = Depends(get_settings),
):
    """历史响应为了控制体积可能略过结果快照，这里单独取。

    归属校验走 conversation.user_id，不是 message 上的字段——消息表没有 user_id，
    而且"消息属于对话、对话属于用户"是这套表的唯一权威关系。
    别人的消息按 404 处理，不返回 403：不暴露这条消息是否存在。
    """
    _ensure_enabled(settings)
    row = await db.scalar(
        select(AiConversationMessage)
        .join(AiConversation, AiConversation.id == AiConversationMessage.conversation_id)
        .where(
            AiConversationMessage.id == message_id,
            AiConversation.user_id == user.id,
        )
    )
    if row is None or not row.data_result:
        raise BusinessError(404, "这条回答没有数据结果")
    return success(load_data_result(row.data_result))


@router.post("/messages/{message_id}/feedback", summary="赞或踩一条回答")
async def set_feedback(
    message_id: int,
    payload: AiFeedbackRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_session),
    settings: Settings = Depends(get_settings),
):
    _ensure_enabled(settings)
    result = await AiFeedbackService(db).set(
        message_id=message_id, user_id=user.id, rating=payload.rating
    )
    # 接口都要写库；get_session 本身不提交，漏了这一步赞踩刷新后就没了。
    await db.commit()
    return success(result)


def _change_service(db: AsyncSession, settings: Settings, user: User) -> DietChangeService:
    if not change_service.available(settings):
        # 开关关闭时路径不存在，与 AI 关闭同一口径：前端不需要额外分支。
        raise BusinessError(404, "接口不存在")
    _ensure_enabled(settings)
    return DietChangeService(db, settings, user.id)


@router.post("/diet-change/{change_id}/confirm", summary="确认变更并写入")
async def confirm_change(
    change_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_session),
    settings: Settings = Depends(get_settings),
):
    result = await _change_service(db, settings, user).confirm(change_id)
    return success(result)


@router.post("/diet-change/{change_id}/cancel", summary="取消变更")
async def cancel_change(
    change_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_session),
    settings: Settings = Depends(get_settings),
):
    result = await _change_service(db, settings, user).cancel(change_id)
    return success(result)
