"""复合意图：分句识别、跨分句合并、语义补充闸门。

这里钉的是"一句话里的两件事都不能丢"，以及三条不能被破坏的边界：
1. 单分句消息的识别结果必须逐字段不变（回归面不能扩大）；
2. 语义补充只能做加法——不收 clarification、不收带缺参的猜测；
3. 同一类内容出现两次时只处理第一条，但必须能说出来（notes/collapsed）。
"""
from __future__ import annotations

import asyncio
import json

import pytest

from app.config import Settings
from app.services import intent_classifier
from app.services.intent_classifier import classify_message
from app.services.intent_router import analyze_intents, normalize_intents, split_clauses
from app.services.intent_validator import normalize_semantic_batch


def _names(message: str) -> list[str]:
    return [item.intent for item in normalize_intents(message)]


def _slots(message: str, intent: str) -> dict:
    for item in normalize_intents(message):
        if item.intent == intent:
            return dict(item.slots)
    return {}


def _settings() -> Settings:
    return Settings.from_env()


class _Gateway:
    """记录调用内容；返回固定 JSON 或指定异常。"""

    def __init__(self, result: dict | None = None, *, error: Exception | None = None, delay: float = 0.0):
        self.result = result or {}
        self.error = error
        self.delay = delay
        self.calls: list[str] = []

    async def execute(self, payload, trace_id=""):
        self.calls.append(payload["messages"][0]["content"])
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.error:
            raise self.error
        return {"choices": [{"message": {"content": json.dumps(self.result, ensure_ascii=False)}}]}


# ---------------- 分句与合并 ----------------


def test_single_clause_is_unchanged():
    """单句必须走原路径：分句改造不能改变任何既有识别结果。"""
    assert _names("我吃了200克米饭") == ["food_record"]
    assert _slots("我吃了200克米饭", "food_record")["amount_g"] == 200
    assert _names("鸡蛋的热量是多少") == ["food_nutrition"]
    assert _names("跑步30分钟") == ["exercise_record"]
    assert split_clauses("我吃了200克米饭") == ["我吃了200克米饭"]


@pytest.mark.parametrize(
    "message,expected",
    [
        ("今天跑步30分钟，晚饭吃了200克米饭", {"food_record", "exercise_record"}),
        ("跑步30分钟，另外米饭的热量是多少", {"food_nutrition", "exercise_record"}),
        ("我吃了200克米饭，再帮我看看鸡蛋的热量", {"food_record", "food_nutrition"}),
        ("晚上鸡腿怎么做，我吃了200克米饭", {"cooking", "food_record"}),
        ("我今天跑步30分钟，还能吃多少热量", {"exercise_record", "daily_summary"}),
        ("吃了200克米饭，然后跑了30分钟", {"food_record", "exercise_record"}),
        ("今天还能吃多少热量，顺便推荐个减脂菜", {"daily_summary", "cooking"}),
    ],
)
def test_compound_clauses_keep_both_intents(message, expected):
    assert expected <= set(_names(message))


def test_connector_is_not_part_of_food_name():
    """「另外米饭」「再帮我看看鸡蛋」这类菜名会让食物库必然零命中。"""
    assert _slots("跑步30分钟，另外米饭的热量是多少", "food_nutrition")["food_name"] == "米饭"
    assert _slots("我吃了200克米饭，再帮我看看鸡蛋的热量", "food_nutrition")["food_name"] == "鸡蛋"
    assert _slots("帮我记一下早饭两个鸡蛋，再查下牛奶的热量", "food_nutrition")["food_name"] == "牛奶"


def test_pronoun_dish_inherits_previous_clause():
    """「这个菜热量高吗」的菜名来自上一分句，不能拿「这个菜」去检索。"""
    assert _slots("午饭吃了宫保鸡丁，这个菜热量高吗", "food_nutrition")["food_name"] == "宫保鸡丁"


def test_future_marker_stays_out_of_record():
    assert "exercise_record" not in _names("明天准备跑步30分钟，今天吃了200克米饭")


def test_same_intent_twice_counts_as_collapsed():
    """一句话记两样食物：本轮只处理第一条，但必须知道少了一条。"""
    matches, meta = analyze_intents("吃了200克米饭，还喝了250毫升牛奶")
    assert [item.name for item in matches] == ["food_record"]
    assert meta["collapsed"] == 1


def test_cooking_constraints_survive_clause_split():
    """过敏原/人数是整句约束，切开后仍要挂在做菜意图上。"""
    slots = _slots("花生过敏，红烧肉怎么做，2人份", "cooking")
    assert slots["allergens"] == ("花生",)
    assert slots["servings"] == 2


# ---------------- 语义多意图解析 ----------------


def test_semantic_batch_accepts_intents_array():
    """提示词要求输出两个 intent，解析层必须接得住，不能退化成 clarification。"""
    batch = normalize_semantic_batch(
        {
            "intents": [
                {"intent": "food_record", "confidence": 0.9, "slots": {"food_name": "米饭", "amount_g": 200}},
                {"intent": "cooking", "confidence": 0.9, "slots": {"dish_name": "鸡腿"}},
            ]
        }
    )
    assert [item["intent"] for item in batch["intents"]] == ["food_record", "cooking"]


def test_semantic_batch_keeps_single_object_compatible():
    batch = normalize_semantic_batch({"intent": "cooking", "confidence": 0.8, "slots": {"dish_name": "鸡腿"}})
    assert [item["intent"] for item in batch["intents"]] == ["cooking"]


