"""为 text-to-SQL 评估种一份**确定性**的饮食数据（专用用户，不含真实用户数据）。

为什么不用真实用户的数据：题集的 gold 结果必须是可复现的。真实数据每天都在变，
今天写下的 `1487.35` 明天就可能是 `1200.00`，那样的"准确率"没有意义。所以：

- 专用用户 `sql-eval@local`，只由本脚本创建和删除。
- 日期固定 2026-08-01 ~ 2026-10-31（92 天），规则化生成：面包早餐、米饭+鸡胸肉午餐、
  面条+黄瓜晚餐、每 4 天一份花生加餐。
- 刻意留下几种真实数据里一定有的"坑"：
  * 整天空缺（2026-08-10、09-15、09-16、09-17、10-20）——日均分母不能补 0；
  * 只吃了一顿（2026-09-01）——按天聚合时不能丢这天；
  * 营养素为 NULL（08-15 晚餐、10-05 午餐）——NULL 不等于 0，不许 COALESCE；
  * 同一食物不同份量（米饭 120~190g）——Top-N 与极值不是同一个答案。
- 结束时打印 `seedDigest`：对 (日期, 食物, 克数, 热量) 取哈希。重复执行应完全一致，
  一旦不一致说明规则被改过，题集里的 gold 需要重新核对。

用法（backend 目录）：

    python scripts/seed_sql_eval_user.py            # 建用户 + 种数据（幂等：先清后种）
    python scripts/seed_sql_eval_user.py --cleanup  # 只删
    python scripts/seed_sql_eval_user.py --check    # 只校验（不写库）
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import sys
from datetime import date, datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import delete, select  # noqa: E402
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine  # noqa: E402

from app.config import Settings  # noqa: E402
from app.models.diet import DietRecord  # noqa: E402
from app.models.food import FoodItem  # noqa: E402
from app.models.user import User  # noqa: E402

EMAIL = "sql-eval@local"
SEED_VERSION = "2026-11-29.1"
START = date(2026, 8, 1)
END = date(2026, 10, 31)  # 含

# 整天空缺：用来验证"日均分母只用有记录的天数"。
SKIP_DAYS = {
    date(2026, 8, 10),
    date(2026, 9, 15),
    date(2026, 9, 16),
    date(2026, 9, 17),
    date(2026, 10, 20),
}
# 只吃早餐：按天聚合时这天必须出现，不能因为"记录少"被丢。
PARTIAL_DAY = date(2026, 9, 1)
# 这两天的对应餐次营养素写 NULL：NULL 不是 0。
NULL_DAYS = {date(2026, 8, 15): "dinner", date(2026, 10, 5): "lunch"}

# 早餐固定；午餐/晚餐份量按天序号变化，保证"最高的一天"不是随便哪一天。
BREAKFAST = ("面包", Decimal("60"), "08:10")
LUNCH_STAPLE = ("米饭", Decimal("120"), "12:10")
LUNCH_PROTEIN = ("鸡胸肉", Decimal("80"), "12:15")
DINNER_STAPLE = ("面条", Decimal("100"), "18:30")
DINNER_VEG = ("黄瓜", Decimal("100"), "18:35")
SNACK = ("花生", Decimal("20"), "15:30")
EXTRA_DAY = date(2026, 9, 20)
EXTRA_FOOD = ("豆腐", Decimal("150"), "12:20")

_CENT = Decimal("0.01")


def settings() -> Settings:
    return Settings.from_env()


def session_factory():
    engine = create_async_engine(settings().database_url)
    return engine, async_sessionmaker(engine, expire_on_commit=False)


def _rows() -> list[dict]:
    """按规则展开成记录列表。纯函数，方便 --check 与哈希校验。"""
    rows: list[dict] = []
    day = START
    index = 0
    while day <= END:
        index += 1
        if day not in SKIP_DAYS:
            rows.append(_row(day, "breakfast", *BREAKFAST))
            if day != PARTIAL_DAY:
                rice = Decimal(120 + (index * 7) % 80)
                chicken = Decimal(80 + (index * 11) % 60)
                noodle = Decimal(100 + (index * 13) % 80)
                rows.append(_row(day, "lunch", LUNCH_STAPLE[0], rice, LUNCH_STAPLE[2]))
                rows.append(_row(day, "lunch", LUNCH_PROTEIN[0], chicken, LUNCH_PROTEIN[2]))
                rows.append(_row(day, "dinner", DINNER_STAPLE[0], noodle, DINNER_STAPLE[2]))
                rows.append(_row(day, "dinner", *DINNER_VEG))
                if index % 4 == 0:
                    rows.append(_row(day, "snack", *SNACK))
                if day == EXTRA_DAY:
                    rows.append(_row(day, "lunch", *EXTRA_FOOD))
        day += timedelta(days=1)
    return rows


def _row(day: date, meal: str, food: str, quantity: Decimal, clock: str) -> dict:
    null_nutrients = NULL_DAYS.get(day) == meal
    return {
        "date": day.isoformat(),
        "meal": meal,
        "food": food,
        "quantity": str(quantity),
        "clock": clock,
        "nullNutrients": null_nutrients,
    }


def digest_of(rows: list[dict]) -> str:
    payload = "|".join(
        f"{row['date']},{row['meal']},{row['food']},{row['quantity']},"
        f"{row['clock']},{'N' if row['nullNutrients'] else '-'}"
        for row in rows
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


async def _foods(db, names: set[str]) -> dict[str, FoodItem]:
    result = await db.scalars(select(FoodItem).where(FoodItem.name.in_(names)))
    found = {food.name: food for food in result.all()}
    missing = names - found.keys()
    if missing:
        raise SystemExit(f"食物库里缺少 {sorted(missing)}，请先导入基础食物再种数据")
    return found


def _snapshot(food: FoodItem, quantity: Decimal, *, null_nutrients: bool) -> dict:
    kcal = (quantity * Decimal(food.calorie_per_100g) / Decimal("100")).quantize(
        _CENT, rounding=ROUND_HALF_UP
    )
    if null_nutrients:
        return {"kcal": kcal, "protein": None, "fat": None, "carb": None}

    def scaled(value) -> Decimal | None:
        if value is None:
            return None
        return (quantity * Decimal(value) / Decimal("100")).quantize(_CENT, rounding=ROUND_HALF_UP)

    return {
        "kcal": kcal,
        "protein": scaled(food.protein_per_100g),
        "fat": scaled(food.fat_per_100g),
        "carb": scaled(food.carb_per_100g),
    }


async def seed() -> None:
    rows = _rows()
    expected = digest_of(rows)
    engine, factory = session_factory()
    try:
        async with factory() as db:
            user = await db.scalar(select(User).where(User.email == EMAIL))
            if user is None:
                user = User(email=EMAIL, nickname="SQL评估用户", status="active", role="user")
                db.add(user)
                await db.commit()
            user_id = user.id

            # 先清后种：重复执行必须得到同一份数据，不能叠加。
            await db.execute(delete(DietRecord).where(DietRecord.user_id == user_id))
            await db.commit()

            foods = await _foods(db, {row["food"] for row in rows})
            for row in rows:
                food = foods[row["food"]]
                quantity = Decimal(row["quantity"])
                snapshot = _snapshot(food, quantity, null_nutrients=row["nullNutrients"])
                day = date.fromisoformat(row["date"])
                clock = datetime.fromisoformat(f"{row['date']}T{row['clock']}:00")
                db.add(
                    DietRecord(
                        user_id=user_id,
                        food_item_id=food.id,
                        meal_type=row["meal"],
                        food_name_snapshot=food.name,
                        quantity_g=quantity,
                        calorie_snapshot=snapshot["kcal"],
                        protein_snapshot=snapshot["protein"],
                        fat_snapshot=snapshot["fat"],
                        carb_snapshot=snapshot["carb"],
                        record_time=clock,
                        record_date=day,
                    )
                )
            await db.commit()

            stats = await _stats(db, user_id)
            print(f"userId={user_id} records={len(rows)} seedVersion={SEED_VERSION}")
            print(f"seedDigest={expected}")
            print(f"库内={stats}")
    finally:
        await engine.dispose()


async def _stats(db, user_id: int) -> dict:
    from sqlalchemy import func

    total = await db.scalar(
        select(func.count()).select_from(DietRecord).where(DietRecord.user_id == user_id)
    )
    kcal = await db.scalar(
        select(func.sum(DietRecord.calorie_snapshot)).where(DietRecord.user_id == user_id)
    )
    days = await db.scalar(
        select(func.count(func.distinct(DietRecord.record_date))).where(
            DietRecord.user_id == user_id
        )
    )
    first = await db.scalar(
        select(func.min(DietRecord.record_date)).where(DietRecord.user_id == user_id)
    )
    last = await db.scalar(
        select(func.max(DietRecord.record_date)).where(DietRecord.user_id == user_id)
    )
    return {
        "records": int(total or 0),
        "days": int(days or 0),
        "kcalTotal": str(kcal or 0),
        "from": str(first),
        "to": str(last),
    }


async def cleanup() -> None:
    engine, factory = session_factory()
    try:
        async with factory() as db:
            user = await db.scalar(select(User).where(User.email == EMAIL))
            if user is None:
                print("没有可清理的评估用户")
                return
            user_id = user.id
            await db.execute(delete(DietRecord).where(DietRecord.user_id == user_id))
            await db.execute(delete(User).where(User.id == user_id))
            await db.commit()
            print(f"已删除 userId={user_id} 及其 {EMAIL} 的记录")
    finally:
        await engine.dispose()


async def check() -> None:
    rows = _rows()
    print(f"规则展开 records={len(rows)} seedDigest={digest_of(rows)}")
    engine, factory = session_factory()
    try:
        async with factory() as db:
            user = await db.scalar(select(User).where(User.email == EMAIL))
            if user is None:
                print("库内没有评估用户，先执行 seed")
                return
            print(await _stats(db, user.id))
    finally:
        await engine.dispose()


def main() -> None:
    parser = argparse.ArgumentParser(description="为 text-to-SQL 评估种确定性数据")
    parser.add_argument("--cleanup", action="store_true", help="删除评估用户与其记录")
    parser.add_argument("--check", action="store_true", help="只打印规则与库内统计，不写库")
    args = parser.parse_args()
    if args.cleanup:
        asyncio.run(cleanup())
    elif args.check:
        asyncio.run(check())
    else:
        asyncio.run(seed())


if __name__ == "__main__":
    main()
