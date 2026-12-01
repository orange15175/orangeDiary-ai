"""饮食任务接口契约测试。

覆盖前端会直接踩到的几处：

- 灰度开关关闭时路径 404（与聊天主开关一致），而不是返回空任务；
- 未登录 401、别人的任务号 404（不能靠错误码差集探测存在性）；
- 完整闭环：新建 → 确认 → 查询 → 活跃任务清空；
- 旧预览版本确认返回 409，前端据此刷新快照。
"""

from __future__ import annotations

import base64
from contextlib import AsyncExitStack
from datetime import date
from decimal import Decimal

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.api.auth import get_auth_service
from app.config import Settings
from app.db.base import Base
from app.db.session import get_session
from app.dependencies import get_session_store, get_settings
from app.main import create_app
from app.models.food import FoodItem
from app.models.health import ExerciseItem
from app.models.user import UserGoal, UserProfile
from app.services.auth_service import AuthService
from app.services.auth_session import InMemoryAuthSessionStore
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
        jwt_secret=base64.b64encode(b"diet-task-secret-key-32bytes!").decode("ascii"),
        ai_diet_workflow_enabled=True,
    )
    for key, value in overrides.items():
        object.__setattr__(base, key, value)
    return base


async def _make_client(settings: Settings, tmp_path, monkeypatch):
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    session = factory()
    store = InMemoryAuthSessionStore()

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

    app = create_app()
    app.dependency_overrides[get_auth_service] = lambda: AuthService(session, store, settings)
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_session_store] = lambda: store

    async def _session_override():
        yield session

    app.dependency_overrides[get_session] = _session_override

    stack = AsyncExitStack()
    path = tmp_path / "checkpoints.sqlite"
    saver = await stack.enter_async_context(AsyncSqliteSaver.from_conn_string(str(path)))
    workflow = DietWorkflow(saver, path)
    monkeypatch.setattr("app.services.ai_task_service.get_workflow", lambda: workflow)
    monkeypatch.setattr(
        "app.services.exercise_task_service.get_workflow",
        lambda: ExerciseWorkflow(workflow.saver, path),
    )

    http = AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
    return http, session, engine, stack


async def _register_and_login(http: AsyncClient, email: str) -> dict[str, str]:
    body = {
        "username": "橙子",
        "email": email,
        "password": "orange123",
        "confirmPassword": "orange123",
    }
    await http.post("/api/auth/register", json=body)
    tokens = (
        await http.post("/api/auth/login", json={"account": email, "password": "orange123"})
    ).json()["data"]
    return {"Authorization": f"Bearer {tokens['token']}"}


async def _complete_profile(session, email: str = "diet-api@example.com") -> None:
    from sqlalchemy import select

    from app.models.user import User

    user = await session.scalar(select(User).where(User.email == email))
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
    await session.commit()


@pytest_asyncio.fixture
async def client(tmp_path, monkeypatch):
    settings = build_settings(ai_diet_checkpoint_path=str(tmp_path / "checkpoints.sqlite"))
    http, session, engine, stack = await _make_client(settings, tmp_path, monkeypatch)
    try:
        yield http, session
    finally:
        await http.aclose()
        await stack.aclose()
        await session.close()
        await engine.dispose()


@pytest.mark.asyncio
async def test_disabled_switch_returns_404(tmp_path, monkeypatch):
    settings = build_settings(ai_diet_workflow_enabled=False)
    http, session, engine, stack = await _make_client(settings, tmp_path, monkeypatch)
    try:
        headers = await _register_and_login(http, "off@example.com")
        response = await http.post(
            "/api/ai/tasks/diet-record", json={"foodName": "米饭", "quantityG": 100}, headers=headers
        )
        assert response.status_code == 404
    finally:
        await http.aclose()
        await stack.aclose()
        await session.close()
        await engine.dispose()


