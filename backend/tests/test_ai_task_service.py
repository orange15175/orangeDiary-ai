"""饮食任务服务测试：任务行、命令回执、保存效果与跨实例恢复。

用内存 SQLite 建业务表 + 真实 SQLite 文件做检查点，覆盖计划 §10 里
"同一 taskId 接续""重复确认只写一条""旧版本确认被拒""跨用户 404"
"等待时重启进程仍能接续"这几条可离线验证的验收项。

真正的多进程恢复证据在 `scripts/verify_langgraph_resume.py`；这里是同一进程内
换 saver 实例，模拟"服务重启后重新打开检查点文件"。
"""

from __future__ import annotations

from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import replace
from datetime import date, datetime, timedelta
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
from app.models.ai_task import AiWorkflowCommand, AiWorkflowEffect, AiWorkflowTask
from app.models.diet import DietRecord
from app.models.food import FoodItem
from app.models.user import User, UserGoal, UserProfile
from app.schemas.ai_task import DietTaskCreateRequest, TaskResumeRequest
from app.services.ai_task_service import DietTaskService
from app.workflows.diet_record.runtime import DietWorkflow

RICE = "米饭"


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
    """按路径打开一个 saver；退出后再打开就是"新进程"。"""
    stack = AsyncExitStack()
    saver = await stack.enter_async_context(AsyncSqliteSaver.from_conn_string(str(path)))
    try:
        yield DietWorkflow(saver, path)
    finally:
        await stack.aclose()


def settings_for(tmp_path) -> Settings:
    return replace(
        Settings.from_env(),
        ai_diet_workflow_enabled=True,
        ai_diet_checkpoint_path=str(tmp_path / "checkpoints.sqlite"),
        ai_diet_task_ttl_hours=24,
    )


async def make_user(db, email: str = "task@example.com") -> User:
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


async def make_food(db, name: str = RICE, calories: str = "116.00") -> FoodItem:
    food = FoodItem(
        name=name,
        category="谷物",
        unit="g",
        calorie_per_100g=Decimal(calories),
        protein_per_100g=Decimal("2.60"),
        fat_per_100g=Decimal("0.30"),
        carb_per_100g=Decimal("25.90"),
        status="active",
    )
    db.add(food)
    await db.commit()
    return food


def new_payload(**overrides) -> DietTaskCreateRequest:
    data = {
        "foodName": RICE,
        "quantityG": 200,
        "mealType": "lunch",
        "recordDate": "2026-11-20",
    }
    data.update(overrides)
    return DietTaskCreateRequest(**data)


@pytest.mark.asyncio
async def test_create_then_confirm_writes_one_record(db, tmp_path):
    user = await make_user(db)
    await make_food(db)
    settings = settings_for(tmp_path)

    async with workflow_at(settings.ai_diet_checkpoint_path) as workflow:
        service = DietTaskService(db, settings, user.id, workflow=workflow)
        created = await service.create(new_payload())
        assert created["task"]["status"] == "WAITING_CONFIRMATION"
        assert created["action"] == "confirm_diet_record"
        assert created["recordPreview"]["quantityG"] == 200
        assert created["recordPreview"]["mealType"] == "lunch"
        assert created["recordPreview"]["nutrients"]["calorie"] == 232.0
        task_id = created["task"]["taskId"]

        confirmed = await service.resume(
            task_id,
            TaskResumeRequest(action="confirm", previewVersion=1, expectedVersion=1),
            "req-confirm-1",
        )
        assert confirmed["task"]["status"] == "COMPLETED"
        record_id = confirmed["record"]["id"]

        records = (await db.scalars(select(DietRecord))).all()
        assert len(records) == 1
        assert records[0].id == record_id
        assert int(records[0].quantity_g) == 200

        effects = (await db.scalars(select(AiWorkflowEffect))).all()
        assert len(effects) == 1
        assert effects[0].record_id == record_id


