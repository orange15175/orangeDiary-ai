"""为写操作评估种一份**小而确定**的饮食数据（专用用户，不碰回答题的 453 条基线）。

为什么不复用 `sql-eval@local`：回答题依赖那份数据的每一条记录（gold 现算），
写操作会真的改库、删行。混用一个用户，跑一次写评估就把基准数据改坏了，
下一次回答案题的 gold 全部对不上。所以单开一个用户，6 条记录，改坏了重种即可。

数据刻意做成"能验证等比缩放"的：米饭 150g / 174 kcal，改成 100g 应得 116 kcal
（174 × 2/3），不是查食物库重算的 116.0 之外的数。三条日期覆盖：
- 10-01 三餐齐全（测批量删除 3 条）；
- 10-02 两餐（测改餐次，改完同一天变两餐同名）；
- 10-03 只有早餐（测删除单条）；
- 10-05 没有记录（测"查不到目标"）。

用法（backend 目录）：

    python scripts/seed_change_eval_user.py            # 建用户 + 种数据（幂等）
    python scripts/seed_change_eval_user.py --cleanup  # 删用户、记录与变更单
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from datetime import date, datetime
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import delete, select  # noqa: E402
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine  # noqa: E402

from app.config import Settings  # noqa: E402
from app.models.ai_change import AiDietChange  # noqa: E402
from app.models.diet import DietRecord  # noqa: E402
from app.models.food import FoodItem  # noqa: E402
from app.models.user import User  # noqa: E402

EMAIL = "sql-change-eval@local"
_CENT = Decimal("0.01")

# (日期, 餐次, 食物, 克数, 时间)
ROWS: tuple[tuple[date, str, str, Decimal, str], ...] = (
    (date(2026, 10, 1), "breakfast", "米饭", Decimal("150"), "08:10"),
    (date(2026, 10, 1), "lunch", "鸡胸肉", Decimal("100"), "12:10"),
    (date(2026, 10, 1), "dinner", "黄瓜", Decimal("200"), "18:30"),
    (date(2026, 10, 2), "breakfast", "鸡蛋", Decimal("50"), "08:00"),
    (date(2026, 10, 2), "lunch", "米饭", Decimal("200"), "12:20"),
    (date(2026, 10, 3), "breakfast", "面包", Decimal("100"), "08:15"),
)


def _settings() -> Settings:
    return Settings.from_env()


async def _user_id(db) -> int:
    user = await db.scalar(select(User).where(User.email == EMAIL))
    if user is None:
        user = User(email=EMAIL, nickname="写操作评估用户", status="active", role="user")
        db.add(user)
        await db.commit()
    return int(user.id)


async def seed() -> int:
    engine = create_async_engine(_settings().database_url)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with factory() as db:
            user_id = await _user_id(db)
            await db.execute(delete(AiDietChange).where(AiDietChange.user_id == user_id))
            await db.execute(delete(DietRecord).where(DietRecord.user_id == user_id))
            await db.commit()

            names = {row[2] for row in ROWS}
            found = {
                food.name: food
                for food in (await db.scalars(select(FoodItem).where(FoodItem.name.in_(names)))).all()
            }
            missing = names - found.keys()
            if missing:
                raise SystemExit(f"食物库缺少 {sorted(missing)}，先导入基础食物")

            for day, meal, food_name, quantity, clock in ROWS:
                food = found[food_name]
                ratio = quantity / Decimal("100")
                db.add(
                    DietRecord(
                        user_id=user_id,
                        food_item_id=food.id,
                        meal_type=meal,
                        food_name_snapshot=food.name,
                        quantity_g=quantity,
                        calorie_snapshot=(Decimal(food.calorie_per_100g) * ratio).quantize(
                            _CENT, rounding=ROUND_HALF_UP
                        ),
                        protein_snapshot=(
                            None
                            if food.protein_per_100g is None
                            else (Decimal(food.protein_per_100g) * ratio).quantize(
                                _CENT, rounding=ROUND_HALF_UP
                            )
                        ),
                        fat_snapshot=(
                            None
                            if food.fat_per_100g is None
                            else (Decimal(food.fat_per_100g) * ratio).quantize(
                                _CENT, rounding=ROUND_HALF_UP
                            )
                        ),
                        carb_snapshot=(
                            None
                            if food.carb_per_100g is None
                            else (Decimal(food.carb_per_100g) * ratio).quantize(
                                _CENT, rounding=ROUND_HALF_UP
                            )
                        ),
                        record_time=datetime.fromisoformat(f"{day.isoformat()}T{clock}:00"),
                        record_date=day,
                    )
                )
            await db.commit()
            print(f"写评估用户 userId={user_id} records={len(ROWS)} email={EMAIL}")
            return user_id
    finally:
        await engine.dispose()


async def cleanup() -> None:
    engine = create_async_engine(_settings().database_url)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with factory() as db:
            user = await db.scalar(select(User).where(User.email == EMAIL))
            if user is None:
                print("写评估用户不存在，无需清理")
                return
            uid = int(user.id)
            await db.execute(delete(AiDietChange).where(AiDietChange.user_id == uid))
            await db.execute(delete(DietRecord).where(DietRecord.user_id == uid))
            await db.delete(user)
            await db.commit()
            print(f"已清理 userId={uid}")
    finally:
        await engine.dispose()


def main() -> None:
    parser = argparse.ArgumentParser(description="写操作评估的种子数据")
    parser.add_argument("--cleanup", action="store_true")
    args = parser.parse_args()
    asyncio.run(cleanup() if args.cleanup else seed())


if __name__ == "__main__":
    main()