@pytest.mark.asyncio
async def test_requires_login(client):
    http, _ = client
    response = await http.post("/api/ai/tasks/diet-record", json={"foodName": "米饭"})
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_create_confirm_and_query_flow(client):
    http, session = client
    headers = await _register_and_login(http, "diet-api@example.com")
    await _complete_profile(session)

    created = await http.post(
        "/api/ai/tasks/diet-record",
        json={"foodName": "米饭", "quantityG": 200, "mealType": "lunch"},
        headers=headers,
    )
    assert created.status_code == 200, created.text
    data = created.json()["data"]
    assert data["task"]["status"] == "WAITING_CONFIRMATION"
    task_id = data["task"]["taskId"]

    active = await http.get("/api/ai/tasks/active", headers=headers)
    assert active.json()["data"]["task"]["taskId"] == task_id

    confirmed = await http.post(
        f"/api/ai/tasks/{task_id}/resume",
        json={"action": "confirm", "previewVersion": 1},
        headers={**headers, "X-Request-Id": "api-confirm-1"},
    )
    assert confirmed.status_code == 200, confirmed.text
    assert confirmed.json()["data"]["task"]["status"] == "COMPLETED"
    assert confirmed.json()["data"]["record"]["id"] > 0

    after = await http.get("/api/ai/tasks/active", headers=headers)
    assert after.json()["data"] is None

    detail = await http.get(f"/api/ai/tasks/{task_id}", headers=headers)
    assert detail.json()["data"]["task"]["status"] == "COMPLETED"


@pytest.mark.asyncio
async def test_other_user_gets_404(client):
    http, session = client
    owner = await _register_and_login(http, "diet-api@example.com")
    await _complete_profile(session)
    created = await http.post(
        "/api/ai/tasks/diet-record",
        json={"foodName": "米饭", "quantityG": 100},
        headers=owner,
    )
    task_id = created.json()["data"]["task"]["taskId"]

    intruder = await _register_and_login(http, "intruder@example.com")
    assert (await http.get(f"/api/ai/tasks/{task_id}", headers=intruder)).status_code == 404
    assert (
        await http.post(
            f"/api/ai/tasks/{task_id}/resume",
            json={"action": "cancel"},
            headers=intruder,
        )
    ).status_code == 404


@pytest.mark.asyncio
async def test_stale_preview_confirm_conflicts(client):
    http, session = client
    headers = await _register_and_login(http, "diet-api@example.com")
    await _complete_profile(session)

    created = await http.post(
        "/api/ai/tasks/diet-record",
        json={"foodName": "米饭", "quantityG": 100, "mealType": "lunch"},
        headers=headers,
    )
    task_id = created.json()["data"]["task"]["taskId"]

    modified = await http.post(
        f"/api/ai/tasks/{task_id}/resume",
        json={"action": "modify", "fields": {"quantityG": 150}},
        headers=headers,
    )
    assert modified.json()["data"]["task"]["previewVersion"] == 2

    stale = await http.post(
        f"/api/ai/tasks/{task_id}/resume",
        json={"action": "confirm", "previewVersion": 1},
        headers=headers,
    )
    assert stale.status_code == 409


@pytest.mark.asyncio
async def test_exercise_task_flow_and_active_dispatch(client):
    """运动任务走同一套接口，`/active` 按 taskType 告知前端该渲染哪种卡。"""
    http, session = client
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
    headers = await _register_and_login(http, "exercise-api@example.com")
    # 保存前要过档案校验（身高/体重/目标齐全），否则会 428。
    await _complete_profile(session, "exercise-api@example.com")

    created = await http.post(
        "/api/ai/tasks/exercise-record",
        json={"exerciseName": "跑步"},
        headers=headers,
    )
    assert created.status_code == 200, created.text
    body = created.json()["data"]
    assert body["taskType"] == "exercise_record"
    assert body["task"]["status"] == "WAITING_INPUT"
    task_id = body["task"]["taskId"]

    preview = await http.post(
        f"/api/ai/tasks/{task_id}/resume",
        json={"action": "supplement", "text": "30分钟"},
        headers=headers,
    )
    assert preview.status_code == 200, preview.text
    preview_body = preview.json()["data"]
    assert preview_body["action"] == "confirm_exercise_record"
    assert preview_body["exercisePreview"]["durationMin"] == 30

    active = await http.get("/api/ai/tasks/active", headers=headers)
    assert active.json()["data"]["taskType"] == "exercise_record"
    assert active.json()["data"]["task"]["taskId"] == task_id

    done = await http.post(
        f"/api/ai/tasks/{task_id}/resume",
        json={
            "action": "confirm",
            "previewVersion": preview_body["task"]["previewVersion"],
            "expectedVersion": preview_body["task"]["version"],
        },
        headers=headers,
    )
    assert done.status_code == 200, done.text
    assert done.json()["data"]["task"]["status"] == "COMPLETED"