@pytest.mark.asyncio
async def test_duplicate_confirm_reuses_effect(db, tmp_path):
    user = await make_user(db)
    await make_food(db)
    settings = settings_for(tmp_path)

    async with workflow_at(settings.ai_diet_checkpoint_path) as workflow:
        service = DietTaskService(db, settings, user.id, workflow=workflow)
        created = await service.create(new_payload())
        task_id = created["task"]["taskId"]

        first = await service.resume(
            task_id, TaskResumeRequest(action="confirm", previewVersion=1), "req-a"
        )
        second = await service.resume(
            task_id, TaskResumeRequest(action="confirm", previewVersion=1), "req-a"
        )
        # 不同 requestId 再确认也必须落到同一个 record。
        third = await service.resume(
            task_id, TaskResumeRequest(action="confirm", previewVersion=1), "req-b"
        )

        assert first["record"]["id"] == second["record"]["id"] == third["record"]["id"]
        assert await db.scalar(select(func.count()).select_from(DietRecord)) == 1
        assert await db.scalar(select(func.count()).select_from(AiWorkflowEffect)) == 1


@pytest.mark.asyncio
async def test_same_request_id_with_different_payload_conflicts(db, tmp_path):
    user = await make_user(db)
    await make_food(db)
    settings = settings_for(tmp_path)

    async with workflow_at(settings.ai_diet_checkpoint_path) as workflow:
        service = DietTaskService(db, settings, user.id, workflow=workflow)
        created = await service.create(new_payload(), "req-create")
        assert created["task"]["status"] == "WAITING_CONFIRMATION"

        # 同 requestId 同内容：返回同一任务，不新建。
        again = await service.create(new_payload(), "req-create")
        assert again["task"]["taskId"] == created["task"]["taskId"]

        with pytest.raises(BusinessError) as error:
            await service.create(new_payload(quantityG=300), "req-create")
        assert error.value.code == 409


@pytest.mark.asyncio
async def test_active_task_blocks_second_create(db, tmp_path):
    user = await make_user(db)
    await make_food(db)
    settings = settings_for(tmp_path)

    async with workflow_at(settings.ai_diet_checkpoint_path) as workflow:
        service = DietTaskService(db, settings, user.id, workflow=workflow)
        await service.create(new_payload())
        with pytest.raises(BusinessError) as error:
            await service.create(new_payload(foodName="米饭", quantityG=100))
        assert error.value.code == 409

        active = await service.active()
        assert active is not None
        assert active["task"]["status"] == "WAITING_CONFIRMATION"


@pytest.mark.asyncio
async def test_ask_weight_then_preview_across_restart(db, tmp_path):
    """等待补充时换一个 saver 实例（模拟服务重启），仍能接续同一任务。"""
    user = await make_user(db)
    food = await make_food(db, name="米饭")
    settings = settings_for(tmp_path)
    path = settings.ai_diet_checkpoint_path

    async with workflow_at(path) as workflow:
        service = DietTaskService(db, settings, user.id, workflow=workflow)
        # 库里没有"碗→克"的份量映射，必须追问克数。
        created = await service.create(new_payload(quantityG=None, quantity=1, unit="碗"))
        assert created["task"]["status"] == "WAITING_INPUT"
        assert "克" in created["reply"]
        task_id = created["task"]["taskId"]

    async with workflow_at(path) as workflow:
        service = DietTaskService(db, settings, user.id, workflow=workflow)
        resumed = await service.resume(
            task_id, TaskResumeRequest(action="supplement", text="150克")
        )
        assert resumed["task"]["status"] == "WAITING_CONFIRMATION"
        assert resumed["recordPreview"]["quantityG"] == 150
        assert resumed["recordPreview"]["selectedFoodId"] == food.id

        done = await service.resume(
            task_id, TaskResumeRequest(action="confirm", previewVersion=1)
        )
        assert done["task"]["status"] == "COMPLETED"
        assert await db.scalar(select(func.count()).select_from(DietRecord)) == 1


