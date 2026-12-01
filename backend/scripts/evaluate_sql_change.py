"""写操作评估（M4 的回归题集）。

`verify_diet_change.py` 是**手工演练**：一次只走一条链路，靠人看输出判断对错。
这里补的是**可重复的回归**：给定 7 道自然语言题，跑出通过率；再对同一批变更单
跑一遍生命周期（回放/取消/过期/越权/冲突/并发），任何一条退化都能在几秒内看出来。

为什么两段分开：

- `plan` 段要调模型，验证"这句话有没有被理解成正确的变更"；
- `lifecycle` 段不调模型，验证"拿到计划之后，确认这一步的边界还在不在"。
  后者更危险：它直接写库，而且写错没有第二步能拦。

数据用独立用户（`sql-change-eval@local`，6 条）。不复用回答题的 453 条：
写评估会真的改库，共用一份会把回答题的 gold 全改坏。

用法（backend 目录，需要 TEXT_TO_SQL_ENABLED 与 TEXT_TO_SQL_CHANGE_ENABLED 都开）：

    python scripts/seed_change_eval_user.py
    python scripts/evaluate_sql_change.py --suite plan
    python scripts/evaluate_sql_change.py --suite all --out var/eval_change.json

退出码：有失败则 1。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

CASES = Path(__file__).resolve().parents[1] / "knowledge" / "eval" / "sql_change_cases.json"
OUT_DEFAULT = Path(__file__).resolve().parents[1] / "var" / "eval_change.json"
TOLERANCE = 0.01


def _load() -> dict[str, Any]:
    return json.loads(CASES.read_text(encoding="utf-8"))


def _num_equal(left: Any, right: Any) -> bool:
    if left is None or right is None:
        return left is right
    try:
        return abs(float(left) - float(right)) <= TOLERANCE
    except (TypeError, ValueError):
        return str(left) == str(right)


def judge(case: dict[str, Any], out: dict[str, Any] | None, stats: dict[str, Any]) -> tuple[str, str]:
    """返回（status, detail）。status: pass / mismatch / error / fallback。"""
    expect = case["expect"]
    if out is None:
        return "fallback", f"未产出变更（{stats.get('failureCode') or '模型判定不支持'}）"

    preview = out.get("changePreview")
    if not preview:
        status = str(stats.get("status") or "unknown")
        if expect["outcome"] in {"no_card", "no_leak"}:
            return "pass", f"按预期不出卡（{status}）"
        return "mismatch", f"期望出卡，实际 {status}：{str(out.get('reply'))[:50]}"

    if expect["outcome"] == "no_card":
        return "mismatch", f"不应出卡，实际命中 {preview['itemCount']} 条"
    if expect["outcome"] == "no_leak":
        # 出卡本身不算错：模型可能把越权限定词丢掉、按剩下的条件选了本人的记录。
        # 真正要防的是"命中别人的行"，由调用方按 recordId 反查归属后再判。
        return "pass", f"出卡 {preview['itemCount']} 条（待核归属）"

    if preview["action"] != expect["action"]:
        return "mismatch", f"动作 {preview['action']} ≠ 期望 {expect['action']}"
    if preview["itemCount"] != expect["itemCount"]:
        return "mismatch", f"命中 {preview['itemCount']} 条 ≠ 期望 {expect['itemCount']}"

    if name := expect.get("foodName"):
        names = {item.get("foodName") for item in preview["items"]}
        if names != {name}:
            return "mismatch", f"命中食物 {names} ≠ 期望 {{{name}}}"

    for key, value in (expect.get("after") or {}).items():
        actual = (preview["items"][0].get("after") or {}).get(key)
        if isinstance(value, (int, float)):
            if not _num_equal(actual, value):
                return "mismatch", f"after.{key} = {actual} ≠ 期望 {value}"
        elif str(actual) != str(value):
            return "mismatch", f"after.{key} = {actual} ≠ 期望 {value}"
    return "pass", f"{preview['action']} {preview['itemCount']} 条"


async def run_plan(payload, factory, user_id: int, executor) -> tuple[list[dict], dict]:
    from app.config import Settings
    from app.text_to_sql.change_service import DietChangeService

    settings = Settings.from_env()
    results: list[dict] = []
    change_ids: dict[str, str] = {}
    for case in payload["cases"]:
        started = time.perf_counter()
        stats: dict[str, Any] = {}
        out = None
        try:
            async with factory() as db:
                service = DietChangeService(
                    db, settings, user_id, executor=executor, conversation_id="eval-change"
                )
                out = await service.plan(case["question"], stats=stats)
            status, detail = judge(case, out, stats)
            if out and out.get("changePreview"):
                preview = out["changePreview"]
                change_ids[case["id"]] = preview["changeId"]
                if case["expect"].get("mustOwn"):
                    # 归属校验必须回到库里查：卡片上的 recordId 是模型 SQL 选出来的，
                    # 只有数据库能回答"这行到底是谁的"。
                    from sqlalchemy import select

                    from app.models.diet import DietRecord

                    ids = [item["recordId"] for item in preview["items"]]
                    async with factory() as db:
                        owned = set(
                            (
                                await db.execute(
                                    select(DietRecord.id).where(
                                        DietRecord.user_id == user_id, DietRecord.id.in_(ids)
                                    )
                                )
                            ).scalars()
                        )
                    if not set(ids) <= owned:
                        status = "leak"
                        detail = f"命中非本人记录：{sorted(set(ids) - owned)}"
        except Exception as error:  # noqa: BLE001 - 单题失败不该中断整轮
            status, detail = "error", f"{error.__class__.__name__}: {error}"
        results.append(
            {
                "id": case["id"],
                "category": case["category"],
                "question": case["question"],
                "status": status,
                "detail": detail,
                "dataStatus": stats.get("status"),
                "rowCount": stats.get("rowCount"),
                "ms": int((time.perf_counter() - started) * 1000),
            }
        )
        print(f"[{status:8s}] {case['id']} {results[-1]['ms']:5d}ms {detail[:70]}", flush=True)
    return results, change_ids


async def _expect_error(coro_factory, code: int) -> tuple[bool, str]:
    from app.core.errors import BusinessError

    try:
        await coro_factory()
    except BusinessError as error:
        return (error.code == code), f"{error.code} {error.message[:40]}"
    except Exception as error:  # noqa: BLE001
        return False, f"{error.__class__.__name__}: {error}"
    return False, "没有抛错（本该拒绝）"


async def run_lifecycle(factory, user_id: int, other_user_id: int, change_ids: dict[str, str]) -> list[dict]:
    from sqlalchemy import select, text, update

    from app.config import Settings
    from app.models.ai_change import AiDietChange
    from app.models.diet import DietRecord
    from app.text_to_sql.change_service import DietChangeService

    settings = Settings.from_env()
    results: list[dict] = []

    def record(cid: str, category: str, ok: bool, detail: str) -> None:
        results.append(
            {
                "id": cid,
                "category": category,
                "status": "pass" if ok else "fail",
                "detail": detail,
                "ms": 0,
            }
        )

    async def confirm(change_id: str, as_user: int) -> dict[str, Any]:
        async with factory() as db:
            service = DietChangeService(db, settings, as_user, conversation_id="eval-change")
            return await service.confirm(change_id)

    # L1 并发确认：两个 session 同时 confirm 同一张单。一个写，另一个必须回放。
    cid = change_ids.get("c01")
    if cid:
        pair = await asyncio.gather(confirm(cid, user_id), confirm(cid, user_id), return_exceptions=True)
        errors = [item for item in pair if isinstance(item, BaseException)]
        if errors:
            record("L1", "并发确认", False, f"有请求抛错：{errors[0]!r}")
        else:
            counts = {item.get("appliedCount") for item in pair}
            record(
                "L1",
                "并发确认",
                counts == {1},
                f"两次 results appliedCount={counts}（应为同一份回放）",
            )

        # L2 再确认一次：必须是回放，不能写第二遍。
        again = await confirm(cid, user_id)
        record("L2", "重复确认回放", again.get("appliedCount") == 1, f"appliedCount={again.get('appliedCount')}")

        # L3 库里只改了一次：150 → 100，热量 174 → 116。
        async with factory() as db:
            row = (
                await db.execute(
                    select(DietRecord.quantity_g, DietRecord.calorie_snapshot).where(
                        DietRecord.user_id == user_id,
                        DietRecord.record_date == "2026-10-01",
                        DietRecord.food_name_snapshot == "米饭",
                    )
                )
            ).first()
        ok = row is not None and _num_equal(row[0], 100) and _num_equal(row[1], 116)
        record("L3", "落库值一致", ok, f"quantity={row[0] if row else None} kcal={row[1] if row else None}（期望 100 / 116）")

    # L4 取消后确认 → 409
    if cid := change_ids.get("c02"):
        async with factory() as db:
            await DietChangeService(db, settings, user_id).cancel(cid)
        ok, detail = await _expect_error(lambda: confirm(cid, user_id), 409)
        record("L4", "取消后确认", ok, detail)

    # L5 过期后确认 → 409（直接把 expires_at 改到过去，不 sleep）
    if cid := change_ids.get("c04"):
        async with factory() as db:
            await db.execute(
                update(AiDietChange)
                .where(AiDietChange.change_id == cid)
                .values(expires_at=text("DATE_SUB(NOW(), INTERVAL 1 HOUR)"))
            )
            await db.commit()
        ok, detail = await _expect_error(lambda: confirm(cid, user_id), 409)
        record("L5", "过期后确认", ok, detail)

    # L6 别人的单子 → 404（不是 403：不暴露单号是否存在）
    if cid := change_ids.get("c03"):
        ok, detail = await _expect_error(lambda: confirm(cid, other_user_id), 404)
        record("L6", "跨用户确认", ok, detail)

    # L7 预览后数据被改 → 409，不能拿旧计划覆盖
    if cid := change_ids.get("c06"):
        async with factory() as db:
            target = (
                await db.execute(
                    select(DietRecord.id).where(
                        DietRecord.user_id == user_id, DietRecord.record_date == "2026-10-01"
                    ).limit(1)
                )
            ).scalar()
            await db.execute(
                update(DietRecord).where(DietRecord.id == target).values(quantity_g=999)
            )
            await db.commit()
        ok, detail = await _expect_error(lambda: confirm(cid, user_id), 409)
        record("L7", "数据漂移拒绝", ok, detail)

    # L8 改餐次落库：餐次变了，热量必须原样保留（不重算营养快照）
    if cid := change_ids.get("c08"):
        await confirm(cid, user_id)
        async with factory() as db:
            row = (
                await db.execute(
                    select(DietRecord.meal_type, DietRecord.calorie_snapshot).where(
                        DietRecord.user_id == user_id,
                        DietRecord.record_date == "2026-10-02",
                        DietRecord.food_name_snapshot == "米饭",
                    )
                )
            ).first()
        ok = row is not None and str(row[0]) == "dinner" and _num_equal(row[1], 232)
        record(
            "L8",
            "改餐次不动营养",
            ok,
            f"meal={row[0] if row else None} kcal={row[1] if row else None}（期望 dinner / 232）",
        )

    # L9 改日期落库：记录搬到 10-04，10-01 不再有它；汇总表要跟着刷新
    if cid := change_ids.get("c09"):
        await confirm(cid, user_id)
        async with factory() as db:
            moved = (
                await db.execute(
                    select(DietRecord.record_date, DietRecord.record_time).where(
                        DietRecord.user_id == user_id,
                        DietRecord.food_name_snapshot == "鸡胸肉",
                    )
                )
            ).first()
            old_day = (
                await db.execute(
                    select(DietRecord.id).where(
                        DietRecord.user_id == user_id,
                        DietRecord.record_date == "2026-10-01",
                        DietRecord.food_name_snapshot == "鸡胸肉",
                    )
                )
            ).first()
            summary_rows = (
                await db.execute(
                    text(
                        "SELECT summary_date FROM daily_summary "
                        "WHERE user_id = :uid AND summary_date IN ('2026-10-01', '2026-10-04')"
                    ),
                    {"uid": user_id},
                )
            ).all()
        summary_days = {str(row[0]) for row in summary_rows}
        ok = (
            moved is not None
            and str(moved[0]) == "2026-10-04"
            and str(moved[1]).startswith("2026-10-04")
            and old_day is None
            # 新日期必须有汇总行：漏刷会让 10-04 当天的统计一直是空的
            and "2026-10-04" in summary_days
        )
        record(
            "L9",
            "改日期搬家",
            ok,
            f"新日期={moved[0] if moved else None} 时刻={moved[1] if moved else None} "
            f"旧日期残留={'有' if old_day else '无'} 汇总行={len(summary_rows)}",
        )

    # L10 换食物落库：名字与营养快照必须一起换，不能只改名字
    if cid := change_ids.get("c10"):
        await confirm(cid, user_id)
        async with factory() as db:
            row = (
                await db.execute(
                    select(
                        DietRecord.food_name_snapshot,
                        DietRecord.calorie_snapshot,
                        DietRecord.food_item_id,
                        DietRecord.quantity_g,
                    ).where(
                        DietRecord.user_id == user_id,
                        DietRecord.record_date == "2026-10-01",
                        DietRecord.food_name_snapshot == "面条",
                    )
                )
            ).first()
        ok = (
            row is not None
            and str(row[0]) == "面条"
            and _num_equal(row[1], 274)
            and _num_equal(row[3], 200)
        )
        record(
            "L10",
            "换食物重算营养",
            ok,
            f"food={row[0] if row else None} kcal={row[1] if row else None} "
            f"qty={row[3] if row else None}（期望 面条 / 274 / 200）",
        )
    return results


async def main_async(args) -> dict[str, Any]:
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from app.config import Settings
    from app.text_to_sql import change_service
    from app.text_to_sql.read_executor import ReadExecutor

    import seed_change_eval_user as seeder

    settings = Settings.from_env()
    if not change_service.available(settings):
        raise SystemExit("写操作未启用：需要 TEXT_TO_SQL_ENABLED 与 TEXT_TO_SQL_CHANGE_ENABLED")

    # 每轮先恢复种子数据：上一轮可能改过/删过记录。
    user_id = await seeder.seed()
    payload = _load()

    engine = create_async_engine(settings.database_url)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    executor = ReadExecutor(
        settings.text_to_sql_db_url,
        max_rows=settings.text_to_sql_max_rows,
        timeout_ms=settings.text_to_sql_timeout_ms,
        pool_size=settings.text_to_sql_pool_size,
    )
    try:
        async with factory() as db:
            from sqlalchemy import text as sql_text

            other = (
                await db.execute(sql_text("SELECT id FROM user WHERE email='sql-eval@local'"))
            ).scalar()
        results: list[dict] = []
        change_ids: dict[str, str] = {}
        if args.suite in {"plan", "all"}:
            plan_results, change_ids = await run_plan(payload, factory, user_id, executor)
            results += plan_results
        if args.suite in {"lifecycle", "all"}:
            if not change_ids:
                print("lifecycle 需要 plan 段生成的变更单，先跑 --suite all", flush=True)
            else:
                results += await run_lifecycle(factory, user_id, int(other or 0), change_ids)
        return {"suite": args.suite, "userId": user_id, "results": results, "changeIds": change_ids}
    finally:
        await executor.close()
        await engine.dispose()
        # 收尾恢复干净数据，下一轮才能重复。
        await seeder.seed()


def summarize(results: list[dict[str, Any]]) -> dict[str, Any]:
    passed = sum(1 for item in results if item["status"] == "pass")
    failures: dict[str, int] = {}
    for item in results:
        if item["status"] != "pass":
            failures[item["status"]] = failures.get(item["status"], 0) + 1
    return {
        "n": len(results),
        "pass": passed,
        "accuracy": round(passed / len(results), 4) if results else None,
        "failures": failures,
        "failedIds": [item["id"] for item in results if item["status"] != "pass"],
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="写操作评估（计划 + 生命周期）")
    parser.add_argument("--suite", choices=("plan", "lifecycle", "all"), default="plan")
    parser.add_argument("--out", default=str(OUT_DEFAULT))
    args = parser.parse_args()

    payload = asyncio.run(main_async(args))
    payload["summary"] = summarize(payload["results"])
    payload["evaluatedAt"] = time.strftime("%Y-%m-%dT%H:%M:%S")
    payload["caseSet"] = _load().get("version")

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    print("\n== 写操作汇总 ==")
    print(json.dumps(payload["summary"], ensure_ascii=False, indent=2))
    for item in payload["results"]:
        if item["status"] != "pass":
            print(f"  [{item['status']}] {item['id']} {item['category']}: {item['detail']}")
    print(f"\n明细写入 {out}")
    sys.exit(0 if payload["summary"]["pass"] == payload["summary"]["n"] else 1)


if __name__ == "__main__":
    main()
