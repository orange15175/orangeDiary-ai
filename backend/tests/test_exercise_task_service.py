"""运动任务服务测试：与饮食共用骨架，但保存走运动记录表。

覆盖四条与饮食不同、因而更需要盯住的行为：
1. 缺时长先追问，补齐后出预览（运动没有份量换算，不能照抄饮食的追问分支）；
2. 确认只写一条 `exercise_record`，卡路里由保存时按体重算；
3. 换一个 saver 实例（模拟重启）仍能接续同一个 taskId；
4. 用饮食服务查运动任务必须 404，两类任务不能互相串状态。
"""

from __future__ import annotations

from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import replace
from datetime import date
from decimal import Decimal

import pytest
import pytest_asyncio
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.config import Settings
from app.core.errors import BusinessError
from app.db.base import Base
from app.models.ai_task import AiWorkflowEffect, AiWorkflowTask  # noqa: F401 - 触发建表
from app.models.food import FoodItem
from app.models.health import ExerciseItem, ExerciseRecord
from app.models.user import User, UserGoal, UserProfile
from app.schemas.ai_task import DietTaskCreateRequest, ExerciseTaskCreateRequest, TaskResumeRequest
from app.services.ai_task_service import DietTaskService
from app.services.exercise_task_service import ExerciseTaskService
from app.workflows.exercise_record.runtime import ExerciseWorkflow
from app.workflows.diet_record.runtime import DietWorkflow

RUNNING = "跑步"


@pytest_asyncio.fixture
async def db():
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as session:
        yield session
    await engine.dispose()


@asynccontextmanager
async def workflow_at(path):
    """按路径打开 saver；退出后再打开就是"新进程"。"""
    stack = AsyncExitStack()
    saver = await stack.enter_async_context(AsyncSqliteSaver.from_conn_string(str(path)))
    try:
        yield ExerciseWorkflow(saver, path)
    finally:
        await stack.aclose()


def settings_for(tmp_path) -> Settings:
    return replace(
        Settings.from_env(),
        ai_diet_workflow_enabled=True,
        ai_diet_checkpoint_path=str(tmp_path / "checkpoints.sqlite"),
        ai_diet_task_ttl_hours=24,
    )


async def make_user(db, email: str = "exercise-task@example.com") -> User:
    user = User(email=email, nickname="橙子", status="active", role="user")
    db.add(user)
    await db.commit()
    db.add(
        UserProfile(
            user_id=user.id,
            gender="female",
            height_cm=Decimal("165.00"),
            current_weight_kg=Decimal("55.00"),
            target_weight_kg=Decimal("52.00"),
            activity_level="medium",
        )
    )
    db.add(
        UserGoal(
            user_id=user.id,
            goal_type="lose",
            daily_intake_target=Decimal("1600.00"),
            start_date=date(2026, 11, 1),
            status="active",
        )
    )
    await db.commit()
    return user


async def make_item(db, name: str = RUNNING, calories: str = "8.00") -> ExerciseItem:
    item = ExerciseItem(
        name=name,
        category="有氧",
        calorie_per_unit=Decimal(calories),
        unit_type="minute",
        status="active",
    )
    db.add(item)
    await db.commit()
    return item


async def make_food(db, name: str = "米饭") -> FoodItem:
    food = FoodItem(
        name=name,
        category="谷物",
        unit="g",
        calorie_per_100g=Decimal("116.00"),
        protein_per_100g=Decimal("2.60"),
        fat_per_100g=Decimal("0.30"),
        carb_per_100g=Decimal("25.90"),
        status="active",
    )
    db.add(food)
    await db.commit()
    return food


def new_payload(**overrides) -> ExerciseTaskCreateRequest:
    data = {"exerciseName": RUNNING, "recordDate": "2026-11-26"}
    data.update(overrides)
    return ExerciseTaskCreateRequest(**data)


