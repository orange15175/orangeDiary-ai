"""受控写操作（M4）：变更计划 → 预览 → 用户确认 → 真正落库。

三条不可让的安全边界：

1. **写语句不由模型生成**。模型只给"选哪些行 + 改成什么"，`UPDATE/DELETE` 在
   `confirm` 里按固定模板逐条拼，条件恒为 `id = ? AND user_id = ?`。模型就算写出
   `DELETE FROM diet_record` 也只会被判成"目标查询不是 SELECT"而拒绝。
2. **写入值 = 卡片上显示的值**。确认时不重算、不重新问模型，直接写 `plan_json`
   里已经给用户看过的 after 值；重算等于用户确认 A、系统写 B。
3. **确认前逐条复核 before**。预览到确认之间记录可能被别的设备改过，此时拒绝
   并让用户重新生成，不能拿旧计划覆盖新数据。

失败语义与只读分支一致，但要更保守：拿不准就**不生成计划**（返回 None 交回原链路），
已经生成计划但执行不了则明确说明原因，不假装成功。
"""

from __future__ import annotations

import logging
import time
import uuid
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import BusinessError
from app.models.ai_change import (
    ACTION_DELETE,
    ACTION_UPDATE,
    CHANGE_APPLIED,
    CHANGE_CANCELLED,
    CHANGE_EXPIRED,
    CHANGE_PENDING,
    AiDietChange,
)
from app.models.diet import DietRecord
from app.services import health_summary
from app.text_to_sql import catalog, change_plan, generator
from app.text_to_sql.change_plan import build_preview, summarize, validate_target
from app.text_to_sql.generator import PlanError
from app.text_to_sql.read_executor import ExecuteError, QueryResult, ReadExecutor
from app.text_to_sql.service import _executor_for, _ms, _prompt_version, _today
from app.text_to_sql.sql_validator import SqlValidationError
log = logging.getLogger(__name__)

_EXPIRED_MESSAGE = "这张变更预览已经过期（或记录已变化），请重新说一次要改什么。"
_GONE_MESSAGE = "部分记录已经不存在或不属于你，已取消这次变更，请重新确认目标。"


def available(settings) -> bool:
    """写操作要同时满足：查询开关开、变更开关开、只读串在、业务库串在。

    查询开关是前置条件不是形式主义：目标行是用只读账号选的，查询跑不通时
    "改成什么"也无从复核。业务库串必须显式配置，不允许拿只读串去写。
    """
    return bool(
        settings.text_to_sql_enabled
        and settings.text_to_sql_change_enabled
        and settings.text_to_sql_db_url.strip()
        and settings.database_url.strip()
    )


def _now() -> datetime:
    return datetime.now()


@asynccontextmanager
async def write_tx(db: AsyncSession):
    """短事务：结束只读留下的隐式事务，提交或回滚都在这里收口。

    与 `RecordTaskService._write_tx` 同一口径：结束只读事务用 commit 而不是
    rollback——`expire_on_commit=False` 时 rollback 会把 session 里的对象置为过期，
    之后再访问属性就是同步 lazy IO（异步下报 MissingGreenlet）。
    """
    if db.in_transaction():
        await db.commit()
    try:
        yield
        await db.commit()
    except BaseException:
        await db.rollback()
        raise


def _ids_of(result: QueryResult) -> list[int]:
    try:
        index = [name.lower() for name in result.columns].index("id")
    except ValueError:  # 校验器已要求选出 id，走到这里是代码问题
        raise PlanError("bad_target", "目标查询缺少 id 列") from None
    ids: list[int] = []
    for row in result.rows:
        value = row[index]
        if value is None:
            continue
        try:
            record_id = int(value)
        except (TypeError, ValueError):
            raise PlanError("bad_target", "目标查询的 id 不是整数") from None
        if record_id not in ids:
            ids.append(record_id)
    return ids


def _same_number(left: Any, right: Any) -> bool:
    if left is None or right is None:
        return left is right
    return Decimal(str(left)).quantize(Decimal("0.01")) == Decimal(str(right)).quantize(
        Decimal("0.01")
    )


