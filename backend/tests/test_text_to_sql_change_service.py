"""受控写操作（M4）的服务层行为：跨用户、重复确认、过期、漂移、删除。

用 SQLite 真表 + 假执行器：目标行由只读执行器选，这里只桩掉"选哪些 id"，
写入、幂等、汇总刷新都走真实代码路径。真实 MySQL 的隔离另有集成用例。
"""

from __future__ import annotations

import dataclasses
from datetime import date, datetime, timedelta
from decimal import Decimal

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.config import Settings
from app.core.errors import BusinessError
from app.models.ai_change import AiDietChange
from app.models.diet import DietRecord
from app.models.food import FoodItem
from app.models.health import DailySummary
from app.models.user import User
from app.text_to_sql import generator
from app.text_to_sql.change_plan import ChangePlan
from app.text_to_sql.change_service import DietChangeService
from app.text_to_sql.read_executor import QueryResult

BASE = Settings.from_env()
RO_URL = "mysql+asyncmy://ro:pw@127.0.0.1:3306/calorie_tracker"
TARGET_SQL = "SELECT id FROM analytics_diet WHERE record_date = :target_date"
DAY = date(2026, 11, 26)


def settings(**overrides) -> Settings:
    base = dataclasses.replace(
        BASE,
        text_to_sql_enabled=True,
        text_to_sql_db_url=RO_URL,
        text_to_sql_change_enabled=True,
        database_url="sqlite+aiosqlite://",
        text_to_sql_change_max_rows=20,
        text_to_sql_change_ttl_seconds=900,
    )
    return dataclasses.replace(base, **overrides)


class FakeExecutor:
    def __init__(self, ids: list[int]) -> None:
        self.ids = ids
        self.calls: list[tuple[str, int]] = []

    async def run(self, query, user_id):
        self.calls.append((query.sql, user_id))
        return QueryResult(
            columns=("id",), rows=[(record_id,) for record_id in self.ids],
            truncated=False, elapsed_ms=1,
        )


@pytest_asyncio.fixture
async def db():
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    async with engine.begin() as conn:
        from app.db.base import Base

        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as session:
        yield session
    await engine.dispose()


async def _user(db, email: str) -> User:
    user = User(email=email, nickname=email, status="active", role="user")
    db.add(user)
    await db.commit()
    return user


async def _food(db, name: str = "米饭") -> FoodItem:
    food = FoodItem(
        name=name,
        category="主食",
        unit="g",
        calorie_per_100g=Decimal("116.00"),
        protein_per_100g=Decimal("2.60"),
        fat_per_100g=Decimal("0.30"),
        carb_per_100g=Decimal("25.80"),
        status="active",
    )
    db.add(food)
    await db.commit()
    return food


async def _record(db, user: User, food: FoodItem, **overrides) -> DietRecord:
    values = {
        "user_id": user.id,
        "food_item_id": food.id,
        "meal_type": "lunch",
        "food_name_snapshot": food.name,
        "quantity_g": Decimal("150.00"),
        "calorie_snapshot": Decimal("174.00"),
        "protein_snapshot": Decimal("3.90"),
        "fat_snapshot": Decimal("0.45"),
        "carb_snapshot": Decimal("38.70"),
        "record_time": datetime(2026, 11, 26, 12, 10),
        "record_date": DAY,
    }
    values.update(overrides)
    record = DietRecord(**values)
    db.add(record)
    await db.commit()
    return record


def fake_plan(monkeypatch, plan: ChangePlan) -> None:
    async def _generate(settings_, question, *, today):
        return plan

    monkeypatch.setattr(generator, "generate_change", _generate)


def update_plan(**changes) -> ChangePlan:
    return ChangePlan(
        action="update",
        target_sql=TARGET_SQL,
        target_params={"target_date": DAY.isoformat()},
        changes=changes,
        assumptions=["按 11-26 的午餐理解"],
    )


def delete_plan() -> ChangePlan:
    return ChangePlan(
        action="delete",
        target_sql=TARGET_SQL,
        target_params={"target_date": DAY.isoformat()},
        assumptions=["删除 11-26 的记录"],
    )


def service(db, user: User, executor: FakeExecutor, **overrides) -> DietChangeService:
    return DietChangeService(db, settings(**overrides), user.id, executor=executor)


# ---------------- 生成计划 ----------------

@pytest.mark.asyncio
async def test_plan_requires_both_switches(db, monkeypatch) -> None:
    user = await _user(db, "a@example.com")
    fake_plan(monkeypatch, update_plan(quantity_g=Decimal("200")))
    svc = DietChangeService(db, settings(text_to_sql_change_enabled=False), user.id)
    assert await svc.plan("把午饭的米饭改成 200 克") is None