@pytest.mark.asyncio
async def test_create_asks_duration_then_confirms(db, tmp_path):
    user = await make_user(db)
    await make_item(db)
    settings = settings_for(tmp_path)

    async with workflow_at(settings.ai_diet_checkpoint_path) as workflow:
        service = ExerciseTaskService(db, settings, user.id, workflow=workflow)
        first = await service.create(new_payload())
        assert first["taskType"] == "exercise_record"
        assert first["task"]["status"] == "WAITING_INPUT"
        assert "多久" in first["reply"]
        assert first["task"]["taskId"].startswith("ex_")

        task_id = first["task"]["taskId"]
        preview = await service.resume(
            task_id, TaskResumeRequest(action="supplement", text="30分钟")
        )
        assert preview["task"]["status"] == "WAITING_CONFIRMATION"
        assert preview["action"] == "confirm_exercise_record"
        assert preview["exercisePreview"]["durationMin"] == 30
        assert preview["exercisePreview"]["selectedExerciseId"] is not None

        done = await service.resume(
            task_id,
            TaskResumeRequest(
                action="confirm",
                previewVersion=preview["task"]["previewVersion"],
                expectedVersion=preview["task"]["version"],
            ),
        )
        assert done["taskType"] == "exercise_record"
        assert done["task"]["status"] == "COMPLETED"
        assert await db.scalar(select(func.count()).select_from(ExerciseRecord)) == 1

        record = await db.scalar(select(ExerciseRecord))
        # 8 千卡/分钟 × 30 分钟：卡路里是保存时算的，不在预览里冻结。
        assert record.calorie_burned == Decimal("240.00")


@pytest.mark.asyncio
async def test_repeated_confirm_returns_same_record(db, tmp_path):
    user = await make_user(db)
    await make_item(db)
    settings = settings_for(tmp_path)

    async with workflow_at(settings.ai_diet_checkpoint_path) as workflow:
        service = ExerciseTaskService(db, settings, user.id, workflow=workflow)
        task = await service.create(new_payload(durationMin=45))
        task_id = task["task"]["taskId"]
        preview_version = task["task"]["previewVersion"]

        first = await service.resume(
            task_id, TaskResumeRequest(action="confirm", previewVersion=preview_version)
        )
        second = await service.resume(
            task_id, TaskResumeRequest(action="confirm", previewVersion=preview_version)
        )
        assert first["record"]["id"] == second["record"]["id"]
        assert await db.scalar(select(func.count()).select_from(ExerciseRecord)) == 1
        assert await db.scalar(
            select(func.count())
            .select_from(AiWorkflowEffect)
            .where(AiWorkflowEffect.action_type == "save_exercise_record")
        ) == 1


@pytest.mark.asyncio
async def test_restart_keeps_task_resumable(db, tmp_path):
    user = await make_user(db)
    await make_item(db)
    settings = settings_for(tmp_path)

    async with workflow_at(settings.ai_diet_checkpoint_path) as workflow:
        service = ExerciseTaskService(db, settings, user.id, workflow=workflow)
        task = await service.create(new_payload())
        task_id = task["task"]["taskId"]

    # 换 saver 实例 = 进程重启后重新打开同一个检查点文件。
    async with workflow_at(settings.ai_diet_checkpoint_path) as workflow:
        restarted = ExerciseTaskService(db, settings, user.id, workflow=workflow)
        active = await restarted.active()
        assert active is not None and active["task"]["taskId"] == task_id

        preview = await restarted.resume(
            task_id, TaskResumeRequest(action="supplement", text="跑了半小时")
        )
        assert preview["exercisePreview"]["durationMin"] == 30


@pytest.mark.asyncio
async def test_cross_type_access_is_404(db, tmp_path):
    user = await make_user(db)
    await make_item(db)
    settings = settings_for(tmp_path)

    async with workflow_at(settings.ai_diet_checkpoint_path) as workflow:
        service = ExerciseTaskService(db, settings, user.id, workflow=workflow)
        task = await service.create(new_payload())
        task_id = task["task"]["taskId"]

        diet = DietTaskService(db, settings, user.id, workflow=workflow)
        with pytest.raises(BusinessError) as error:
            await diet.get(task_id)
        assert error.value.code == 404

        # 饮食的活跃任务查询也不能把运动任务当成自己的。
        assert await diet.active() is None
        # 两类任务各自最多一个：饮食仍可正常新建。
        await make_food(db)
        diet_task = await diet.create(
            DietTaskCreateRequest(foodName="米饭", quantityG=100, mealType="lunch")
        )
        assert diet_task["taskType"] == "diet_record"
