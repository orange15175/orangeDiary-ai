"""运动记录图的节点测试。

只验证分支、槽位合并与写入门槛；跨进程恢复由任务服务的 SQLite 检查点用例
和真实链路验证，不在这里冒充。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command

from app.workflows.exercise_record.graph import RECURSION_LIMIT, build_graph
from app.workflows.exercise_record.nodes import ExerciseDeps
from app.workflows.exercise_record.state import initial_state

TZ = timezone(timedelta(hours=8))
FIXED = datetime(2026, 11, 26, 7, 40, 0, tzinfo=TZ)

RUN = {"id": 11, "name": "跑步", "category": "cardio", "unitType": "minute", "metValue": 8.0}
WALK = {"id": 12, "name": "走路", "category": "cardio", "unitType": "minute", "metValue": 3.5}
ROPE_A = {"id": 21, "name": "跳绳", "category": "cardio", "unitType": "minute", "metValue": 10.0}
ROPE_B = {"id": 22, "name": "跳绳（慢）", "category": "cardio", "unitType": "minute", "metValue": 8.0}

ITEMS: dict[str, list[dict[str, Any]]] = {
    "跑步": [RUN],
    "走路": [WALK],
    "跳绳": [ROPE_A, ROPE_B],
}


def make_deps(save_calls: list[dict[str, Any]]) -> ExerciseDeps:
    async def lookup(name: str) -> list[dict[str, Any]]:
        return ITEMS.get(name) or []

    async def save_record(state: dict[str, Any], preview: dict[str, Any]) -> dict[str, Any]:
        save_calls.append(preview)
        return {"id": 7001, "durationMin": preview.get("durationMin")}

    return ExerciseDeps(lookup_exercise=lookup, save_record=save_record, clock=lambda: FIXED)


def config(thread_id: str) -> dict[str, Any]:
    return {"configurable": {"thread_id": thread_id}, "recursion_limit": RECURSION_LIMIT}


async def start(graph, thread_id: str, **state):
    cfg = config(thread_id)
    await graph.ainvoke(initial_state(task_id=thread_id, user_id=9, **state), cfg)
    return cfg


@pytest.mark.asyncio
async def test_ask_duration_then_confirm_saves_once():
    saves: list[dict] = []
    graph = build_graph(make_deps(saves)).compile(checkpointer=InMemorySaver())

    cfg = await start(graph, "e-duration", exercise_name="跑步")
    snapshot = await graph.aget_state(cfg)
    assert snapshot.next == ("ask_missing",)
    assert snapshot.values["missing_slots"] == ["duration_min"]

    await graph.ainvoke(Command(resume="半小时"), cfg)
    snapshot = await graph.aget_state(cfg)
    assert snapshot.next == ("wait_confirm",)
    assert snapshot.values["duration_min"] == 30
    assert snapshot.values["preview"]["exerciseName"] == "跑步"
    assert snapshot.values["preview"]["recordTime"] == "2026-11-26T07:40:00"

    await graph.ainvoke(Command(resume={"action": "confirm", "previewVersion": 1}), cfg)
    snapshot = await graph.aget_state(cfg)
    assert snapshot.values["status"] == "COMPLETED"
    assert snapshot.values["record_id"] == 7001
    assert len(saves) == 1


@pytest.mark.asyncio
async def test_single_sentence_fills_name_and_duration():
    saves: list[dict] = []
    graph = build_graph(make_deps(saves)).compile(checkpointer=InMemorySaver())

    cfg = await start(graph, "e-one-shot", description="跑了30分钟")
    snapshot = await graph.aget_state(cfg)
    assert snapshot.next == ("ask_missing",)

    # 一句话里同时给项目和时长：不能被拆成两次追问。
    await graph.ainvoke(Command(resume="跑步 30分钟"), cfg)
    snapshot = await graph.aget_state(cfg)
    assert snapshot.next == ("wait_confirm",)
    assert snapshot.values["exercise_name"] == "跑步"
    assert snapshot.values["preview"]["durationMin"] == 30


@pytest.mark.asyncio
async def test_chinese_duration_and_distance():
    saves: list[dict] = []
    graph = build_graph(make_deps(saves)).compile(checkpointer=InMemorySaver())

    cfg = await start(graph, "e-cn", exercise_name="走路")
    await graph.ainvoke(Command(resume="一个半小时，5公里"), cfg)
    snapshot = await graph.aget_state(cfg)
    assert snapshot.values["duration_min"] == 90
    assert snapshot.values["distance_km"] == 5.0
    assert snapshot.values["preview"]["distanceKm"] == 5.0


@pytest.mark.asyncio
async def test_ambiguous_item_waits_for_selection():
    saves: list[dict] = []
    graph = build_graph(make_deps(saves)).compile(checkpointer=InMemorySaver())

    cfg = await start(graph, "e-choose", exercise_name="跳绳", duration_min=20)
    snapshot = await graph.aget_state(cfg)
    assert snapshot.next == ("choose_item",)
    assert [item["id"] for item in snapshot.values["exercise_candidates"]] == [21, 22]

    await graph.ainvoke(Command(resume={"action": "select_exercise", "exerciseItemId": 999}), cfg)
    snapshot = await graph.aget_state(cfg)
    assert snapshot.values["error"]["code"] == "CANDIDATE_INVALID"

    await graph.ainvoke(Command(resume={"action": "select_exercise", "exerciseItemId": 22}), cfg)
    snapshot = await graph.aget_state(cfg)
    assert snapshot.next == ("wait_confirm",)
    assert snapshot.values["preview"]["exerciseName"] == "跳绳（慢）"


@pytest.mark.asyncio
async def test_item_not_found_asks_without_fake_id():
    saves: list[dict] = []
    graph = build_graph(make_deps(saves)).compile(checkpointer=InMemorySaver())

    cfg = await start(graph, "e-missing", exercise_name="火星漫步", duration_min=10)
    snapshot = await graph.aget_state(cfg)
    assert snapshot.next == ("ask_missing",)
    assert snapshot.values["exercise_item_id"] is None
    assert snapshot.values["error"]["code"] == "EXERCISE_NOT_FOUND"
    assert snapshot.values["exercise_name"] is None


@pytest.mark.asyncio
async def test_modify_bumps_version_and_stale_confirm_rejected():
    saves: list[dict] = []
    graph = build_graph(make_deps(saves)).compile(checkpointer=InMemorySaver())

    cfg = await start(graph, "e-modify", exercise_name="跑步", duration_min=30)
    snapshot = await graph.aget_state(cfg)
    first_time = snapshot.values["record_time"]

    await graph.ainvoke(Command(resume={"action": "modify", "fields": {"durationMin": 45}}), cfg)
    snapshot = await graph.aget_state(cfg)
    assert snapshot.values["preview_version"] == 2
    assert snapshot.values["preview"]["durationMin"] == 45
    assert snapshot.values["record_time"] == first_time

    await graph.ainvoke(Command(resume={"action": "confirm", "previewVersion": 1}), cfg)
    snapshot = await graph.aget_state(cfg)
    assert snapshot.values["decision"] == "confirm_stale"
    assert saves == []


@pytest.mark.asyncio
async def test_cancel_and_waiting_mismatch():
    saves: list[dict] = []
    graph = build_graph(make_deps(saves)).compile(checkpointer=InMemorySaver())

    cfg = await start(graph, "e-cancel", exercise_name="跑步", duration_min=30)
    await graph.ainvoke(Command(resume={"action": "cancel"}), cfg)
    snapshot = await graph.aget_state(cfg)
    assert snapshot.values["status"] == "CANCELLED"
    assert saves == []

    cfg = await start(graph, "e-mismatch", exercise_name="跑步")
    await graph.ainvoke(Command(resume={"action": "confirm"}), cfg)
    snapshot = await graph.aget_state(cfg)
    assert snapshot.values["error"]["code"] == "COMMAND_MISMATCH"
    assert snapshot.next == ("ask_missing",)


@pytest.mark.asyncio
async def test_save_failure_keeps_task_not_completed():
    saves: list[dict] = []

    async def failing_save(state: dict[str, Any], preview: dict[str, Any]) -> dict[str, Any]:
        raise RuntimeError("db down")

    deps = make_deps(saves)
    deps.save_record = failing_save
    graph = build_graph(deps).compile(checkpointer=InMemorySaver())

    cfg = await start(graph, "e-fail", exercise_name="跑步", duration_min=30)
    await graph.ainvoke(Command(resume={"action": "confirm", "previewVersion": 1}), cfg)
    snapshot = await graph.aget_state(cfg)
    assert snapshot.values["status"] == "FAILED"
    assert snapshot.values["error"]["code"] == "SAVE_FAILED"


@pytest.mark.asyncio
async def test_modify_verb_is_not_treated_as_exercise_name():
    """"改成40分钟"里的"改成"不是项目名：真实链路里曾被当成项目，导致清空项目。"""
    saves: list[dict] = []
    graph = build_graph(make_deps(saves)).compile(checkpointer=InMemorySaver())

    cfg = await start(graph, "e-modify-duration", exercise_name="跑步", duration_min=30)
    snapshot = await graph.aget_state(cfg)
    assert snapshot.next == ("wait_confirm",)

    await graph.ainvoke(Command(resume="改成40分钟"), cfg)
    snapshot = await graph.aget_state(cfg)
    assert snapshot.next == ("wait_confirm",)
    assert snapshot.values["exercise_name"] == "跑步"
    assert snapshot.values["preview"]["durationMin"] == 40


@pytest.mark.asyncio
async def test_modify_verb_can_switch_exercise():
    saves: list[dict] = []
    graph = build_graph(make_deps(saves)).compile(checkpointer=InMemorySaver())

    cfg = await start(graph, "e-modify-item", exercise_name="跑步", duration_min=30)
    await graph.ainvoke(Command(resume="换成走路"), cfg)
    snapshot = await graph.aget_state(cfg)
    assert snapshot.values["exercise_name"] == "走路"
    assert snapshot.values["preview"]["exerciseName"] == "走路"
    # 时长沿用原值，不因为换项目就丢掉。
    assert snapshot.values["preview"]["durationMin"] == 30


@pytest.mark.asyncio
async def test_description_carries_record_date():
    """“昨天跑了30分钟”要落在昨天，不能因为没显式日期就算今天。"""
    saves: list[dict] = []
    graph = build_graph(make_deps(saves)).compile(checkpointer=InMemorySaver())

    cfg = await start(
        graph, "e-yesterday", description="昨天跑步30分钟", exercise_name="跑步", duration_min=30
    )
    snapshot = await graph.aget_state(cfg)
    assert snapshot.values["record_date"] == "2026-11-25"