# ---------------- 语义补充闸门 ----------------


async def _classify_then_supplement(monkeypatch, message: str, *, timeout=None):
    result = await classify_message(_settings(), message)
    return await intent_classifier.supplement_intents(_settings(), result, timeout=timeout)


@pytest.mark.asyncio
async def test_supplement_fills_unresolved_clause(monkeypatch):
    gateway = _Gateway({"intents": [{"intent": "health_advice", "confidence": 0.8, "slots": {}}]})
    monkeypatch.setattr(intent_classifier, "ModelGateway", lambda settings: gateway)

    first = await classify_message(_settings(), "减脂期间晚饭吃什么好，我今天跑了30分钟")
    assert first["pending_supplement"], "规则漏掉的分句要留给后半段补"
    result = await intent_classifier.supplement_intents(_settings(), first)

    assert gateway.calls, "未识别分句应该补一次语义"
    names = [item["intent"] for item in result["intents"]]
    assert "health_advice" in names and "exercise_record" in names


@pytest.mark.asyncio
async def test_no_supplement_when_rules_cover_every_clause(monkeypatch):
    """两句都被规则认出来时不能再调模型：省一次调用，也避免补充引入抖动。"""
    gateway = _Gateway({"intents": [{"intent": "health_advice", "confidence": 0.8}]})
    monkeypatch.setattr(intent_classifier, "ModelGateway", lambda settings: gateway)

    first = await classify_message(_settings(), "吃了200克米饭，跑了30分钟")
    assert first["pending_supplement"] == []
    await intent_classifier.supplement_intents(_settings(), first)
    assert gateway.calls == []


@pytest.mark.asyncio
async def test_supplement_failure_keeps_rule_result(monkeypatch):
    gateway = _Gateway(error=RuntimeError("upstream down"))
    monkeypatch.setattr(intent_classifier, "ModelGateway", lambda settings: gateway)

    result = await _classify_then_supplement(monkeypatch, "减脂期间晚饭吃什么好，我今天跑了30分钟")
    assert [item["intent"] for item in result["intents"]] == ["exercise_record"]


@pytest.mark.asyncio
async def test_supplement_timeout_does_not_block(monkeypatch):
    gateway = _Gateway({"intents": [{"intent": "health_advice", "confidence": 0.8}]}, delay=0.2)
    monkeypatch.setattr(intent_classifier, "ModelGateway", lambda settings: gateway)

    result = await _classify_then_supplement(
        monkeypatch, "减脂期间晚饭吃什么好，我今天跑了30分钟", timeout=0.01
    )
    assert [item["intent"] for item in result["intents"]] == ["exercise_record"]


@pytest.mark.asyncio
async def test_supplement_clarification_is_dropped(monkeypatch):
    """一句闲聊分句被判成 clarification 时，不能把整轮回答截成追问。"""
    gateway = _Gateway({"intents": [{"intent": "clarification", "confidence": 0.3}]})
    monkeypatch.setattr(intent_classifier, "ModelGateway", lambda settings: gateway)

    result = await _classify_then_supplement(monkeypatch, "今天心情不错，吃了200克米饭")
    assert [item["intent"] for item in result["intents"]] == ["food_record"]
    assert result["reply"] is None


@pytest.mark.asyncio
async def test_supplement_missing_slots_is_dropped(monkeypatch):
    """补充是猜测，猜测不能触发追问；追问权只属于规则命中。"""
    gateway = _Gateway(
        {"intents": [{"intent": "food_nutrition", "confidence": 0.7, "slots": {}, "missing_slots": ["food_name"]}]}
    )
    monkeypatch.setattr(intent_classifier, "ModelGateway", lambda settings: gateway)

    result = await _classify_then_supplement(monkeypatch, "晚饭该吃什么好，我今天跑了30分钟")
    assert result["reply"] is None
    assert "food_nutrition" not in [item["intent"] for item in result["intents"]]


@pytest.mark.asyncio
async def test_collapsed_same_intent_returns_note(monkeypatch):
    monkeypatch.setattr(intent_classifier, "ModelGateway", lambda settings: _Gateway())
    result = await classify_message(_settings(), "吃了200克米饭，还喝了250毫升牛奶")
    assert result["notes"], "同一句里第二条被合并时必须给出说明"


@pytest.mark.asyncio
async def test_supplement_allows_quantity_gap(monkeypatch):
    """「帮我记一下早饭两个鸡蛋」：主体明确、只缺克数，应补进来交给任务卡追问。"""
    gateway = _Gateway(
        {
            "intents": [
                {
                    "intent": "food_record",
                    "confidence": 0.8,
                    "slots": {"food_name": "鸡蛋", "quantity": 2, "unit": "个"},
                    "missing_slots": ["amount_g"],
                }
            ]
        }
    )
    monkeypatch.setattr(intent_classifier, "ModelGateway", lambda settings: gateway)

    result = await _classify_then_supplement(monkeypatch, "帮我记一下早饭两个鸡蛋，再查下牛奶的热量")
    names = [item["intent"] for item in result["intents"]]
    assert "food_record" in names and "food_nutrition" in names
    record = next(item for item in result["intents"] if item["intent"] == "food_record")
    assert record["missing_slots"] == ["amount_g"]
