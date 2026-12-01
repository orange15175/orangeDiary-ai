"""聊天入口接入饮食任务后的行为测试。

只验证分流本身：任务层是否被调用、做菜话题是否会被待办任务吞掉、
开关关闭时是否完全回到原链路。模型与检索都替换成静态值，不产生费用。
"""

from __future__ import annotations

import base64
from contextlib import AsyncExitStack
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
from app.db.base import Base
from app.models.ai_task import AiWorkflowTask  # noqa: F401 - 触发建表
from app.models.diet import DietRecord
from app.models.food import FoodItem
from app.models.health import ExerciseItem
from app.models.user import User, UserGoal, UserProfile
from app.services.ai_conversation import ConversationService
from app.services.ai_service import AiChatService
from app.workflows.diet_record.runtime import DietWorkflow
from app.workflows.exercise_record.runtime import ExerciseWorkflow


def build_settings(**overrides) -> Settings:
    base = Settings(
        deepseek_api_key="test",
        deepseek_base_url="https://example.invalid",
        deepseek_model="test-model",
        deepseek_timeout_seconds=1.0,
        deepseek_input_price_per_million=0.0,
        deepseek_output_price_per_million=0.0,
        jwt_secret=base64.b64encode(b"diet-chat-secret-key-32bytes").decode("ascii"),
        ai_diet_workflow_enabled=True,
    )
    for key, value in overrides.items():
        object.__setattr__(base, key, value)
    return base


@pytest_asyncio.fixture
async def env(tmp_path, monkeypatch):
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    session = factory()

    user = User(email="chat-task@example.com", nickname="橙子", status="active", role="user")
    session.add(user)
    await session.commit()
    session.add(
        UserProfile(
            user_id=user.id,
            gender="female",
            height_cm=Decimal("165.00"),
            current_weight_kg=Decimal("55.00"),
            target_weight_kg=Decimal("52.00"),
            activity_level="medium",
        )
    )
    session.add(
        UserGoal(
            user_id=user.id,
            goal_type="lose",
            daily_intake_target=Decimal("1600.00"),
            start_date=date(2026, 11, 1),
            status="active",
        )
    )
    session.add(
        FoodItem(
            name="米饭",
            category="谷物",
            unit="g",
            calorie_per_100g=Decimal("116.00"),
            protein_per_100g=Decimal("2.60"),
            fat_per_100g=Decimal("0.30"),
            carb_per_100g=Decimal("25.90"),
            status="active",
        )
    )
    await session.commit()

    path = tmp_path / "checkpoints.sqlite"
    stack = AsyncExitStack()
    saver = await stack.enter_async_context(AsyncSqliteSaver.from_conn_string(str(path)))
    workflow = DietWorkflow(saver, path)
    monkeypatch.setattr("app.services.ai_task_service.get_workflow", lambda: workflow)
    # 运动任务复用同一个 saver：这里给出对应的持有者即可。
    monkeypatch.setattr(
        "app.services.exercise_task_service.get_workflow",
        lambda: ExerciseWorkflow(workflow.saver, path),
    )

    settings = build_settings(ai_diet_checkpoint_path=str(path))

    def make_service(overrides=None):
        current = replace(settings, **(overrides or {}))
        return AiChatService(
            session, current, user.id, conversation_service=ConversationService(session, current)
        )

    yield session, settings, make_service, user

    await stack.aclose()
    await session.close()
    await engine.dispose()


def food_classification(amount_g: float = 200) -> dict:
    return {
        "intents": [
            {
                "intent": "food_record",
                "slots": {
                    "food_name": "米饭",
                    "quantity": amount_g,
                    "unit": "克",
                    "amount_g": amount_g,
                    "meal_type": "lunch",
                },
                "missing_slots": [],
            }
        ],
        "reply": None,
    }