@pytest.mark.asyncio
async def test_unsupported_action_explains_instead_of_silent_fallback(db, monkeypatch) -> None:
    """改日期做不到时要明说限度，不能悄悄退回通用聊天让用户以为系统没听懂。"""
    user = await _user(db, "a@example.com")

    async def _generate(settings_, question, *, today):
        raise __import__("app.text_to_sql.generator", fromlist=["PlanError"]).PlanError(
            "unsupported", "不支持修改记录日期，只能修改份量或餐次，或删除整条记录"
        )

    monkeypatch.setattr(generator, "generate_change", _generate)
    result = await service(db, user, FakeExecutor([])).plan("把11-26的午饭改到27号")

    assert result["changePreview"] is None
    assert "不支持修改记录日期" in result["reply"]
    assert await db.scalar(select(AiDietChange)) is None


@pytest.mark.asyncio
async def test_plan_without_match_creates_no_change(db, monkeypatch) -> None:
    user = await _user(db, "a@example.com")
    fake_plan(monkeypatch, update_plan(quantity_g=Decimal("200")))

    result = await service(db, user, FakeExecutor([])).plan("把午饭的米饭改成 200 克")

    assert result["changePreview"] is None
    assert "没有找到" in result["reply"]
    assert await db.scalar(select(AiDietChange)) is None


@pytest.mark.asyncio
async def test_plan_over_limit_refused_without_card(db, monkeypatch) -> None:
    user = await _user(db, "a@example.com")
    food = await _food(db)
    records = [await _record(db, user, food) for _ in range(3)]
    fake_plan(monkeypatch, update_plan(quantity_g=Decimal("200")))

    result = await service(
        db, user, FakeExecutor([r.id for r in records]), text_to_sql_change_max_rows=2
    ).plan("把午饭的米饭改成 200 克")

    assert result["changePreview"] is None
    assert "超过" in result["reply"]
    assert await db.scalar(select(AiDietChange)) is None


@pytest.mark.asyncio
async def test_plan_ignores_ids_of_other_users(db, monkeypatch) -> None:
    """只读执行器若返回了别人的 id，业务库按 user_id 复核后必须整单作废。"""
    mine = await _user(db, "a@example.com")
    other = await _user(db, "b@example.com")
    food = await _food(db)
    foreign = await _record(db, other, food)
    fake_plan(monkeypatch, update_plan(quantity_g=Decimal("200")))

    result = await service(db, mine, FakeExecutor([foreign.id])).plan("改一下")

    assert result["changePreview"] is None
    assert "不属于你" in result["reply"]
    assert await db.scalar(select(AiDietChange)) is None


@pytest.mark.asyncio
async def test_plan_persists_pending_preview(db, monkeypatch) -> None:
    user = await _user(db, "a@example.com")
    food = await _food(db)
    record = await _record(db, user, food)
    fake_plan(monkeypatch, update_plan(quantity_g=Decimal("200")))

    result = await service(db, user, FakeExecutor([record.id])).plan("把午饭的米饭改成 200 克")

    preview = result["changePreview"]
    assert preview["itemCount"] == 1
    assert preview["items"][0]["recordId"] == record.id
    assert preview["items"][0]["after"]["kcal"] == 232.0

    change = await db.scalar(select(AiDietChange))
    assert change.status == "PENDING"
    assert change.action == "update"
    assert change.expires_at > datetime.now()
    assert change.plan_json["items"][0]["recordId"] == record.id


# ---------------- 确认 ----------------

async def _pending(db, user, monkeypatch, executor, plan=None):
    fake_plan(monkeypatch, plan or update_plan(quantity_g=Decimal("200")))
    result = await service(db, user, executor).plan("把午饭的米饭改成 200 克")
    return result["changePreview"]["changeId"]


@pytest.mark.asyncio
async def test_confirm_writes_exactly_previewed_values(db, monkeypatch) -> None:
    user = await _user(db, "a@example.com")
    food = await _food(db)
    record = await _record(db, user, food)
    change_id = await _pending(db, user, monkeypatch, FakeExecutor([record.id]))

    result = await service(db, user, FakeExecutor([])).confirm(change_id)

    assert result["status"] == "APPLIED"
    assert result["appliedCount"] == 1
    await db.refresh(record)
    # 写入值必须等于卡片上显示的 after，不在确认时重算。
    assert record.quantity_g == Decimal("200.00")
    assert record.calorie_snapshot == Decimal("232.00")
    assert record.protein_snapshot == Decimal("5.20")
    summary = await db.scalar(
        select(DailySummary).where(
            DailySummary.user_id == user.id, DailySummary.summary_date == DAY
        )
    )
    assert summary is not None
    assert summary.total_intake_calorie == Decimal("232.00")