@pytest.mark.asyncio
async def test_modify_bumps_version_and_rejects_old_confirm(db, tmp_path):
    user = await make_user(db)
    await make_food(db)
    settings = settings_for(tmp_path)

    async with workflow_at(settings.ai_diet_checkpoint_path) as workflow:
        service = DietTaskService(db, settings, user.id, workflow=workflow)
        created = await service.create(new_payload())
        task_id = created["task"]["taskId"]

        modified = await service.resume(
            task_id,
            TaskResumeRequest(action="modify", fields={"quantityG": 150}),
        )
        assert modified["task"]["previewVersion"] == 2
        assert modified["recordPreview"]["quantityG"] == 150
        assert modified["task"]["version"] == 2

        with pytest.raises(BusinessError) as stale:
            await service.resume(task_id, TaskResumeRequest(action="confirm", previewVersion=1))
        assert stale.value.code == 409

        # expectedVersion 落后同样拒绝。
        with pytest.raises(BusinessError) as conflict:
            await service.resume(
                task_id, TaskResumeRequest(action="confirm", previewVersion=2, expectedVersion=1)
            )
        assert conflict.value.code == 409


@pytest.mark.asyncio
async def test_cancel_and_cross_user_access(db, tmp_path):
    user = await make_user(db)
    other = await make_user(db, email="other@example.com")
    await make_food(db)
    settings = settings_for(tmp_path)

    async with workflow_at(settings.ai_diet_checkpoint_path) as workflow:
        service = DietTaskService(db, settings, user.id, workflow=workflow)
        created = await service.create(new_payload())
        task_id = created["task"]["taskId"]

        intruder = DietTaskService(db, settings, other.id, workflow=workflow)
        with pytest.raises(BusinessError) as not_found:
            await intruder.get(task_id)
        assert not_found.value.code == 404
        with pytest.raises(BusinessError):
            await intruder.resume(task_id, TaskResumeRequest(action="confirm", previewVersion=1))

        cancelled = await service.resume(task_id, TaskResumeRequest(action="cancel"))
        assert cancelled["task"]["status"] == "CANCELLED"
        assert await db.scalar(select(func.count()).select_from(DietRecord)) == 0


@pytest.mark.asyncio
async def test_expired_task_cannot_be_confirmed(db, tmp_path):
    user = await make_user(db)
    await make_food(db)
    settings = settings_for(tmp_path)

    async with workflow_at(settings.ai_diet_checkpoint_path) as workflow:
        service = DietTaskService(db, settings, user.id, workflow=workflow)
        created = await service.create(new_payload())
        task_id = created["task"]["taskId"]

        row = await db.scalar(select(AiWorkflowTask).where(AiWorkflowTask.task_id == task_id))
        row.expires_at = datetime.now() - timedelta(minutes=1)
        await db.commit()

        with pytest.raises(BusinessError) as expired:
            await service.resume(task_id, TaskResumeRequest(action="confirm", previewVersion=1))
        assert expired.value.code == 409
        assert await db.scalar(select(func.count()).select_from(DietRecord)) == 0


@pytest.mark.asyncio
async def test_food_not_found_asks_instead_of_fake_id(db, tmp_path):
    user = await make_user(db)
    await make_food(db)
    settings = settings_for(tmp_path)

    async with workflow_at(settings.ai_diet_checkpoint_path) as workflow:
        service = DietTaskService(db, settings, user.id, workflow=workflow)
        created = await service.create(new_payload(foodName="火星菜", quantityG=100))
        assert created["task"]["status"] == "WAITING_INPUT"
        assert created.get("recordPreview") is None
        assert created["error"]["code"] == "FOOD_NOT_FOUND"


@pytest.mark.asyncio
async def test_command_replay_is_recorded_once(db, tmp_path):
    user = await make_user(db)
    await make_food(db)
    settings = settings_for(tmp_path)

    async with workflow_at(settings.ai_diet_checkpoint_path) as workflow:
        service = DietTaskService(db, settings, user.id, workflow=workflow)
        created = await service.create(new_payload(quantityG=None, quantity=1, unit="碗"))
        task_id = created["task"]["taskId"]

        await service.resume(task_id, TaskResumeRequest(action="supplement", text="100克"), "req-x")
        await service.resume(task_id, TaskResumeRequest(action="supplement", text="100克"), "req-x")

        count = await db.scalar(select(func.count()).select_from(AiWorkflowCommand))
        assert count == 1
