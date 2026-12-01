"""运动任务服务：在通用记录任务骨架上接运动业务。

与饮食的区别都收敛在这里：没有份量换算与餐次，卡路里由保存时按最新体重计算，
匹配不到项目就清空名字重新追问（不编 `exerciseItemId`）。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings
from app.core.limiter import APP_ZONE
from app.schemas.ai_task import ExerciseTaskCreateRequest
from app.schemas.exercise import CreateExerciseRecordRequest
from app.services.exercise_service import ExerciseService
from app.services.record_task_service import (
    RecordTaskProfile,
    RecordTaskService,
    TaskRef,
    _digest,
    _iso,
    _jsonable,
    _to_datetime,
    _to_ref,
)
from app.workflows.exercise_record.nodes import ExerciseDeps
from app.workflows.exercise_record.runtime import get_workflow
from app.workflows.exercise_record.state import (
    GRAPH_VERSION,
    STATE_SCHEMA_VERSION,
    initial_state,
)

EXERCISE_PROFILE = RecordTaskProfile(
    task_type="exercise_record",
    id_prefix="ex",
    thread_prefix="exercise",
    graph_version=GRAPH_VERSION,
    state_schema_version=STATE_SCHEMA_VERSION,
    save_action="save_exercise_record",
    card_action="confirm_exercise_record",
    preview_field="exercisePreview",
    # 与饮食共用同一个有效期配置：都是"待确认卡"，过期策略没有理由不同。
    ttl_hours_setting="ai_diet_task_ttl_hours",
    active_conflict="已有进行中的运动记录任务，请先继续或取消后再新建",
    confirm_reply="请确认这条运动记录，确认后才会保存。",
    done_reply="已记入运动记录。",
)


class ExerciseTaskService(RecordTaskService):
    PROFILE = EXERCISE_PROFILE

    def __init__(
        self,
        db: AsyncSession,
        settings: Settings,
        user_id: int,
        *,
        workflow=None,
    ) -> None:
        super().__init__(db, settings, user_id, workflow=workflow)

    # ---------------- 运动钩子 ----------------

    def _deps(self) -> ExerciseDeps:
        service = ExerciseService(self._db)
        return ExerciseDeps(
            # 候选给宽一点：同名项目（"跑步" / "慢跑"）在库里常见，宁可让用户选。
            lookup_exercise=lambda keyword: service.search_items(keyword, 8),
            save_record=self.save,
            clock=lambda: datetime.now(APP_ZONE),
        )

    def _graph_for(self, deps: ExerciseDeps):
        return self._wf.graph_for(deps)

    def _default_workflow(self):
        return get_workflow()

    def _initial_state(
        self, task: TaskRef, payload: ExerciseTaskCreateRequest
    ) -> dict[str, Any]:
        minutes = payload.durationMin
        return initial_state(
            task_id=task.task_id,
            user_id=self._user_id,
            conversation_id=task.conversation_id,
            description=payload.message or "",
            exercise_name=payload.exerciseName,
            duration_min=int(minutes) if minutes else None,
            distance_km=payload.distanceKm,
            record_date=payload.recordDate,
        )

    async def save(self, state: dict[str, Any], preview: dict[str, Any]) -> dict[str, Any]:
        """确认后的唯一写入口。卡路里在这里按最新体重算，不在预览里冻结。"""

        async def write() -> dict[str, Any]:
            record_time = _to_datetime(preview["recordTime"])
            return await ExerciseService(self._db).create_record(
                self._user_id,
                CreateExerciseRecordRequest(
                    exerciseItemId=int(preview["selectedExerciseId"]),
                    durationMin=int(preview["durationMin"]),
                    recordTime=record_time,
                    remark="AI 自然语言记录",
                ),
            )

        return await self._save_with_effect(
            state,
            preview,
            digest_fields={
                "exerciseItemId": preview.get("selectedExerciseId"),
                "durationMin": preview.get("durationMin"),
                "distanceKm": preview.get("distanceKm"),
                "recordTime": preview.get("recordTime"),
            },
            write_fn=write,
        )


__all__ = [
    "EXERCISE_PROFILE",
    "ExerciseTaskService",
    "TaskRef",
    "_digest",
    "_iso",
    "_jsonable",
    "_to_ref",
]
