"""饮食任务服务：在通用记录任务骨架上接饮食业务。

流程逻辑（新建、恢复、命令回执、effect、过期、响应）全在 `record_task_service`；
这里只提供饮食自己的四件事：依赖、图、初始状态、保存。
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings
from app.core.limiter import APP_ZONE
from app.schemas.ai_task import DietTaskCreateRequest
from app.schemas.diet import CreateDietRecordRequest
from app.services.diet_service import DietService
from app.services.food_service import FoodService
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
from app.workflows.diet_record.nodes import DietDeps
from app.workflows.diet_record.runtime import get_workflow
from app.workflows.diet_record.state import (
    GRAPH_VERSION,
    STATE_SCHEMA_VERSION,
    initial_state,
)

DIET_PROFILE = RecordTaskProfile(
    task_type="diet_record",
    id_prefix="dt",
    thread_prefix="diet",
    graph_version=GRAPH_VERSION,
    state_schema_version=STATE_SCHEMA_VERSION,
    save_action="save_diet_record",
    card_action="confirm_diet_record",
    preview_field="recordPreview",
    ttl_hours_setting="ai_diet_task_ttl_hours",
    active_conflict="已有进行中的记录任务，请先继续或取消后再新建",
    confirm_reply="请确认这条饮食记录，确认后才会保存。",
    done_reply="已记入饮食记录。",
)

# 兼容旧引用：effect 的 action_type。
ACTION_SAVE = DIET_PROFILE.save_action


class DietTaskService(RecordTaskService):
    PROFILE = DIET_PROFILE

    def __init__(
        self,
        db: AsyncSession,
        settings: Settings,
        user_id: int,
        *,
        workflow=None,
    ) -> None:
        super().__init__(db, settings, user_id, workflow=workflow)

    # ---------------- 饮食钩子 ----------------

    def _deps(self) -> DietDeps:
        food = FoodService(self._db)
        return DietDeps(
            lookup_food=food.match_food,
            grams_for_serving=food.grams_for_serving,
            save_record=self.save,
            clock=lambda: datetime.now(APP_ZONE),
        )

    def _graph_for(self, deps: DietDeps):
        return self._wf.graph_for(deps)

    def _default_workflow(self):
        return get_workflow()

    def _initial_state(self, task: TaskRef, payload: DietTaskCreateRequest) -> dict[str, Any]:
        return initial_state(
            task_id=task.task_id,
            user_id=self._user_id,
            conversation_id=task.conversation_id,
            description=payload.message or "",
            food_name=payload.foodName,
            quantity=payload.quantity,
            unit=payload.unit,
            quantity_g=payload.quantityG,
            meal_type=payload.mealType,
            record_date=payload.recordDate,
        )

    async def save(self, state: dict[str, Any], preview: dict[str, Any]) -> dict[str, Any]:
        """确认后的唯一写入口。重试命中永久 effect 时返回原 recordId。"""

        async def write() -> dict[str, Any]:
            record_time = _to_datetime(preview["recordTime"])
            return await DietService(self._db).create_record(
                self._user_id,
                CreateDietRecordRequest(
                    foodItemId=int(preview["selectedFoodId"]),
                    mealType=str(preview["mealType"]),
                    quantityG=Decimal(str(preview["quantityG"])),
                    recordTime=record_time,
                ),
            )

        return await self._save_with_effect(
            state,
            preview,
            digest_fields={
                "foodItemId": preview.get("selectedFoodId"),
                "quantityG": preview.get("quantityG"),
                "mealType": preview.get("mealType"),
                "recordTime": preview.get("recordTime"),
            },
            write_fn=write,
        )


__all__ = [
    "ACTION_SAVE",
    "DIET_PROFILE",
    "DietTaskService",
    "TaskRef",
    "_digest",
    "_iso",
    "_jsonable",
    "_to_ref",
]