@pytest.mark.asyncio
async def test_confirm_is_idempotent(db, monkeypatch) -> None:
    user = await _user(db, "a@example.com")
    food = await _food(db)
    record = await _record(db, user, food)
    change_id = await _pending(db, user, monkeypatch, FakeExecutor([record.id]))
    svc = service(db, user, FakeExecutor([]))

    first = await svc.confirm(change_id)
    # 模拟用户再改一次数量，若重复确认又写一遍，这里会变回 200。
    record.quantity_g = Decimal("250.00")
    await db.commit()
    second = await svc.confirm(change_id)

    assert second == first
    await db.refresh(record)
    assert record.quantity_g == Decimal("250.00")


@pytest.mark.asyncio
async def test_confirm_rejects_drift(db, monkeypatch) -> None:
    user = await _user(db, "a@example.com")
    food = await _food(db)
    record = await _record(db, user, food)
    change_id = await _pending(db, user, monkeypatch, FakeExecutor([record.id]))

    record.quantity_g = Decimal("180.00")
    await db.commit()

    with pytest.raises(BusinessError) as caught:
        await service(db, user, FakeExecutor([])).confirm(change_id)
    assert caught.value.code == 409
    change = await db.scalar(select(AiDietChange))
    assert change.status == "PENDING"  # 作废但不自动取消，用户可重新生成


@pytest.mark.asyncio
async def test_confirm_rejects_expired(db, monkeypatch) -> None:
    user = await _user(db, "a@example.com")
    food = await _food(db)
    record = await _record(db, user, food)
    change_id = await _pending(db, user, monkeypatch, FakeExecutor([record.id]))

    change = await db.scalar(select(AiDietChange))
    change.expires_at = datetime.now() - timedelta(seconds=1)
    await db.commit()

    with pytest.raises(BusinessError) as caught:
        await service(db, user, FakeExecutor([])).confirm(change_id)
    assert caught.value.code == 409
    await db.refresh(change)
    assert change.status == "EXPIRED"
    await db.refresh(record)
    assert record.quantity_g == Decimal("150.00")


@pytest.mark.asyncio
async def test_confirm_after_cancel_rejected(db, monkeypatch) -> None:
    user = await _user(db, "a@example.com")
    food = await _food(db)
    record = await _record(db, user, food)
    change_id = await _pending(db, user, monkeypatch, FakeExecutor([record.id]))
    svc = service(db, user, FakeExecutor([]))

    cancelled = await svc.cancel(change_id)
    assert cancelled["status"] == "CANCELLED"
    with pytest.raises(BusinessError):
        await svc.confirm(change_id)


@pytest.mark.asyncio
async def test_confirm_other_users_change_is_404(db, monkeypatch) -> None:
    owner = await _user(db, "a@example.com")
    intruder = await _user(db, "b@example.com")
    food = await _food(db)
    record = await _record(db, owner, food)
    change_id = await _pending(db, owner, monkeypatch, FakeExecutor([record.id]))

    with pytest.raises(BusinessError) as caught:
        await service(db, intruder, FakeExecutor([])).confirm(change_id)
    assert caught.value.code == 404
    await db.refresh(record)
    assert record.quantity_g == Decimal("150.00")


@pytest.mark.asyncio
async def test_delete_removes_record_and_refreshes_summary(db, monkeypatch) -> None:
    user = await _user(db, "a@example.com")
    food = await _food(db)
    record = await _record(db, user, food)
    change_id = await _pending(db, user, monkeypatch, FakeExecutor([record.id]), plan=delete_plan())

    result = await service(db, user, FakeExecutor([])).confirm(change_id)

    assert result["appliedCount"] == 1
    assert await db.scalar(select(DietRecord).where(DietRecord.id == record.id)) is None
    summary = await db.scalar(
        select(DailySummary).where(
            DailySummary.user_id == user.id, DailySummary.summary_date == DAY
        )
    )
    assert summary.total_intake_calorie == Decimal("0.00")
    assert summary.diet_count == 0


@pytest.mark.asyncio
async def test_meal_type_change_keeps_kcal(db, monkeypatch) -> None:
    user = await _user(db, "a@example.com")
    food = await _food(db)
    record = await _record(db, user, food)
    change_id = await _pending(
        db, user, monkeypatch, FakeExecutor([record.id]), plan=update_plan(meal_type="dinner")
    )

    await service(db, user, FakeExecutor([])).confirm(change_id)

    await db.refresh(record)
    assert record.meal_type == "dinner"
    assert record.calorie_snapshot == Decimal("174.00")


@pytest.mark.asyncio
async def test_confirm_gone_record_rejected(db, monkeypatch) -> None:
    user = await _user(db, "a@example.com")
    food = await _food(db)
    record = await _record(db, user, food)
    change_id = await _pending(db, user, monkeypatch, FakeExecutor([record.id]))

    await db.delete(record)
    await db.commit()

    with pytest.raises(BusinessError) as caught:
        await service(db, user, FakeExecutor([])).confirm(change_id)
    assert "不存在" in caught.value.message