class DietChangeService:
    def __init__(
        self,
        db: AsyncSession,
        settings,
        user_id: int,
        *,
        executor: ReadExecutor | None = None,
        conversation_id: str | None = None,
    ) -> None:
        self._db = db
        self._settings = settings
        self._user_id = int(user_id)
        self._executor = executor
        self._conversation_id = conversation_id

    @staticmethod
    def handles(message: str) -> bool:
        from app.text_to_sql.routing import looks_like_data_change

        return looks_like_data_change(message)

    # ---------------- 计划与预览 ----------------

    async def plan(
        self, question: str, *, stats: dict[str, Any] | None = None
    ) -> dict[str, Any] | None:
        """生成变更预览；`stats` 与查询分支同一契约，用于写追踪表。"""
        if not available(self._settings):
            return None
        started = time.perf_counter()
        info = stats if stats is not None else {}
        info.update(
            {
                "kind": "change",
                "catalogVersion": catalog.CATALOG_VERSION,
                "promptVersion": _prompt_version("data-change"),
            }
        )

        try:
            plan = await generator.generate_change(self._settings, question, today=_today())
            info["generateMs"] = _ms(started)
            query = validate_target(
                plan, max_rows=self._settings.text_to_sql_change_max_rows
            )
        except (PlanError, SqlValidationError) as error:
            code = getattr(error, "code", "invalid")
            detail = getattr(error, "message", "")
            log.info("TEXT_TO_SQL_CHANGE_SKIP code=%s detail=%s", code, detail)
            info.update(
                {
                    "status": "unsupported" if code == "unsupported" else "invalid",
                    "failureCode": f"plan:{code}",
                }
            )
            if code == "unsupported" and detail:
                # 已经确定是"改/删"的句子，只是做不到：如实说清限度比退回通用聊天有用。
                # 不返回卡片，也不写变更单——没有任何东西可以被确认。
                return {"reply": detail, "changePreview": None}
            return None
        except Exception as error:  # noqa: BLE001 - 模型层失败按"不是变更"处理
            log.info("TEXT_TO_SQL_CHANGE_SKIP code=model detail=%s", error.__class__.__name__)
            info.update({"status": "failed", "failureCode": f"model:{error.__class__.__name__}"})
            return None

        executor = self._executor or await _executor_for(self._settings)
        info["tables"] = ",".join(query.tables)

        # 换食物要先在食物库里找到目标：查不到就不出卡。
        # 不做模糊匹配——"牛肉"到底是牛腱还是牛腩，猜错等于替用户改成了别的东西。
        food = None
        if "food_name" in plan.changes:
            food = await self._resolve_food(executor, plan.changes["food_name"])
            if food is None:
                info.update({"status": "unsupported", "failureCode": "unknown_food"})
                return {
                    "reply": (
                        f"食物库里没有找到「{plan.changes['food_name']}」。"
                        "可以换成食物库里的标准名称再说一次。"
                    ),
                    "changePreview": None,
                }

        exec_started = time.perf_counter()
        try:
            result = await executor.run(query, self._user_id)
        except ExecuteError as error:
            log.warning("TEXT_TO_SQL_CHANGE_TARGET_FAIL code=%s", error.code)
            info.update(
                {"status": "failed", "failureCode": f"exec:{error.code}", "executeMs": _ms(exec_started)}
            )
            return {
                "reply": "这次没查到要改的记录（查询超时），请稍后再试或缩小范围。",
                "changePreview": None,
            }
        info["executeMs"] = _ms(exec_started)

        ids = _ids_of(result)
        if not ids:
            info.update({"status": "empty", "rowCount": 0})
            return {
                "reply": "没有找到符合条件的记录，所以没有生成变更。可以说得更具体一点，比如日期和餐次。",
                "changePreview": None,
            }
        limit = int(self._settings.text_to_sql_change_max_rows)
        if len(ids) > limit:
            info.update({"status": "rejected", "failureCode": "too_many_rows", "rowCount": len(ids)})
            return {
                "reply": (
                    f"匹配到 {len(ids)} 条记录，超过单次可变更的 {limit} 条上限。"
                    "请说得更具体一些（例如指定日期、餐次或食物名）。"
                ),
                "changePreview": None,
            }

        records = await self._load_records(ids)
        if len(records) != len(ids):
            # 跨用户/已删除：宁可不出卡，也不允许"少改几条"这种模糊结果。
            log.warning(
                "TEXT_TO_SQL_CHANGE_SCOPE ids=%s visible=%s userId=%s",
                len(ids),
                len(records),
                self._user_id,
            )
            info.update({"status": "rejected", "failureCode": "scope_mismatch", "rowCount": len(ids)})
            return {"reply": _GONE_MESSAGE, "changePreview": None}

        change_id = f"dc_{uuid.uuid4().hex[:20]}"
        expires_at = _now() + timedelta(seconds=int(self._settings.text_to_sql_change_ttl_seconds))
        preview = build_preview(records, plan, change_id=change_id, expires_at=expires_at, food=food)

        await self._persist(change_id, plan, preview, expires_at)
        log.info(
            "TEXT_TO_SQL_CHANGE_PLAN changeId=%s action=%s rows=%d catalog=%s",
            change_id,
            plan.action,
            preview["itemCount"],
            catalog.CATALOG_VERSION,
        )
        info.update({"status": "planned", "rowCount": preview["itemCount"]})
        return {
            "reply": summarize(plan, preview),
            "changePreview": preview,
            "dataChange": {
                "changeId": change_id,
                "action": plan.action,
                "catalogVersion": catalog.CATALOG_VERSION,
            },
        }

    async def _resolve_food(self, executor: ReadExecutor, name: str) -> dict[str, Any] | None:
        """按标准名查食物库。走只读校验器，不另开连接。

        同名取第一行：食物库里同名不同 id 的情况存在（不同来源导入），
        选哪一行对营养值影响很小，但必须稳定——所以按 food_id 排序取最小。
        """
        from app.text_to_sql.sql_validator import validate as validate_sql

        query = validate_sql(
            "SELECT food_id, food_name, kcal_per_100g, protein_per_100g, fat_per_100g, carb_per_100g "
            "FROM analytics_food WHERE food_name = :name ORDER BY food_id",
            {"name": name},
            max_rows=1,
        )
        try:
            result = await executor.run(query, self._user_id)
        except ExecuteError as error:
            log.warning("TEXT_TO_SQL_CHANGE_FOOD_LOOKUP_FAIL code=%s", error.code)
            return None
        if not result.rows:
            return None
        return dict(zip(result.columns, result.rows[0]))

    async def _persist(self, change_id, plan, preview, expires_at) -> None:
        async with write_tx(self._db):
            self._db.add(
                AiDietChange(
                    change_id=change_id,
                    user_id=self._user_id,
                    conversation_id=self._conversation_id,
                    action=plan.action,
                    status=CHANGE_PENDING,
                    plan_json={
                        "items": preview["items"],
                        "assumptions": preview["assumptions"],
                        "targetSql": plan.target_sql,
                        "targetParams": plan.target_params,
                        "changes": {key: str(value) for key, value in plan.changes.items()},
                        "catalogVersion": catalog.CATALOG_VERSION,
                    },
                    expires_at=expires_at,
                )
            )

    async def _load_records(self, ids: list[int], *, lock: bool = False) -> list[DietRecord]:
        statement = select(DietRecord).where(
            DietRecord.id.in_(ids), DietRecord.user_id == self._user_id
        )
        if lock:
            statement = statement.with_for_update()
        rows = (await self._db.scalars(statement)).all()
        return sorted(rows, key=lambda row: ids.index(row.id))

    # ---------------- 确认 / 取消 ----------------

    async def confirm(self, change_id: str) -> dict[str, Any]:
        async with write_tx(self._db):
            await health_summary.lock_user(self._db, self._user_id)
            change = await self._lock_change(change_id)

            if change.status == CHANGE_APPLIED:
                # 重复确认（双击、超时重放、刷新后重试）：返回首次结果，不再写一遍。
                log.info("TEXT_TO_SQL_CHANGE_REPLAY changeId=%s", change_id)
                return dict(change.result_json or {})
            if change.status == CHANGE_CANCELLED:
                raise BusinessError(409, "这次变更已经取消了，请重新发起。")
            if change.status == CHANGE_EXPIRED or _now() > change.expires_at:
                # 在同一个事务里置为 EXPIRED，随后抛出；外面会回滚——所以先改后提交。
                change.status = CHANGE_EXPIRED
                await self._db.commit()
                raise BusinessError(409, _EXPIRED_MESSAGE)

            items = list((change.plan_json or {}).get("items") or [])
            ids = [int(item["recordId"]) for item in items]
            records = {record.id: record for record in await self._load_records(ids, lock=True)}
            if len(records) != len(ids):
                raise BusinessError(409, _GONE_MESSAGE)

            for item in items:
                record = records[int(item["recordId"])]
                expected_day = str(item.get("recordDate") or "")
                expected_food = str(item.get("foodName") or "")
                if (
                    not _same_number(record.quantity_g, item.get("quantityG"))
                    or str(record.meal_type) != _meal_type_of(item)
                    or (expected_day and str(record.record_date) != expected_day)
                    or (expected_food and str(record.food_name_snapshot) != expected_food)
                ):
                    raise BusinessError(
                        409, "这条记录在你确认前已经被改过，为避免覆盖，已作废本次变更。"
                    )

            days = {record.record_date for record in records.values()}
            if change.action == ACTION_DELETE:
                for record in records.values():
                    await self._db.delete(record)
            elif change.action == ACTION_UPDATE:
                self._apply_update(items, records)
                # 改日期会让记录落到另一天：新日期的汇总也要刷新，
                # 否则新那天少算、旧那天继续显示已经不在的热量。
                days |= {record.record_date for record in records.values()}
            else:  # 目录/合同变化后的老计划，不猜语义
                raise BusinessError(409, "这张预览的操作类型已不支持，请重新发起。")

            await self._db.flush()
            for day in days:
                await health_summary.refresh(self._db, self._user_id, day)

            result = {
                "changeId": change.change_id,
                "action": change.action,
                "status": CHANGE_APPLIED,
                "appliedCount": len(items),
                "appliedAt": _now().isoformat(timespec="seconds"),
                "items": items,
                "message": (
                    f"已删除 {len(items)} 条记录。"
                    if change.action == ACTION_DELETE
                    else f"已更新 {len(items)} 条记录。"
                ),
            }
            change.status = CHANGE_APPLIED
            change.applied_count = len(items)
            change.applied_at = _now()
            change.result_json = _jsonable(result)
            log.info(
                "TEXT_TO_SQL_CHANGE_APPLIED changeId=%s action=%s rows=%d",
                change_id,
                change.action,
                len(items),
            )
            return result

    @staticmethod
    def _apply_update(items: list[dict[str, Any]], records: dict[int, DietRecord]) -> None:
        for item in items:
            record = records[int(item["recordId"])]
            after = item.get("after") or {}
            if "quantityG" in after and after["quantityG"] is not None:
                record.quantity_g = Decimal(str(after["quantityG"]))
                # 营养值写的是预览里算好的那份，不在确认时重算。
                for column, key in (
                    ("calorie_snapshot", "kcal"),
                    ("protein_snapshot", "proteinG"),
                    ("fat_snapshot", "fatG"),
                    ("carb_snapshot", "carbG"),
                ):
                    if key in after:
                        value = after[key]
                        setattr(
                            record,
                            column,
                            None if value is None else Decimal(str(value)),
                        )
            if after.get("mealType"):
                record.meal_type = str(after["mealType"])
            if after.get("recordDate"):
                new_day = date.fromisoformat(str(after["recordDate"]))
                record.record_date = new_day
                # 时间点保留原来的时刻：用户改的是"哪天"，不是"几点"。
                current = record.record_time
                if current is not None:
                    record.record_time = datetime.combine(new_day, current.time())
            if after.get("foodName"):
                # 换食物是唯一要连同营养快照一起换的字段：旧快照属于上一个食物，
                # 留着就是错的。四个值都用预览里算好的，不在写之前重算。
                record.food_name_snapshot = str(after["foodName"])
                if after.get("foodItemId"):
                    record.food_item_id = int(after["foodItemId"])
                for column, key in (
                    ("calorie_snapshot", "kcal"),
                    ("protein_snapshot", "proteinG"),
                    ("fat_snapshot", "fatG"),
                    ("carb_snapshot", "carbG"),
                ):
                    if key in after:
                        value = after[key]
                        setattr(record, column, None if value is None else Decimal(str(value)))

    async def cancel(self, change_id: str) -> dict[str, Any]:
        async with write_tx(self._db):
            change = await self._lock_change(change_id)
            if change.status == CHANGE_APPLIED:
                raise BusinessError(409, "这次变更已经写入，不能取消。")
            if change.status == CHANGE_PENDING:
                change.status = CHANGE_CANCELLED
            return {"changeId": change.change_id, "status": change.status}

    async def _lock_change(self, change_id: str) -> AiDietChange:
        change = await self._db.scalar(
            select(AiDietChange)
            .where(AiDietChange.change_id == change_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        # 别人的变更单按"不存在"处理，不回 403：不暴露单号是否存在。
        if change is None or change.user_id != self._user_id:
            raise BusinessError(404, "变更不存在")
        return change

    # ---------------- 事务 ----------------


def _meal_type_of(item: dict[str, Any]) -> str:
    """优先用原始值；老计划（只有中文标签）再按标签反查。"""
    key = str(item.get("mealTypeKey") or "")
    if key:
        return key
    label = item.get("mealType") or ""
    for meal_key, value in change_plan.MEAL_TYPES.items():
        if value == label:
            return meal_key
    return str(label)


def _jsonable(value: Any) -> Any:
    """JSON 列里不能放 Decimal/datetime；递归转成基础类型。"""
    if isinstance(value, dict):
        return {key: _jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(item) for item in value]
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, datetime):
        return value.isoformat(timespec="seconds")
    return value
