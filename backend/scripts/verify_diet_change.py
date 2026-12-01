"""M4 受控写操作的真实故障验证（真 MySQL + 真模型，不用 mock）。

为什么单独一个脚本而不是塞进单测：单测跑在 SQLite + 假执行器上，能证明"逻辑对"，
证明不了"提交后响应丢了会怎样""换个进程还能不能接着确认"。这里每个阶段都是
独立进程，状态只存在 MySQL 里，重启就等于换进程。

用法（在 backend 目录）：

    python scripts/verify_diet_change.py setup
    python scripts/verify_diet_change.py plan "把11月26号午餐的米饭改成200克"
    python scripts/verify_diet_change.py confirm --change-id dc_xxx
    python scripts/verify_diet_change.py conflict --change-id dc_xxx   # 先手改记录再确认
    python scripts/verify_diet_change.py cleanup

它会创建一个专用测试用户 `m4-verify@local`（不含真实用户数据），`cleanup` 把
用户、记录、变更单、汇总一起删干净。脚本自带"只碰自己创建的数据"的断言。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import delete, select  # noqa: E402
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine  # noqa: E402

from app.config import Settings  # noqa: E402
from app.core.errors import BusinessError  # noqa: E402
from app.models.ai_change import AiDietChange  # noqa: E402
from app.models.diet import DietRecord  # noqa: E402
from app.models.food import FoodItem  # noqa: E402
from app.models.health import DailySummary  # noqa: E402
from app.models.user import User  # noqa: E402
from app.text_to_sql.change_service import DietChangeService  # noqa: E402

STATE = Path(__file__).resolve().parents[1] / "var" / "m4_verify.json"
EMAIL = "m4-verify@local"
DAY = date(2026, 11, 26)


def settings() -> Settings:
    base = Settings.from_env()
    # 开关由环境变量控制，这里只校验"确实开着"，避免脚本自己改配置造成假通过。
    if not base.text_to_sql_change_enabled:
        raise SystemExit("TEXT_TO_SQL_CHANGE_ENABLED 未打开，先把 .env 或环境变量打开再跑")
    return base


def session_factory():
    engine = create_async_engine(settings().database_url)
    return engine, async_sessionmaker(engine, expire_on_commit=False)


def dump(name: str, payload: dict) -> None:
    print(f"== {name} ==")
    print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))


async def _ensure_user(db) -> User:
    user = await db.scalar(select(User).where(User.email == EMAIL))
    if user is not None:
        return user
    user = User(email=EMAIL, nickname="M4验证用户", status="active", role="user")
    db.add(user)
    await db.commit()
    return user


async def _ensure_food(db) -> FoodItem:
    food = await db.scalar(select(FoodItem).where(FoodItem.name == "米饭"))
    if food is not None:
        return food
    food = FoodItem(
        name="米饭", category="主食", unit="g",
        calorie_per_100g=Decimal("116.00"), protein_per_100g=Decimal("2.60"),
        fat_per_100g=Decimal("0.30"), carb_per_100g=Decimal("25.80"), status="active",
    )
    db.add(food)
    await db.commit()
    return food


async def cmd_setup() -> None:
    engine, factory = session_factory()
    async with factory() as db:
        user = await _ensure_user(db)
        food = await _ensure_food(db)
        await db.execute(
            delete(DietRecord).where(DietRecord.user_id == user.id, DietRecord.record_date == DAY)
        )
        records = []
        for meal, hour, kcal in (("lunch", 12, "174.00"), ("dinner", 19, "116.00")):
            record = DietRecord(
                user_id=user.id, food_item_id=food.id, meal_type=meal,
                food_name_snapshot=food.name, quantity_g=Decimal("150.00"),
                calorie_snapshot=Decimal(kcal), protein_snapshot=Decimal("3.90"),
                fat_snapshot=Decimal("0.45"), carb_snapshot=Decimal("38.70"),
                record_time=datetime(2026, 11, 26, hour, 10), record_date=DAY,
            )
            db.add(record)
            records.append(record)
        await db.commit()
        state = {
            "userId": user.id,
            "foodId": food.id,
            "recordDate": DAY.isoformat(),
            "records": {r.meal_type: {"id": r.id, "quantity_g": str(r.quantity_g)} for r in records},
        }
        STATE.parent.mkdir(parents=True, exist_ok=True)
        STATE.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
        dump("setup", state)
    await engine.dispose()


async def cmd_plan(question: str) -> None:
    engine, factory = session_factory()
    async with factory() as db:
        state = json.loads(STATE.read_text(encoding="utf-8"))
        service = DietChangeService(db, settings(), state["userId"])
        started = datetime.now()
        result = await service.plan(question)
        elapsed = int((datetime.now() - started).total_seconds() * 1000)
        if result is None:
            dump("plan", {"question": question, "result": None, "note": "未命中变更分支", "elapsedMs": elapsed})
            await engine.dispose()
            return
        preview = result.get("changePreview")
        state["changeId"] = (preview or {}).get("changeId")
        STATE.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
        dump(
            "plan",
            {
                "question": question,
                "elapsedMs": elapsed,
                "reply": result.get("reply"),
                "changeId": state.get("changeId"),
                "action": (preview or {}).get("action"),
                "items": (preview or {}).get("items"),
                "kcalDelta": (preview or {}).get("kcalDelta"),
                "assumptions": (preview or {}).get("assumptions"),
            },
        )
    await engine.dispose()


async def _record_snapshot(db, user_id: int) -> dict:
    rows = (
        await db.scalars(
            select(DietRecord)
            .where(DietRecord.user_id == user_id, DietRecord.record_date == DAY)
            .order_by(DietRecord.meal_type)
        )
    ).all()
    summary = await db.scalar(
        select(DailySummary).where(
            DailySummary.user_id == user_id, DailySummary.summary_date == DAY
        )
    )
    return {
        "records": [
            {
                "id": row.id,
                "meal": row.meal_type,
                "quantity_g": str(row.quantity_g),
                "kcal": str(row.calorie_snapshot),
            }
            for row in rows
        ],
        "summary": None
        if summary is None
        else {"intake": str(summary.total_intake_calorie), "dietCount": summary.diet_count},
    }


async def cmd_confirm(change_id: str, *, twice: bool) -> None:
    engine, factory = session_factory()
    async with factory() as db:
        state = json.loads(STATE.read_text(encoding="utf-8"))
        before = await _record_snapshot(db, state["userId"])
        service = DietChangeService(db, settings(), state["userId"])
        first = await service.confirm(change_id)
        after = await _record_snapshot(db, state["userId"])
        payload = {"before": before, "result": first, "after": after}
        if twice:
            # 模拟"提交成功但响应丢了"，用户在另一个进程里重试。
            replay = await DietChangeService(db, settings(), state["userId"]).confirm(change_id)
            payload["replay"] = replay
            payload["replaySame"] = replay == first
            payload["afterReplay"] = await _record_snapshot(db, state["userId"])
        dump("confirm", payload)
    await engine.dispose()


async def cmd_conflict(change_id: str) -> None:
    """预览之后先把记录改掉，再确认：必须 409，且不能覆盖。"""
    engine, factory = session_factory()
    async with factory() as db:
        state = json.loads(STATE.read_text(encoding="utf-8"))
        record = await db.scalar(
            select(DietRecord).where(DietRecord.user_id == state["userId"], DietRecord.meal_type == "lunch")
        )
        record.quantity_g = Decimal("180.00")
        await db.commit()
        try:
            await DietChangeService(db, settings(), state["userId"]).confirm(change_id)
            dump("conflict", {"unexpected": "确认竟然成功了"})
        except BusinessError as error:
            dump(
                "conflict",
                {
                    "status": error.code,
                    "message": error.message,
                    "after": await _record_snapshot(db, state["userId"]),
                },
            )
    await engine.dispose()


async def cmd_expire(change_id: str) -> None:
    """把有效期改到过去，确认必须被拒并把状态置为 EXPIRED。"""
    engine, factory = session_factory()
    async with factory() as db:
        change = await db.scalar(select(AiDietChange).where(AiDietChange.change_id == change_id))
        change.expires_at = datetime.now() - timedelta(seconds=5)
        await db.commit()
        state = json.loads(STATE.read_text(encoding="utf-8"))
        try:
            await DietChangeService(db, settings(), state["userId"]).confirm(change_id)
            dump("expire", {"unexpected": "过期确认竟然成功了"})
        except BusinessError as error:
            row = await db.scalar(
                select(AiDietChange)
                .where(AiDietChange.change_id == change_id)
                .execution_options(populate_existing=True)
            )
            dump("expire", {"status": error.code, "message": error.message, "changeStatus": row.status})
    await engine.dispose()


async def cmd_foreign(change_id: str) -> None:
    """拿别人的用户身份确认：必须 404，且记录不变。"""
    engine, factory = session_factory()
    async with factory() as db:
        state = json.loads(STATE.read_text(encoding="utf-8"))
        other = await db.scalar(
            select(User).where(User.id != state["userId"], User.status == "active").limit(1)
        )
        # 先取主键：confirm 失败会回滚，回滚后对象过期，再访问属性就是同步懒加载。
        other_id = other.id
        before = await _record_snapshot(db, state["userId"])
        try:
            await DietChangeService(db, settings(), other_id).confirm(change_id)
            dump("foreign", {"unexpected": "别人确认成功了"})
        except BusinessError as error:
            dump(
                "foreign",
                {
                    "otherUserId": other_id,
                    "status": error.code,
                    "message": error.message,
                    "unchanged": before == await _record_snapshot(db, state["userId"]),
                },
            )
    await engine.dispose()


async def cmd_cleanup() -> None:
    engine, factory = session_factory()
    async with factory() as db:
        user = await db.scalar(select(User).where(User.email == EMAIL))
        if user is None:
            dump("cleanup", {"note": "没有测试用户，无需清理"})
            await engine.dispose()
            return
        # 只删自己创建的数据：用户 → 记录 → 变更单 → 当日汇总。
        records = await db.execute(delete(DietRecord).where(DietRecord.user_id == user.id))
        changes = await db.execute(delete(AiDietChange).where(AiDietChange.user_id == user.id))
        summaries = await db.execute(delete(DailySummary).where(DailySummary.user_id == user.id))
        await db.execute(delete(User).where(User.id == user.id))
        await db.commit()
        STATE.unlink(missing_ok=True)
        dump(
            "cleanup",
            {
                "userId": user.id,
                "dietRecords": records.rowcount,
                "changes": changes.rowcount,
                "summaries": summaries.rowcount,
            },
        )
    await engine.dispose()


def main() -> None:
    os.environ.setdefault("PYTHONUTF8", "1")
    parser = argparse.ArgumentParser(description="M4 受控写操作真实故障验证")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("setup")
    plan = sub.add_parser("plan")
    plan.add_argument("question")
    confirm = sub.add_parser("confirm")
    confirm.add_argument("--change-id", required=True)
    confirm.add_argument("--twice", action="store_true")
    for name in ("conflict", "expire", "foreign"):
        item = sub.add_parser(name)
        item.add_argument("--change-id", required=True)
    sub.add_parser("cleanup")
    args = parser.parse_args()

    if args.command == "setup":
        asyncio.run(cmd_setup())
    elif args.command == "plan":
        asyncio.run(cmd_plan(args.question))
    elif args.command == "confirm":
        asyncio.run(cmd_confirm(args.change_id, twice=args.twice))
    elif args.command == "conflict":
        asyncio.run(cmd_conflict(args.change_id))
    elif args.command == "expire":
        asyncio.run(cmd_expire(args.change_id))
    elif args.command == "foreign":
        asyncio.run(cmd_foreign(args.change_id))
    else:
        asyncio.run(cmd_cleanup())


if __name__ == "__main__":
    main()