@pytest.mark.asyncio
async def test_chat_creates_task_then_confirms(env):
    session, _, make_service, _ = env
    service = make_service()

    turn = await service._diet_task_turn(
        "中午吃了200克米饭", food_classification(), "conv-1", task_id=None, expected_version=None
    )
    assert turn is not None
    assert turn["task"]["status"] == "WAITING_CONFIRMATION"
    assert turn["recordPreview"]["quantityG"] == 200
    assert turn["recordPreview"]["nutrients"]["calorie"] == 232.0
    task_id = turn["task"]["taskId"]

    # 补一句新的克数：仍落在同一任务上，预览版本递增。
    modified = await service._diet_task_turn(
        "改成150克", food_classification(150), "conv-1", task_id=None, expected_version=None
    )
    assert modified["task"]["taskId"] == task_id
    assert modified["recordPreview"]["quantityG"] == 150

    confirm = await service._diet_task_turn(
        "确认", {"intents": [], "reply": None}, "conv-1", task_id=None, expected_version=None
    )
    assert confirm["task"]["status"] == "COMPLETED"
    assert await session.scalar(select(func.count()).select_from(DietRecord)) == 1


@pytest.mark.asyncio
async def test_cooking_turn_is_not_swallowed_by_active_task(env):
    _, _, make_service, _ = env
    service = make_service()

    await service._diet_task_turn(
        "中午吃了200克米饭", food_classification(), "conv-2", task_id=None, expected_version=None
    )
    turn = await service._diet_task_turn(
        "红烧肉怎么做",
        {"intents": [{"intent": "cooking", "slots": {"dish_name": "红烧肉"}}], "reply": None},
        "conv-2",
        task_id=None,
        expected_version=None,
    )
    # 返回 None 表示继续走普通聊天，待办任务不被菜谱问题吞掉。
    assert turn is None


@pytest.mark.asyncio
async def test_vague_sentence_does_not_hijack_task(env):
    _, _, make_service, _ = env
    service = make_service()

    await service._diet_task_turn(
        "中午吃了200克米饭", food_classification(), "conv-3", task_id=None, expected_version=None
    )
    turn = await service._diet_task_turn(
        "今天心情不错", {"intents": [], "reply": None}, "conv-3", task_id=None, expected_version=None
    )
    assert turn is None


@pytest.mark.asyncio
async def test_switch_off_keeps_old_path(env):
    _, _, make_service, _ = env
    service = make_service({"ai_diet_workflow_enabled": False})
    turn = await service._diet_task_turn(
        "中午吃了200克米饭", food_classification(), "conv-4", task_id=None, expected_version=None
    )
    assert turn is None


def exercise_classification(minutes: int = 30) -> dict:
    return {
        "intents": [
            {
                "intent": "exercise_record",
                "slots": {"exercise_name": "跑步", "duration_min": minutes},
                "missing_slots": [],
            }
        ],
        "reply": None,
    }


@pytest.mark.asyncio
async def test_chat_creates_exercise_task(env):
    session, _, make_service, _ = env
    session.add(
        ExerciseItem(
            name="跑步",
            category="有氧",
            calorie_per_unit=Decimal("8.00"),
            unit_type="minute",
            status="active",
        )
    )
    await session.commit()
    service = make_service()

    turn = await service._diet_task_turn(
        "跑步30分钟", exercise_classification(), "conv-ex", task_id=None, expected_version=None
    )
    assert turn is not None
    assert turn["taskType"] == "exercise_record"
    assert turn["action"] == "confirm_exercise_record"
    assert turn["exercisePreview"]["durationMin"] == 30
    assert turn["task"]["taskId"].startswith("ex_")


@pytest.mark.asyncio
async def test_diet_and_exercise_tasks_coexist(env):
    """两类任务各自一个待办：饮食卡没确认也不能挡住运动记录。"""
    session, _, make_service, _ = env
    session.add(
        ExerciseItem(
            name="跑步",
            category="有氧",
            calorie_per_unit=Decimal("8.00"),
            unit_type="minute",
            status="active",
        )
    )
    await session.commit()
    service = make_service()

    diet_turn = await service._diet_task_turn(
        "中午吃了200克米饭", food_classification(), "conv-both", task_id=None, expected_version=None
    )
    assert diet_turn["taskType"] == "diet_record"

    exercise_turn = await service._diet_task_turn(
        "跑步30分钟", exercise_classification(), "conv-both", task_id=None, expected_version=None
    )
    assert exercise_turn["taskType"] == "exercise_record"
    # 饮食卡仍在等待确认，没有被运动任务覆盖。
    active = await service._record_task_service(diet_turn["task"]["taskId"])
    assert (await active.active())["task"]["taskId"] == diet_turn["task"]["taskId"]
