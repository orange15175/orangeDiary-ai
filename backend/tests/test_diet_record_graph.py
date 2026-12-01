"""饮食记录图的节点测试（单进程内存 saver）。

这里验证的是分支与槽位合并，不冒充跨进程恢复证据——那部分由
`scripts/verify_langgraph_resume.py` 用真实 SQLite 文件、两个进程证明。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command

from app.workflows.diet_record.graph import RECURSION_LIMIT, build_graph
from app.workflows.diet_record.nodes import DietDeps
from app.workflows.diet_record.state import initial_state

TZ = timezone(timedelta(hours=8))
FIXED = datetime(2026, 11, 20, 12, 30, 0, tzinfo=TZ)

EGG = {
    "id": 101,
    "name": "鸡蛋",
    "caloriePer100g": 144,
    "proteinPer100g": 13.3,
    "fatPer100g": 8.8,
    "carbPer100g": 2.8,
}
TOFU_A = {"id": 201, "name": "豆腐", "caloriePer100g": 82}
TOFU_B = {"id": 202, "name": "北豆腐", "caloriePer100g": 98}
NOODLE = {"id": 301, "name": "螺蛳粉", "caloriePer100g": 120}

FOODS: dict[str, list[dict[str, Any]]] = {
    "鸡蛋": [EGG],
    "豆腐": [TOFU_A, TOFU_B],
    "螺蛳粉": [NOODLE],
}


def make_deps(save_calls: list[dict[str, Any]]) -> DietDeps:
    async def lookup(name: str) -> dict[str, Any]:
        candidates = FOODS.get(name) or []
        if not candidates:
            return {"matchType": "NOT_FOUND", "candidates": []}
        return {
            "matchType": "EXACT" if len(candidates) == 1 else "AMBIGUOUS",
            "candidates": candidates,
        }

    async def grams_for_serving(name: str, quantity: float, unit: str) -> int | None:
        if name == "鸡蛋" and unit == "个":
            return int(quantity * 50)
        return None

    async def save_record(state: dict[str, Any], preview: dict[str, Any]) -> dict[str, Any]:
        save_calls.append(preview)
        return {"id": 9001, "quantityG": preview.get("quantityG")}

    return DietDeps(
        lookup_food=lookup,
        grams_for_serving=grams_for_serving,
        save_record=save_record,
        clock=lambda: FIXED,
    )


def config(thread_id: str) -> dict[str, Any]:
    return {
        "configurable": {"thread_id": thread_id},
        "recursion_limit": RECURSION_LIMIT,
    }


async def start(graph, thread_id: str, **state):
    cfg = config(thread_id)
    await graph.ainvoke(initial_state(task_id=thread_id, user_id=7, **state), cfg)
    return cfg


@pytest.mark.asyncio
async def test_ask_weight_then_confirm_saves_once():
    """没有份量映射时必须追问克数，补参后同一 task 出预览，确认才写。"""
    saves: list[dict] = []
    graph = build_graph(make_deps(saves)).compile(checkpointer=InMemorySaver())

    cfg = await start(graph, "t-weight", food_name="螺蛳粉", quantity=1, unit="碗")
    snapshot = await graph.aget_state(cfg)
    assert snapshot.next == ("ask_missing",)
    assert snapshot.values["missing_slots"] == ["amount_g"]
    # 追问时不能把"一碗"当成 1 克。
    assert snapshot.values.get("quantity_g") is None

    await graph.ainvoke(Command(resume="100克"), cfg)
    snapshot = await graph.aget_state(cfg)
    assert snapshot.next == ("wait_confirm",)
    assert snapshot.values["quantity_g"] == 100
    assert snapshot.values["food_item_id"] == 301
    preview = snapshot.values["preview"]
    assert preview["quantityG"] == 100
    assert preview["mealType"] == "lunch"
    assert preview["recordDate"] == "2026-11-20"
    assert preview["recordTime"] == "2026-11-20T12:30:00"
    assert preview["nutrients"]["calorie"] == 120.0
    assert preview["version"] == 1

    await graph.ainvoke(Command(resume={"action": "confirm", "previewVersion": 1}), cfg)
    snapshot = await graph.aget_state(cfg)
    assert snapshot.values["status"] == "COMPLETED"
    assert snapshot.values["record_id"] == 9001
    assert len(saves) == 1


@pytest.mark.asyncio
async def test_serving_mapping_skips_weight_question():
    """食物库有"个→克"映射时直接换算，不让用户白答一次克数。"""
    saves: list[dict] = []
    graph = build_graph(make_deps(saves)).compile(checkpointer=InMemorySaver())

    cfg = await start(graph, "t-eggs", food_name="鸡蛋", quantity=2, unit="个", meal_type="breakfast")
    snapshot = await graph.aget_state(cfg)
    assert snapshot.next == ("wait_confirm",)
    assert snapshot.values["quantity_g"] == 100
    assert snapshot.values["preview"]["quantityG"] == 100
    assert snapshot.values["preview"]["mealType"] == "breakfast"


@pytest.mark.asyncio
async def test_ambiguous_food_waits_for_selection():
    saves: list[dict] = []
    graph = build_graph(make_deps(saves)).compile(checkpointer=InMemorySaver())

    cfg = await start(graph, "t-choose", food_name="豆腐", quantity_g=150)
    snapshot = await graph.aget_state(cfg)
    assert snapshot.next == ("choose_food",)
    assert [item["id"] for item in snapshot.values["food_candidates"]] == [201, 202]

    # 不在候选集合里的 ID 不能选中。
    await graph.ainvoke(Command(resume={"action": "select_food", "foodItemId": 999}), cfg)
    snapshot = await graph.aget_state(cfg)
    assert snapshot.values["error"]["code"] == "CANDIDATE_INVALID"

    await graph.ainvoke(Command(resume={"action": "select_food", "foodItemId": 202}), cfg)
    snapshot = await graph.aget_state(cfg)
    assert snapshot.next == ("wait_confirm",)
    assert snapshot.values["food_item_id"] == 202
    assert snapshot.values["preview"]["foodName"] == "北豆腐"


@pytest.mark.asyncio
async def test_food_not_found_asks_again_without_fake_id():
    saves: list[dict] = []
    graph = build_graph(make_deps(saves)).compile(checkpointer=InMemorySaver())

    cfg = await start(graph, "t-missing", food_name="火星菜", quantity_g=100)
    snapshot = await graph.aget_state(cfg)
    assert snapshot.next == ("ask_missing",)
    assert snapshot.values["food_item_id"] is None
    assert snapshot.values["error"]["code"] == "FOOD_NOT_FOUND"
    # 没找到就清掉菜名重新问，不能编一个 foodItemId。
    assert snapshot.values["food_name"] is None


@pytest.mark.asyncio
async def test_modify_bumps_version_and_stale_confirm_is_rejected():
    saves: list[dict] = []
    graph = build_graph(make_deps(saves)).compile(checkpointer=InMemorySaver())

    cfg = await start(graph, "t-modify", food_name="鸡蛋", quantity_g=100)
    snapshot = await graph.aget_state(cfg)
    first_time = snapshot.values["record_time"]

    await graph.ainvoke(Command(resume={"action": "modify", "fields": {"quantityG": 150}}), cfg)
    snapshot = await graph.aget_state(cfg)
    assert snapshot.values["preview_version"] == 2
    assert snapshot.values["preview"]["quantityG"] == 150
    # 日期与时间在首次预览时冻结，改重量不能把补记的昨天变成今天。
    assert snapshot.values["record_time"] == first_time

    # 用旧版本号确认：必须被拒，且不写库。
    await graph.ainvoke(Command(resume={"action": "confirm", "previewVersion": 1}), cfg)
    snapshot = await graph.aget_state(cfg)
    assert snapshot.values["decision"] == "confirm_stale"
    assert snapshot.values["error"]["code"] == "PREVIEW_STALE"
    assert saves == []


@pytest.mark.asyncio
async def test_cancel_does_not_save():
    saves: list[dict] = []
    graph = build_graph(make_deps(saves)).compile(checkpointer=InMemorySaver())

    cfg = await start(graph, "t-cancel", food_name="鸡蛋", quantity_g=100)
    await graph.ainvoke(Command(resume={"action": "cancel"}), cfg)
    snapshot = await graph.aget_state(cfg)
    assert snapshot.values["status"] == "CANCELLED"
    assert saves == []


@pytest.mark.asyncio
async def test_waiting_weight_rejects_confirm_command():
    """等待重量时收到 confirm 不能当成补参，也不能推进图。"""
    saves: list[dict] = []
    graph = build_graph(make_deps(saves)).compile(checkpointer=InMemorySaver())

    cfg = await start(graph, "t-mismatch", food_name="螺蛳粉", quantity=1, unit="碗")
    await graph.ainvoke(Command(resume={"action": "confirm"}), cfg)
    snapshot = await graph.aget_state(cfg)
    assert snapshot.values["error"]["code"] == "COMMAND_MISMATCH"
    assert snapshot.next == ("ask_missing",)
    assert snapshot.values.get("quantity_g") is None


@pytest.mark.asyncio
async def test_supplement_can_fill_food_and_amount_together():
    saves: list[dict] = []
    graph = build_graph(make_deps(saves)).compile(checkpointer=InMemorySaver())

    cfg = await start(graph, "t-fill", description="吃了点东西")
    snapshot = await graph.aget_state(cfg)
    assert snapshot.next == ("ask_missing",)

    await graph.ainvoke(Command(resume="鸡蛋 100克"), cfg)
    snapshot = await graph.aget_state(cfg)
    assert snapshot.next == ("wait_confirm",)
    assert snapshot.values["food_name"] == "鸡蛋"
    assert snapshot.values["preview"]["quantityG"] == 100


@pytest.mark.asyncio
async def test_volume_unit_is_not_converted_by_guess():
    """毫升是体积，没有密度映射就不换算，继续追问克数。"""
    saves: list[dict] = []
    graph = build_graph(make_deps(saves)).compile(checkpointer=InMemorySaver())

    cfg = await start(graph, "t-ml", food_name="螺蛳粉", quantity=200, unit="毫升")
    snapshot = await graph.aget_state(cfg)
    assert snapshot.next == ("ask_missing",)
    assert snapshot.values["missing_slots"] == ["amount_g"]
    assert snapshot.values.get("quantity_g") is None


@pytest.mark.asyncio
async def test_save_failure_keeps_task_not_completed():
    """保存抛错时任务不能标记完成，否则前端会以为已写入。"""
    saves: list[dict] = []

    async def failing_save(state: dict[str, Any], preview: dict[str, Any]) -> dict[str, Any]:
        raise RuntimeError("db down")

    deps = make_deps(saves)
    deps.save_record = failing_save
    graph = build_graph(deps).compile(checkpointer=InMemorySaver())

    cfg = await start(graph, "t-fail", food_name="鸡蛋", quantity_g=100)
    await graph.ainvoke(Command(resume={"action": "confirm", "previewVersion": 1}), cfg)
    snapshot = await graph.aget_state(cfg)
    assert snapshot.values["status"] == "FAILED"
    assert snapshot.values["error"]["code"] == "SAVE_FAILED"


@pytest.mark.asyncio
async def test_description_carries_meal_type_and_date():
    """描述里写了"中午""昨天"，就不能用当前时钟覆盖：凌晨记中午会落到早餐。"""
    saves: list[dict] = []
    graph = build_graph(make_deps(saves)).compile(checkpointer=InMemorySaver())

    cfg = config("d-desc-meal")
    await graph.ainvoke(
        initial_state(
            task_id="d-desc-meal",
            user_id=1,
            description="昨天中午吃了200克米饭",
            food_name="米饭",
            quantity_g=200,
        ),
        cfg,
    )
    snapshot = await graph.aget_state(cfg)
    assert snapshot.values["meal_type"] == "lunch"
    assert snapshot.values["record_date"] == "2026-11-19"
