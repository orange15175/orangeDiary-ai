"""AI 聊天编排测试（SQLite + 假模型网关）。

这里钉的是**顺序与降级方向**，不是文案：

- 配额必须比意图识别先扣（意图识别本身也调模型，放后面等于留免费口子）。
- 用户消息必须在模型调用前落库（模型失败的 502 不该连带回滚提问）。
- 检索的三种失败要分开：`unavailable` / `busy` / `no_evidence`。混成一个
  "没有资料"会让用户在服务挂掉时被告知"知识库没有相关内容"。
- 模型失败必须退还配额，否则一次上游抖动就白扣用户一次额度。
"""
from __future__ import annotations

import asyncio
import uuid
from datetime import date
from decimal import Decimal

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.config import Settings
from app.core.errors import BusinessError
from app.db.base import Base
from app.models.ai import AiAnswerSource, AiChatTrace, AiConversationMessage
from app.models.health import ExerciseItem
from app.models.food import FoodItem
from app.models.user import User
from app.services import ai_conversation, ai_service, knowledge_client
from app.services.ai_conversation import ConversationService, default_conversation_id
from app.services.ai_service import (
    Knowledge,
    AiChatService,
    clarification_reply,
    needs_daily_summary,
    needs_knowledge,
    resolve_needs,
)
from app.services.intent_router import is_future_plan
from app.services.knowledge_client import RagHit, RagResult
from app.services.model_gateway import ModelFailure

SETTINGS = Settings.from_env()


@pytest_asyncio.fixture
async def factory():
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


@pytest_asyncio.fixture
async def db(factory):
    async with factory() as session:
        yield session


class FakeQuota:
    """记录扣/退次数；`order` 与 classify 共用，用来验证先后顺序。"""

    def __init__(self, order: list[str] | None = None) -> None:
        self.acquired = 0
        self.refunded = 0
        # 数据查询走独立计数器：一次要调两次模型，不能和聊天共用次数。
        self.data_acquired = 0
        self.data_refunded = 0
        self.order = order if order is not None else []

    async def acquire(self, user_id: int, is_admin: bool = False):
        self.acquired += 1
        self.order.append("quota")
        return f"ticket-{user_id}"

    async def refund(self, ticket) -> None:
        self.refunded += 1

    async def acquire_data(self, user_id: int, is_admin: bool = False):
        self.data_acquired += 1
        self.order.append("data-quota")
        return f"data-ticket-{user_id}"

    async def refund_data(self, ticket) -> None:
        self.data_refunded += 1


def reply(text: str) -> dict:
    return {"choices": [{"message": {"content": text}}]}


def use_gateway(monkeypatch, replies: list) -> list[dict]:
    """把模型调用换成一串预定回复；返回调用体列表供断言。"""
    calls: list[dict] = []

    class FakeGateway:
        def __init__(self, settings) -> None:
            pass

        async def execute(self, body, trace_id):
            calls.append(body)
            item = replies[min(len(calls) - 1, len(replies) - 1)]
            if isinstance(item, Exception):
                raise item
            return item

    monkeypatch.setattr(ai_service, "ModelGateway", FakeGateway)
    return calls


def patch_classify(monkeypatch, result: dict, order: list[str] | None = None) -> None:
    async def fake_classify(settings, message, trace_id="", history=None):
        if order is not None:
            order.append("classify")
        return result

    monkeypatch.setattr(ai_service, "classify_message", fake_classify)


def make_service(db, factory, quota: FakeQuota | None = None) -> AiChatService:
    return AiChatService(
        db,
        SETTINGS,
        1,
        conversation_service=ConversationService(db, SETTINGS, session_factory=factory),
        quota=quota or FakeQuota(),
    )


async def make_user(db) -> User:
    user = User(
        email=f"{uuid.uuid4().hex[:10]}@example.com",
        nickname="橙子",
        status="active",
        role="user",
    )
    db.add(user)
    await db.commit()
    return user


async def make_food(db, name: str = "米饭") -> FoodItem:
    item = FoodItem(
        name=name,
        category="主食",
        calorie_per_100g=Decimal("116.00"),
        protein_per_100g=Decimal("2.60"),
        fat_per_100g=Decimal("0.30"),
        carb_per_100g=Decimal("25.90"),
        status="active",
    )
    db.add(item)
    await db.commit()
    return item


# ---------------- 纯函数 ----------------


def test_keyword_fallbacks() -> None:
    assert needs_daily_summary("我今天还能吃多少")
    assert needs_daily_summary("今天摄入多少热量")
    # "鸡蛋的热量"只是问食物，不该当成今日汇总。
    assert not needs_daily_summary("鸡蛋的热量是多少")
    assert needs_knowledge("中国居民膳食指南推荐每天吃多少主食")
    # 单纯问热量不该拉到文献检索上。
    assert not needs_knowledge("100 克米饭多少卡")


def test_resolve_needs_from_intents() -> None:
    classification = {
        "intents": [
            {"intent": "daily_summary"},
            {"intent": "food_nutrition"},
            {"intent": "user_goal"},
            {"intent": "health_advice"},
        ]
    }
    assert resolve_needs(classification, "随便问问") == {
        "daily_summary",
        "food_nutrition",
        "user_profile",
        "knowledge",
    }


def test_resolve_needs_adds_knowledge_for_evidence_questions() -> None:
    """命中意图不等于不需要文献：weight_progress 也要补一次检索。"""
    classification = {"intents": [{"intent": "weight_progress"}]}
    assert resolve_needs(classification, "减重期间主食应该吃多少克") == {
        "user_profile",
        "knowledge",
    }


def test_clarification_prefers_intent_reply() -> None:
    assert clarification_reply({"intents": [{"intent": "food_record", "missing_slots": ["amount_g"]}], "reply": "大约多少克？"}) == "大约多少克？"
    assert clarification_reply({"intents": [{"intent": "food_record", "missing_slots": ["amount_g"]}]}) == "请补充更具体的信息，我才能准确回答。"
    assert clarification_reply({"intents": [{"intent": "clarification"}]}) == "请再具体描述一下你想记录或查询的内容。"
    assert clarification_reply({"intents": [{"intent": "daily_summary"}]}) is None
    assert clarification_reply({}) is None


def test_knowledge_defaults_are_skipped() -> None:
    knowledge = Knowledge()
    assert knowledge.status == "skipped"
    assert knowledge.sources == []


# ---------------- 主链路 ----------------


@pytest.mark.asyncio
async def test_chat_returns_reply_and_persists_history(db, factory, monkeypatch) -> None:
    user = await make_user(db)
    svc = AiChatService(
        db,
        SETTINGS,
        user.id,
        conversation_service=ConversationService(db, SETTINGS, session_factory=factory),
        quota=FakeQuota(),
    )
    patch_classify(monkeypatch, {"intents": [{"intent": "out_of_scope"}]})
    calls = use_gateway(monkeypatch, [reply("建议多吃蔬菜。")])

    result = await svc.chat("给我一点建议")

    assert result["reply"] == "建议多吃蔬菜。"
    assert result["conversationId"] == default_conversation_id(user.id)
    # 没有命中检索/预取时不该带 sources 与用户数据段落。
    assert "sources" not in result
    assert result["knowledgeStatus"] == "skipped"
    assert "【用户真实数据】" not in calls[0]["messages"][-1]["content"]

    rows = await ConversationService(db, SETTINGS, session_factory=factory).recent_messages(user.id, 10)
    assert [row.role for row in rows] == ["user", "assistant"]
    assert rows[1].content == "建议多吃蔬菜。"


@pytest.mark.asyncio
async def test_quota_is_acquired_before_intent(db, factory, monkeypatch) -> None:
    user = await make_user(db)
    order: list[str] = []
    svc = AiChatService(
        db,
        SETTINGS,
        user.id,
        conversation_service=ConversationService(db, SETTINGS, session_factory=factory),
        quota=FakeQuota(order),
    )
    patch_classify(monkeypatch, {}, order)
    use_gateway(monkeypatch, [reply("好")])

    await svc.chat("你好")

    assert order[:2] == ["quota", "classify"]


@pytest.mark.asyncio
async def test_today_calorie_question_prefetches_summary(db, factory, monkeypatch) -> None:
    user = await make_user(db)
    svc = AiChatService(
        db,
        SETTINGS,
        user.id,
        conversation_service=ConversationService(db, SETTINGS, session_factory=factory),
        quota=FakeQuota(),
    )
    patch_classify(monkeypatch, {"intents": [{"intent": "daily_summary"}]})
    calls = use_gateway(monkeypatch, [reply("还能吃一些。")])

    await svc.chat("我今天还能吃多少热量")

    context = calls[0]["messages"][-1]["content"]
    assert "【用户真实数据】" in context
    assert "今日热量汇总" in context
    assert "请优先依据以上信息回答本次用户问题" in context


@pytest.mark.asyncio
async def test_missing_slot_asks_clarification_without_model(db, factory, monkeypatch) -> None:
    user = await make_user(db)
    quota = FakeQuota()
    svc = AiChatService(
        db,
        SETTINGS,
        user.id,
        conversation_service=ConversationService(db, SETTINGS, session_factory=factory),
        quota=quota,
    )
    patch_classify(
        monkeypatch,
        {
            "intents": [{"intent": "food_record", "missing_slots": ["amount_g"]}],
            "reply": "「面条」大约吃了多少克？",
        },
    )
    calls = use_gateway(monkeypatch, [reply("不该被调用")])

    result = await svc.chat("我吃了碗面条")

    assert result == {"reply": "「面条」大约吃了多少克？", "conversationId": default_conversation_id(user.id)}
    assert calls == []
    # 非流式通道在追问时不退额度——与 Java 一致（流式通道会退）。
    assert quota.refunded == 0

    rows = await ConversationService(db, SETTINGS, session_factory=factory).recent_messages(user.id, 10)
    assert [row.role for row in rows] == ["user", "assistant"]


@pytest.mark.asyncio
async def test_blank_reply_is_502_and_refunds(db, factory, monkeypatch) -> None:
    user = await make_user(db)
    quota = FakeQuota()
    svc = AiChatService(db, SETTINGS, user.id, quota=quota)
    patch_classify(monkeypatch, {})
    use_gateway(monkeypatch, [reply("   ")])

    with pytest.raises(BusinessError) as error:
        await svc.chat("你好")

    assert error.value.code == 502
    assert error.value.message == "AI 返回了空回答"
    assert quota.refunded == 1


@pytest.mark.asyncio
async def test_model_failure_refunds_quota(db, factory, monkeypatch) -> None:
    user = await make_user(db)
    quota = FakeQuota()
    svc = AiChatService(db, SETTINGS, user.id, quota=quota)
    patch_classify(monkeypatch, {})
    use_gateway(monkeypatch, [ModelFailure("upstream_timeout", 504)])

    with pytest.raises(BusinessError) as error:
        await svc.chat("你好")

    assert error.value.code == 502
    assert error.value.message == "AI 服务调用失败"
    assert quota.refunded == 1


@pytest.mark.asyncio
async def test_tool_call_round_feeds_result_back(db, factory, monkeypatch) -> None:
    user = await make_user(db)
    svc = AiChatService(db, SETTINGS, user.id)
    patch_classify(monkeypatch, {"intents": [{"intent": "daily_summary"}]})
    calls = use_gateway(
        monkeypatch,
        [
            {
                "choices": [
                    {
                        "message": {
                            "content": "",
                            "tool_calls": [
                                {
                                    "id": "call_1",
                                    "type": "function",
                                    "function": {"name": "getTodaySummary", "arguments": "{}"},
                                }
                            ],
                        }
                    }
                ]
            },
            reply("今天还能吃一些。"),
        ],
    )

    result = await svc.chat("我今天还能吃多少")

    assert result["reply"] == "今天还能吃一些。"
    assert len(calls) == 2
    second_messages = calls[1]["messages"]
    assert second_messages[1]["role"] == "assistant"
    assert second_messages[2]["role"] == "tool"
    assert "今日热量汇总" in second_messages[2]["content"]


@pytest.mark.asyncio
async def test_unknown_tool_name_does_not_break_answer(db, factory, monkeypatch) -> None:
    user = await make_user(db)
    svc = AiChatService(db, SETTINGS, user.id)
    patch_classify(monkeypatch, {})
    calls = use_gateway(
        monkeypatch,
        [
            {
                "choices": [
                    {
                        "message": {
                            "content": "",
                            "tool_calls": [
                                {
                                    "id": "call_x",
                                    "type": "function",
                                    "function": {"name": "getWeather", "arguments": "{}"},
                                }
                            ],
                        }
                    }
                ]
            },
            reply("我不确定。"),
        ],
    )

    result = await svc.chat("明天天气")

    assert result["reply"] == "我不确定。"
    assert "未知工具" in calls[1]["messages"][2]["content"]


# ---------------- 知识检索三态 ----------------

@pytest.mark.asyncio
async def test_knowledge_search_uses_rewritten_query(db, factory, monkeypatch) -> None:
    user = await make_user(db)
    svc = AiChatService(db, SETTINGS, user.id)
    patch_classify(monkeypatch, {"intents": [{"intent": "health_advice"}]})

    seen: dict[str, str] = {}

    async def recording_search(settings, query, top_k, user_id=None, *, domain=None):
        seen["query"] = query
        return RagResult(answerable=True, hits=[], rerank=None, took_ms=0, cache="miss")

    monkeypatch.setattr(ai_service.knowledge_client, "search", recording_search)

    async def fake_rewrite(settings, message, history, trace_id="", *, force=False):
        return "11月18日最多吃多少"

    monkeypatch.setattr(ai_service.query_rewriter, "rewrite_query", fake_rewrite)
    use_gateway(monkeypatch, [reply("好。")])

    await svc.chat("那一天最多吃多少")

    assert seen["query"] == "11月18日最多吃多少"


@pytest.mark.asyncio
async def test_knowledge_search_falls_back_to_original_query(db, factory, monkeypatch) -> None:
    user = await make_user(db)
    svc = AiChatService(db, SETTINGS, user.id)
    patch_classify(monkeypatch, {"intents": [{"intent": "health_advice"}]})

    seen: dict[str, str] = {}

    async def recording_search(settings, query, top_k, user_id=None, *, domain=None):
        seen["query"] = query
        return RagResult(answerable=True, hits=[], rerank=None, took_ms=0, cache="miss")

    monkeypatch.setattr(ai_service.knowledge_client, "search", recording_search)

    async def fake_rewrite(settings, message, history, trace_id="", *, force=False):
        return None  # 改写失败/不需要时退回原问题

    monkeypatch.setattr(ai_service.query_rewriter, "rewrite_query", fake_rewrite)
    use_gateway(monkeypatch, [reply("好。")])

    await svc.chat("膳食指南推荐主食吃多少")

    assert seen["query"] == "膳食指南推荐主食吃多少"


@pytest.mark.asyncio
async def test_cooking_followup_rewrites_query_before_retrieval(db, factory, monkeypatch) -> None:
    """「没有生抽了怎么办」自身不含菜名，必须先补全再检索，否则必然零命中。"""
    user = await make_user(db)
    svc = AiChatService(db, SETTINGS, user.id)
    patch_classify(monkeypatch, {"intents": [{"intent": "cooking", "slots": {"subtype": "followup"}}]})

    calls: dict = {}

    async def fake_rewrite(settings, message, history, trace_id="", *, force=False):
        calls["message"] = message
        calls["force"] = force
        return "宫保鸡丁没有生抽怎么办"

    monkeypatch.setattr(ai_service.query_rewriter, "rewrite_query", fake_rewrite)

    seen: dict = {}

    async def recording_search(settings, query, top_k, user_id=None, *, domain=None):
        seen["query"] = query
        seen["domain"] = domain
        return RagResult(
            answerable=True,
            hits=[
                RagHit(
                    chunk_id="recipe-c-000",
                    document_id="recipe-c",
                    title="红烧肉（家常焖烧）",
                    heading_path=("红烧肉（家常焖烧）",),
                    text="【食材】五花肉 500 克",
                    source_url="",
                    needs_review=True,
                    score=0.9,
                    vector_score=0.8,
                    rank=1,
                )
            ],
            rerank=None,
            took_ms=0,
            cache="miss",
        )

    monkeypatch.setattr(ai_service.knowledge_client, "search", recording_search)
    use_gateway(monkeypatch, [reply("用盐补咸味。")])

    await svc.chat("没有生抽了怎么办")

    assert calls["force"] is True, "做菜追问要强制改写，指代词表抓不到这类句子"
    assert seen["query"] == "宫保鸡丁没有生抽怎么办"
    assert seen["domain"] == "cooking"


@pytest.mark.asyncio
async def test_named_dish_does_not_trigger_rewrite(db, factory, monkeypatch) -> None:
    """点了菜名就句子自身够用，不必多打一次改写模型（多一次调用就多一段延迟）。"""
    user = await make_user(db)
    svc = AiChatService(db, SETTINGS, user.id)
    patch_classify(
        monkeypatch,
        {"intents": [{"intent": "cooking", "slots": {"dish_name": "红烧肉", "subtype": "dish"}}]},
    )

    async def boom(*args, **kwargs):
        raise AssertionError("明确菜名不应触发改写")

    monkeypatch.setattr(ai_service.query_rewriter, "rewrite_query", boom)

    seen: dict = {}

    async def recording_search(settings, query, top_k, user_id=None, *, domain=None):
        seen["query"] = query
        return RagResult(answerable=True, hits=[], rerank=None, took_ms=0, cache="miss")

    monkeypatch.setattr(ai_service.knowledge_client, "search", recording_search)
    use_gateway(monkeypatch, [reply("红烧肉做法如下。")])

    await svc.chat("红烧肉怎么做")

    assert seen["query"] == "红烧肉怎么做"


def test_ordinal_dish_counts_as_followup() -> None:
    """「第二道」是相对说法，不能当菜名直接去检索。"""
    assert ai_service._needs_history_for_dish("第二道", [], "第二道怎么做") is True
    assert ai_service._needs_history_for_dish("红烧肉", [], "红烧肉怎么做") is False
    # 菜名来自历史（本句没提它）时仍要补全
    assert ai_service._needs_history_for_dish("红烧肉", [], "不放辣") is True
    assert ai_service._needs_history_for_dish(None, ["辣椒", "五花肉"], "有辣椒、五花肉") is False


@pytest.mark.asyncio
async def test_ordinal_followup_keeps_retrieved_hits(db, factory, monkeypatch) -> None:
    """「第二道怎么做」补全检索后，序数不能被当成菜名过滤掉全部命中。"""
    user = await make_user(db)
    svc = AiChatService(db, SETTINGS, user.id)
    patch_classify(
        monkeypatch,
        {"intents": [{"intent": "cooking", "slots": {"dish_name": "第二道", "subtype": "followup"}}]},
    )

    async def fake_rewrite(settings, message, history, trace_id="", *, force=False):
        return "宫保鸡丁怎么做"

    monkeypatch.setattr(ai_service.query_rewriter, "rewrite_query", fake_rewrite)

    seen: dict = {}

    async def recording_search(settings, query, top_k, user_id=None, *, domain=None):
        seen["query"] = query
        return RagResult(
            answerable=True,
            hits=[
                knowledge_client.RagHit(
                    chunk_id="recipe-gongbaojiding-000",
                    document_id="recipe-gongbaojiding",
                    title="宫保鸡丁", heading_path=("宫保鸡丁",),
                    text="【食材】鸡腿肉 300 克", source_url="", needs_review=True,
                    score=0.9, vector_score=0.8, rank=1,
                )
            ],
            rerank=None, took_ms=0, cache="miss",
        )

    monkeypatch.setattr(ai_service.knowledge_client, "search", recording_search)
    use_gateway(monkeypatch, [reply("宫保鸡丁做法如下。")])

    await svc.chat("第二道怎么做")

    assert seen["query"] == "宫保鸡丁怎么做"


def fake_search(result):
    # 生产侧 search 现在必带 domain（营养文献固定 nutrition），替身必须同签名，
    # 否则报的是 TypeError 而不是断言失败。
    async def search(settings, query, top_k, user_id=None, *, domain=None):
        return result

    return search


@pytest.mark.asyncio
async def test_knowledge_ok_returns_sources(db, factory, monkeypatch) -> None:
    user = await make_user(db)
    svc = AiChatService(db, SETTINGS, user.id)
    patch_classify(monkeypatch, {"intents": [{"intent": "health_advice"}]})
    hit = RagHit(
        chunk_id="c1",
        document_id="d1",
        title="中国居民膳食指南",
        heading_path=("谷类", "摄入量"),
        text="每天摄入谷类 200~300 克。",
        source_url="",
        needs_review=False,
        score=0.82,
        vector_score=0.79,
        rank=1,
    )
    monkeypatch.setattr(
        ai_service.knowledge_client,
        "search",
        fake_search(RagResult(answerable=True, hits=[hit], rerank="local:bge", took_ms=37, cache="miss")),
    )
    calls = use_gateway(monkeypatch, [reply("建议每天 200~300 克。")])

    result = await svc.chat("膳食指南推荐主食吃多少")

    assert result["knowledgeStatus"] == "ok"
    assert result["sources"][0]["title"] == "中国居民膳食指南"
    assert result["sources"][0]["excerpt"].startswith("每天摄入谷类")
    assert "【知识库资料】" in calls[0]["messages"][-1]["content"]

    # 来源快照必须在回答落库时一起写入，否则索引更新后旧回答解释不了引用。
    rows = (await db.scalars(select(AiAnswerSource).order_by(AiAnswerSource.id))).all()
    assert len(rows) == 1
    assert rows[0].chunk_id == "c1"
    assert rows[0].title == "中国居民膳食指南"
    assert rows[0].index_version == SETTINGS.rag_index_version
    assert rows[0].message_id is not None
    assert "200~300" in calls[0]["messages"][-1]["content"]


@pytest.mark.asyncio
async def test_knowledge_unavailable_is_not_no_evidence(db, factory, monkeypatch) -> None:
    user = await make_user(db)
    svc = AiChatService(db, SETTINGS, user.id)
    patch_classify(monkeypatch, {"intents": [{"intent": "health_advice"}]})
    monkeypatch.setattr(ai_service.knowledge_client, "search", fake_search(None))
    calls = use_gateway(monkeypatch, [reply("暂时无法核实。")])

    result = await svc.chat("膳食指南推荐主食吃多少")

    assert result["knowledgeStatus"] == "unavailable"
    assert "sources" not in result
    assert "检索服务不可用" in calls[0]["messages"][-1]["content"]


@pytest.mark.asyncio
async def test_knowledge_busy_asks_to_retry(db, factory, monkeypatch) -> None:
    user = await make_user(db)
    svc = AiChatService(db, SETTINGS, user.id)
    patch_classify(monkeypatch, {"intents": [{"intent": "health_advice"}]})
    monkeypatch.setattr(
        ai_service.knowledge_client, "search", fake_search(RagResult.saturated(1.5))
    )
    calls = use_gateway(monkeypatch, [reply("稍后再问。")])

    result = await svc.chat("膳食指南推荐主食吃多少")

    assert result["knowledgeStatus"] == "busy"
    assert "排队已满" in calls[0]["messages"][-1]["content"]


# ---------------- 记录预览 ----------------


@pytest.mark.asyncio
async def test_diet_preview_from_intent(db, factory, monkeypatch) -> None:
    user = await make_user(db)
    food = await make_food(db, "米饭")
    svc = AiChatService(db, SETTINGS, user.id)
    patch_classify(
        monkeypatch,
        {
            "intents": [
                {
                    "intent": "food_record",
                    "slots": {"food_name": "米饭", "amount_g": 150},
                    "missing_slots": [],
                }
            ]
        },
    )
    use_gateway(monkeypatch, [reply("已找到米饭，确认后保存。")])

    result = await svc.chat("我吃了 150 克米饭")

    assert result["action"] == "confirm_diet_record"
    preview = result["recordPreview"]
    assert preview["quantityG"] == Decimal("150")
    assert preview["selectedFoodId"] == food.id
    assert preview["candidates"][0]["name"] == "米饭"
    assert preview["mealType"] in {"breakfast", "lunch", "snack", "dinner"}
    # recordTime 是 Java LocalDateTime.toString 形态，不带时区后缀。
    assert "T" in preview["recordTime"]
    assert "+08:00" not in preview["recordTime"]


@pytest.mark.asyncio
async def test_diet_preview_uses_spoken_meal_not_clock(db, factory, monkeypatch) -> None:
    """晚上 22 点说『中午吃了…』必须出午餐卡，不能按当前时钟猜成晚餐。"""
    user = await make_user(db)
    await make_food(db, "鸡腿")
    svc = AiChatService(db, SETTINGS, user.id)
    patch_classify(
        monkeypatch,
        {
            "intents": [
                {
                    "intent": "food_record",
                    "slots": {"food_name": "鸡腿", "amount_g": 200},
                    "missing_slots": [],
                }
            ]
        },
    )
    use_gateway(monkeypatch, [reply("已找到鸡腿，确认后保存。")])

    result = await svc.chat("我今天中午吃了200克鸡腿")

    assert result["action"] == "confirm_diet_record"
    assert result["recordPreview"]["mealType"] == "lunch"


@pytest.mark.asyncio
async def test_diet_preview_regex_fallback(db, factory, monkeypatch) -> None:
    """意图层挂了（空结果）时，正则兜底仍要给出预览。"""
    user = await make_user(db)
    await make_food(db, "米饭")
    svc = AiChatService(db, SETTINGS, user.id)
    patch_classify(monkeypatch, {})
    use_gateway(monkeypatch, [reply("好的。")])

    result = await svc.chat("我吃了 150 克米饭")

    assert result["action"] == "confirm_diet_record"
    assert result["recordPreview"]["quantityG"] == Decimal("150")


@pytest.mark.asyncio
async def test_diet_preview_without_match_returns_plain_reply(db, factory, monkeypatch) -> None:
    user = await make_user(db)
    svc = AiChatService(db, SETTINGS, user.id)
    patch_classify(
        monkeypatch,
        {
            "intents": [
                {
                    "intent": "food_record",
                    "slots": {"food_name": "不存在的食物", "amount_g": 100},
                    "missing_slots": [],
                }
            ]
        },
    )
    use_gateway(monkeypatch, [reply("没找到这种食物。")])

    result = await svc.chat("我吃了 100 克不存在的食物")

    assert "action" not in result
    assert result["reply"] == "没找到这种食物。"


@pytest.mark.asyncio
async def test_exercise_preview_unknown_item_replaces_reply(db, factory, monkeypatch) -> None:
    user = await make_user(db)
    svc = AiChatService(db, SETTINGS, user.id)
    patch_classify(
        monkeypatch,
        {
            "intents": [
                {
                    "intent": "exercise_record",
                    "slots": {"exercise_name": "倒立跑", "duration_min": 30},
                    "missing_slots": [],
                }
            ]
        },
    )
    use_gateway(monkeypatch, [reply("已记录。")])

    result = await svc.chat("我倒立跑了 30 分钟")

    assert "action" not in result
    assert result["reply"] == "没有找到「倒立跑」对应的运动项目，请换一个名称再试。"


@pytest.mark.asyncio
async def test_exercise_preview_matches_item(db, factory, monkeypatch) -> None:
    user = await make_user(db)
    db.add(
        ExerciseItem(
            name="慢跑",
            category="cardio",
            calorie_per_unit=Decimal("8.00"),
            unit_type="minute",
            met_value=Decimal("7.00"),
            status="active",
        )
    )
    await db.commit()
    svc = AiChatService(db, SETTINGS, user.id)
    patch_classify(
        monkeypatch,
        {
            "intents": [
                {
                    "intent": "exercise_record",
                    "slots": {"exercise_name": "慢跑", "duration_min": 30},
                    "missing_slots": [],
                }
            ]
        },
    )
    # 回答不能为空：非流式通道对空回答会直接 502，走不到预览组装。
    # （Java 里 buildExercisePreview 那个"reply 为空就补一句"的分支因此在非流式下不可达，
    #   只有流式通道可能触发；这里保留该分支并锁住可达路径。）
    use_gateway(monkeypatch, [reply("好的，请确认时长。")])

    result = await svc.chat("我慢跑了 30 分钟")

    assert result["action"] == "confirm_exercise_record"
    assert result["reply"] == "好的，请确认时长。"
    assert result["exercisePreview"]["durationMin"] == Decimal("30")
    assert result["exercisePreview"]["candidates"][0]["name"] == "慢跑"


# ---------------- 追踪 ----------------


@pytest.mark.asyncio
async def test_trace_is_written(db, factory, monkeypatch) -> None:
    user = await make_user(db)
    svc = AiChatService(db, SETTINGS, user.id)
    patch_classify(monkeypatch, {"intents": [{"intent": "daily_summary"}]})
    use_gateway(monkeypatch, [reply("还能吃 300 千卡。")])

    await svc.chat("我今天还能吃多少热量")

    trace = await db.scalar(select(AiChatTrace))
    assert trace is not None
    assert trace.user_id == user.id
    assert trace.intent == "daily_summary"
    assert trace.question_excerpt == "我今天还能吃多少热量"
    assert trace.source_count == 0
    assert trace.total_ms is not None


@pytest.mark.asyncio
async def test_trace_failure_does_not_break_answer(db, factory, monkeypatch) -> None:
    """追踪是运维数据，写失败也不能把已经生成好的回答变成错误。"""
    user = await make_user(db)
    svc = AiChatService(db, SETTINGS, user.id)
    patch_classify(monkeypatch, {})
    use_gateway(monkeypatch, [reply("好的。")])

    async def boom(self, **kwargs):
        raise RuntimeError("库挂了")

    from app.services.ai_trace_service import AiChatTraceService

    monkeypatch.setattr(AiChatTraceService, "record", boom)

    result = await svc.chat("你好")
    assert result["reply"] == "好的。"


# ---------------- 流式 ----------------


def stream_frames(*chunks: dict, done: bool = True) -> list[str]:
    frames = [f"data: {__import__('json').dumps(chunk, ensure_ascii=False)}\n\n" for chunk in chunks]
    if done:
        frames.append("data: [DONE]\n\n")
    return frames


def token_chunk(text: str) -> dict:
    return {"choices": [{"delta": {"content": text}, "finish_reason": None}]}


class FakeStreamGateway:
    """流式网关：按顺序把帧吐出来。"""

    def __init__(self, settings) -> None:
        self.bodies: list[dict] = []

    async def execute(self, body, trace_id):
        self.bodies.append(body)
        frames = body.pop("__frames")

        async def generator():
            for frame in frames:
                yield frame

        return generator()


@pytest.mark.asyncio
async def test_stream_yields_tokens_and_persists(db, factory, monkeypatch) -> None:
    user = await make_user(db)
    svc = AiChatService(
        db,
        SETTINGS,
        user.id,
        conversation_service=ConversationService(db, SETTINGS, session_factory=factory),
        quota=FakeQuota(),
    )
    patch_classify(monkeypatch, {})
    gateway = FakeStreamGateway(SETTINGS)
    monkeypatch.setattr(ai_service, "ModelGateway", lambda settings: gateway)

    async def fake_execute(body, trace_id):
        gateway.bodies.append(body)
        frames = stream_frames(token_chunk("多"), token_chunk("吃蔬菜"))

        async def generator():
            for frame in frames:
                yield frame

        return generator()

    gateway.execute = fake_execute

    frames = [frame async for frame in svc.chat_stream("给点建议")]

    assert any("event: knowledge" in frame for frame in frames)
    assert "event: message\ndata: 多\n\n" in frames
    assert "event: message\ndata: 吃蔬菜\n\n" in frames
    assert any(frame.startswith("event: done") for frame in frames)
    assert gateway.bodies[0]["stream"] is True

    rows = await ConversationService(db, SETTINGS, session_factory=factory).recent_messages(user.id, 10)
    assert [row.role for row in rows] == ["user", "assistant"]
    assert rows[1].content == "多吃蔬菜"


@pytest.mark.asyncio
async def test_stream_clarification_refunds_quota(db, factory, monkeypatch) -> None:
    """流式通道在追问时会退额度（Java 的两条通道在这里不一致，照原样保留）。"""
    user = await make_user(db)
    quota = FakeQuota()
    svc = AiChatService(
        db,
        SETTINGS,
        user.id,
        conversation_service=ConversationService(db, SETTINGS, session_factory=factory),
        quota=quota,
    )
    patch_classify(
        monkeypatch,
        {
            "intents": [{"intent": "food_record", "missing_slots": ["amount_g"]}],
            "reply": "大约多少克？",
        },
    )

    frames = [frame async for frame in svc.chat_stream("我吃了碗面条")]

    assert frames == [
        "event: message\ndata: 大约多少克？\n\n",
        f"event: done\ndata: {default_conversation_id(user.id)}\n\n",
    ]
    assert quota.refunded == 1


@pytest.mark.asyncio
async def test_stream_error_frame_on_model_failure(db, factory, monkeypatch) -> None:
    user = await make_user(db)
    quota = FakeQuota()
    svc = AiChatService(
        db,
        SETTINGS,
        user.id,
        conversation_service=ConversationService(db, SETTINGS, session_factory=factory),
        quota=quota,
    )
    patch_classify(monkeypatch, {})

    class BrokenGateway:
        def __init__(self, settings) -> None:
            pass

        async def execute(self, body, trace_id):
            raise ModelFailure("upstream_timeout", 504)

    monkeypatch.setattr(ai_service, "ModelGateway", BrokenGateway)

    frames = [frame async for frame in svc.chat_stream("你好")]

    assert "event: error\ndata: AI 服务调用失败\n\n" in frames
    assert quota.refunded == 1


@pytest.mark.asyncio
async def test_stream_tool_round_then_tokens(db, factory, monkeypatch) -> None:
    user = await make_user(db)
    svc = AiChatService(db, SETTINGS, user.id)
    patch_classify(monkeypatch, {"intents": [{"intent": "daily_summary"}]})

    rounds = [
        stream_frames(
            {
                "choices": [
                    {
                        "delta": {
                            "tool_calls": [
                                {
                                    "index": 0,
                                    "id": "call_1",
                                    "function": {"name": "getTodaySummary", "arguments": "{}"},
                                }
                            ]
                        }
                    }
                ]
            }
        ),
        stream_frames(token_chunk("还能吃一些。")),
    ]
    bodies: list[dict] = []

    class Gateway:
        def __init__(self, settings) -> None:
            pass

        async def execute(self, body, trace_id):
            bodies.append(body)
            frames = rounds[len(bodies) - 1]

            async def generator():
                for frame in frames:
                    yield frame

            return generator()

    monkeypatch.setattr(ai_service, "ModelGateway", Gateway)

    frames = [frame async for frame in svc.chat_stream("我今天还能吃多少")]
    text = "".join(frame.split("data: ", 1)[1].split("\n")[0] for frame in frames if frame.startswith("event: message"))

    assert text == "还能吃一些。"
    assert len(bodies) == 2
    assert bodies[1]["messages"][2]["role"] == "tool"
    assert "今日热量汇总" in bodies[1]["messages"][2]["content"]


@pytest.mark.asyncio
async def test_stream_disconnect_persists_partial_reply_once(db, factory, monkeypatch) -> None:
    """客户端断开时已生成的部分要落库，且只能落一条。

    生成器被 `aclose()` 会在 yield 处抛 GeneratorExit，这时不能 await 数据库，
    所以走的是"投递后台任务"的路径——这条用例就是钉那个路径真的写进去了。
    """
    user = await make_user(db)
    svc = AiChatService(
        db,
        SETTINGS,
        user.id,
        conversation_service=ConversationService(db, SETTINGS, session_factory=factory),
        quota=FakeQuota(),
    )
    patch_classify(monkeypatch, {})

    class Gateway:
        def __init__(self, settings) -> None:
            pass

        async def execute(self, body, trace_id):
            frames = stream_frames(token_chunk("多"), token_chunk("喝水"))

            async def generator():
                for frame in frames:
                    yield frame

            return generator()

    monkeypatch.setattr(ai_service, "ModelGateway", Gateway)

    stream = svc.chat_stream("给点建议")
    async for frame in stream:
        if frame.startswith("event: message"):
            break
    await stream.aclose()

    # 等后台落库任务结束（拿模块级引用等，避免竞态）。
    pending = list(ai_service._background)
    assert pending
    await asyncio.gather(*pending)

    async with factory() as fresh:
        rows = list(
            await fresh.scalars(
                select(AiConversationMessage)
                .where(AiConversationMessage.conversation_id.is_not(None))
                .order_by(AiConversationMessage.message_sequence)
            )
        )
    assistant = [row for row in rows if row.role == "assistant"]
    assert len(assistant) == 1
    assert assistant[0].content == "多"


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_previous_question_uses_exact_transcript_even_after_summary(db, factory, monkeypatch, stream):
    user = await make_user(db)
    conversations = ConversationService(db, SETTINGS, session_factory=factory)
    conversation = await conversations.get_or_create(user.id, default_conversation_id(user.id))
    for role, text in [("user", "减脂期间应该怎么吃"), ("assistant", "均衡搭配"),
                       ("user", "跑步30分钟"), ("assistant", "请确认")]:
        await conversations.append_message(conversation, role, text)
    conversation.summary = "用户关心减脂期间应该怎么吃"
    conversation.summary_covered_sequence = 4
    await db.commit()
    calls = use_gateway(monkeypatch, [AssertionError("回看历史不应调用模型")])
    svc = AiChatService(db, SETTINGS, user.id, conversation_service=conversations, quota=FakeQuota())
    if stream:
        frames = [frame async for frame in svc.chat_stream("我上一个问题是啥")]
        assert "event: message\ndata: 你上一条消息是：跑步30分钟\n\n" in frames
    else:
        assert (await svc.chat("我上一个问题是啥"))["reply"] == "你上一条消息是：跑步30分钟"
    assert calls == []
    # 相同文本的消息也是真实的一轮，不能按内容去重。
    assert (await svc.chat("我上一个问题是啥"))["reply"] == "你上一条消息是：我上一个问题是啥"


@pytest.mark.asyncio
async def test_stream_record_card_uses_real_rules_and_never_saves(db, factory, monkeypatch):
    import json
    from app.models.health import ExerciseRecord
    from app.models.diet import DietRecord
    user = await make_user(db)
    db.add(ExerciseItem(name="跑步", category="cardio", calorie_per_unit=Decimal("8"),
                        unit_type="minute", status="active"))
    await make_food(db)
    await db.commit()
    calls = use_gateway(monkeypatch, [AssertionError("确认卡不应调用生成模型")])
    svc = AiChatService(db, SETTINGS, user.id,
        conversation_service=ConversationService(db, SETTINGS, session_factory=factory), quota=FakeQuota())
    for message, action, key, field, amount in [
        ("跑步30分钟", "confirm_exercise_record", "exercisePreview", "durationMin", 30),
        ("我吃了100克米饭", "confirm_diet_record", "recordPreview", "quantityG", 100),
    ]:
        frames = [frame async for frame in svc.chat_stream(message)]
        payload = json.loads(next(frame.split("data: ", 1)[1] for frame in frames if frame.startswith("event: action")))
        assert payload["action"] == action
        assert Decimal(str(payload[key][field])) == amount
        assert any("尚未写入记录" in frame for frame in frames)
        assert frames[-1].startswith("event: done")
    assert calls == []
    assert list(await db.scalars(select(ExerciseRecord))) == []
    assert list(await db.scalars(select(DietRecord))) == []


@pytest.mark.asyncio
async def test_previous_question_empty_history_does_not_use_another_account(db, factory, monkeypatch):
    other = await make_user(db)
    user = await make_user(db)
    conversations = ConversationService(db, SETTINGS, session_factory=factory)
    conversation = await conversations.get_or_create(other.id, default_conversation_id(other.id))
    await conversations.append_message(conversation, "user", "另一账号的消息")
    calls = use_gateway(monkeypatch, [AssertionError("不应调用模型")])
    svc = AiChatService(db, SETTINGS, user.id, conversation_service=conversations, quota=FakeQuota())
    assert (await svc.chat("我上一个问题是啥"))["reply"] == "当前会话中还没有更早的用户消息。"
    assert calls == []


@pytest.mark.asyncio
async def test_stream_composite_keeps_cooking_after_record_card(db, factory, monkeypatch):
    """记录参数齐全时也要照样答做菜，不能出一张记录卡就收尾。"""
    user = await make_user(db)
    await make_food(db, "米饭")
    conversations = ConversationService(db, SETTINGS, session_factory=factory)
    quota = FakeQuota()
    svc = AiChatService(db, SETTINGS, user.id, conversation_service=conversations, quota=quota)
    patch_classify(monkeypatch, {
        "intents": [
            {"intent": "food_record", "slots": {"food_name": "米饭", "amount_g": 200, "quantity": 200, "unit": "克"}, "missing_slots": []},
            {"intent": "cooking", "slots": {"dish_name": "鸡腿", "subtype": "dish"}, "missing_slots": []},
        ],
        "reply": None,
    })

    cooking_calls: list[str] = []

    async def fake_cooking_context(self, message, classification, knowledge, history):
        cooking_calls.append(message)
        return "【候选食谱】鸡腿"

    monkeypatch.setattr(AiChatService, "_cooking_context", fake_cooking_context)

    gateway = FakeStreamGateway(SETTINGS)
    monkeypatch.setattr(ai_service, "ModelGateway", lambda settings: gateway)

    async def fake_execute(body, trace_id):
        gateway.bodies.append(body)
        frames = stream_frames(token_chunk("鸡腿"))

        async def generator():
            for frame in frames:
                yield frame

        return generator()

    gateway.execute = fake_execute

    frames = [frame async for frame in svc.chat_stream("中午吃了200克米饭，晚上鸡腿怎么做")]

    assert cooking_calls, "复合消息里的做菜子请求被吞掉了"
    assert any(frame.startswith("event: action") for frame in frames), "记录卡仍要发给用户"
    assert "event: message\ndata: 鸡腿\n\n" in frames
    assert gateway.bodies[0]["model"] == "cooking-stream"
    # 用了模型就不该退额度。
    assert quota.refunded == 0


@pytest.mark.asyncio
async def test_future_exercise_plan_does_not_build_record_card(db, factory):
    """语义模型误判成 exercise_record 时，出卡前仍要拦住"还没发生"的运动。"""
    user = await make_user(db)
    svc = AiChatService(
        db,
        SETTINGS,
        user.id,
        conversation_service=ConversationService(db, SETTINGS, session_factory=factory),
        quota=FakeQuota(),
    )
    classification = {
        "intents": [
            {"intent": "exercise_record", "slots": {"exercise_name": "跑步", "duration_min": 30}, "missing_slots": []}
        ]
    }
    planned = await svc._build_response("我准备跑步30分钟", "好的", "c1", classification)
    assert "action" not in planned

    # 已完成的句子不能被这道兜底误伤（出卡还依赖用户档案，此处只断言判断本身）。
    assert is_future_plan("我跑完了30分钟") is False
    assert is_future_plan("我准备跑步30分钟") is True


@pytest.mark.asyncio
async def test_history_ingredients_do_not_disable_followup_rewrite(db, factory, monkeypatch) -> None:
    """语义模型会把上文食材塞进本句槽位；不能因此认为"这句自带食材"而跳过补全。

    「不放辣」的真实分类是 ingredients=[辣椒, 五花肉, 鸡腿]（来自历史）+ excluded=[辣椒]，
    若照槽位判断就会拿「不放辣」原句去检索，必然零命中。
    """
    user = await make_user(db)
    svc = AiChatService(db, SETTINGS, user.id)
    patch_classify(
        monkeypatch,
        {
            "intents": [
                {
                    "intent": "cooking",
                    "slots": {
                        "ingredients": ["辣椒", "五花肉", "鸡腿"],
                        "excluded_ingredients": ["辣椒"],
                        "subtype": "followup",
                    },
                }
            ]
        },
    )

    seen: dict = {}

    async def fake_rewrite(settings, message, history, trace_id="", *, force=False):
        seen["force"] = force
        return "红烧肉不放辣怎么做"

    monkeypatch.setattr(ai_service.query_rewriter, "rewrite_query", fake_rewrite)

    queries: list[str] = []

    async def recording_search(settings, query, top_k, user_id=None, *, domain=None):
        queries.append(query)
        return RagResult(
            answerable=True,
            hits=[
                RagHit(
                    chunk_id="recipe-hongshaorou-000",
                    document_id="recipe-hongshaorou",
                    title="红烧肉（家常焖烧）",
                    heading_path=("红烧肉（家常焖烧）",),
                    text="【食材】五花肉 500 克",
                    source_url="",
                    needs_review=True,
                    score=0.9,
                    vector_score=0.8,
                    rank=1,
                )
            ],
            rerank=None,
            took_ms=0,
            cache="miss",
        )

    monkeypatch.setattr(ai_service.knowledge_client, "search", recording_search)
    use_gateway(monkeypatch, [reply("红烧肉本身不辣。")])

    await svc.chat("不放辣")

    assert seen.get("force") is True, "槽位里的历史食材不能让追问跳过补全"
    assert queries == ["红烧肉不放辣怎么做"]


@pytest.mark.asyncio
async def test_rewritten_query_falls_back_to_original_when_empty(db, factory, monkeypatch) -> None:
    """补全会猜菜（把"不放辣"补成"宫保鸡丁不放辣"）；猜错零命中时要按原句再查一次。"""
    user = await make_user(db)
    svc = AiChatService(db, SETTINGS, user.id)
    patch_classify(
        monkeypatch,
        {"intents": [{"intent": "cooking", "slots": {"dish_name": "红烧肉", "subtype": "followup"}}]},
    )

    async def fake_rewrite(settings, message, history, trace_id="", *, force=False):
        return "宫保鸡丁不放辣怎么做"

    monkeypatch.setattr(ai_service.query_rewriter, "rewrite_query", fake_rewrite)

    queries: list[str] = []

    async def branching_search(settings, query, top_k, user_id=None, *, domain=None):
        queries.append(query)
        if query == "宫保鸡丁不放辣怎么做":
            return RagResult(answerable=False, hits=[], rerank=None, took_ms=0, cache="miss")
        return RagResult(
            answerable=True,
            hits=[
                RagHit(
                    chunk_id="cooking-pairing-guide-001",
                    document_id="cooking-pairing-guide",
                    title="常见食材搭配与替换", heading_path=("常见食材搭配与替换",),
                    text="不吃辣：干辣椒、小米椒直接省略，花椒可以保留提香。",
                    source_url="", needs_review=True, score=0.9, vector_score=0.7, rank=1,
                )
            ],
            rerank=None, took_ms=0, cache="miss",
        )

    monkeypatch.setattr(ai_service.knowledge_client, "search", branching_search)
    use_gateway(monkeypatch, [reply("不放辣就省掉辣椒。")])

    await svc.chat("不放辣")

    assert queries == ["宫保鸡丁不放辣怎么做", "不放辣"], "补全零命中后要用原句重试"


@pytest.mark.asyncio
async def test_rewrite_retries_with_dish_name_when_both_empty(db, factory, monkeypatch) -> None:
    """纯指代句补全后仍零命中时，用本句确认过的菜名兜底，避免"资料里没有"的误报。"""
    user = await make_user(db)
    svc = AiChatService(db, SETTINGS, user.id)
    patch_classify(
        monkeypatch,
        {"intents": [{"intent": "cooking", "slots": {"dish_name": "宫保鸡丁", "subtype": "followup"}}]},
    )

    async def fake_rewrite(settings, message, history, trace_id="", *, force=False):
        return "宫保鸡丁不放辣版怎么做"

    monkeypatch.setattr(ai_service.query_rewriter, "rewrite_query", fake_rewrite)

    queries: list[str] = []

    async def branching_search(settings, query, top_k, user_id=None, *, domain=None):
        queries.append(query)
        if query == "宫保鸡丁怎么做":
            return RagResult(
                answerable=True,
                hits=[
                    RagHit(
                        chunk_id="recipe-gongbaojiding-000",
                        document_id="recipe-gongbaojiding",
                        title="宫保鸡丁", heading_path=("宫保鸡丁",),
                        text="【食材】鸡腿肉 300 克", source_url="", needs_review=True,
                        score=0.9, vector_score=0.8, rank=1,
                    )
                ],
                rerank=None, took_ms=0, cache="miss",
            )
        return RagResult(answerable=False, hits=[], rerank=None, took_ms=0, cache="miss")

    monkeypatch.setattr(ai_service.knowledge_client, "search", branching_search)
    use_gateway(monkeypatch, [reply("宫保鸡丁做法如下。")])

    await svc.chat("第二道怎么做")

    assert queries == ["宫保鸡丁不放辣版怎么做", "第二道怎么做", "宫保鸡丁怎么做"]


@pytest.mark.asyncio
async def test_fill_amount_from_serving_silences_gram_question(db, factory) -> None:
    """「2 个鸡蛋」有份量映射时应直接能出卡，不能反过来问用户多少克。"""
    from decimal import Decimal

    from app.models.food import FoodServing

    user = await make_user(db)
    db.add(FoodItem(name="鸡蛋", category="protein", unit="个",
                    calorie_per_100g=Decimal("143"), status="active"))
    await db.flush()
    food = (await db.execute(select(FoodItem).where(FoodItem.name == "鸡蛋"))).scalar_one()
    db.add(FoodServing(food_item_id=food.id, serving_name="个", gram_weight=Decimal("50")))
    await db.flush()

    svc = AiChatService(db, SETTINGS, user.id)
    classification = {
        "intents": [
            {
                "intent": "food_record",
                "slots": {"food_name": "鸡蛋", "quantity": 2, "unit": "个"},
                "missing_slots": ["amount_g"],
            }
        ],
        "reply": "你说的「2个鸡蛋」大约有多少克？",
    }

    await svc._fill_amount_from_serving(classification)

    assert classification["intents"][0]["slots"]["amount_g"] == 100
    assert classification["intents"][0]["missing_slots"] == []
    assert clarification_reply(classification) is None, "换算出来后不该再追问克数"


@pytest.mark.asyncio
async def test_fill_amount_keeps_question_without_serving_mapping(db, factory) -> None:
    """没有份量映射就保持追问，不按经验值猜克重。"""
    from decimal import Decimal

    user = await make_user(db)
    db.add(FoodItem(name="燕麦片", category="grain", unit="克",
                    calorie_per_100g=Decimal("377"), status="active"))
    await db.flush()

    svc = AiChatService(db, SETTINGS, user.id)
    classification = {
        "intents": [
            {
                "intent": "food_record",
                "slots": {"food_name": "燕麦片", "quantity": 1, "unit": "碗"},
                "missing_slots": ["amount_g"],
            }
        ],
        "reply": "你说的「1碗燕麦片」大约有多少克？",
    }

    await svc._fill_amount_from_serving(classification)

    assert "amount_g" not in classification["intents"][0]["slots"]
    assert clarification_reply(classification) is not None


# ---------------- 复合意图：出卡之后继续回答 ----------------

_COOKING_AND_RECORD = {
    "intents": [
        {"intent": "food_record", "slots": {"food_name": "米饭", "amount_g": 200, "quantity": 200, "unit": "克"}, "missing_slots": []},
        {"intent": "cooking", "slots": {"dish_name": "鸡腿", "subtype": "dish"}, "missing_slots": []},
    ],
    "reply": None,
}


async def _fake_task_response(self, message, classification, conversation_id, *, task_id, expected_version):
    """替掉真实任务链：本组只验证编排顺序，不重复跑状态图。"""
    return {
        "reply": "请核对下方记录卡，确认后点击保存；目前尚未写入记录。",
        "conversationId": conversation_id,
        "action": "confirm_diet_record",
        "task": {"taskId": "diet:1", "taskType": "diet_record", "version": 1, "previewVersion": 1},
    }


@pytest.mark.asyncio
async def test_stream_task_card_does_not_swallow_cooking(db, factory, monkeypatch):
    """有记录卡也要把同句的做菜答完——开关开启时曾经只回一张卡。"""
    user = await make_user(db)
    svc = AiChatService(
        db, SETTINGS, user.id,
        conversation_service=ConversationService(db, SETTINGS, session_factory=factory),
        quota=FakeQuota(),
    )
    patch_classify(monkeypatch, _COOKING_AND_RECORD)
    monkeypatch.setattr(AiChatService, "_safe_diet_task_turn", _fake_task_response)

    async def fake_cooking_context(self, message, classification, knowledge, history):
        return "【候选食谱】鸡腿"

    monkeypatch.setattr(AiChatService, "_cooking_context", fake_cooking_context)

    gateway = FakeStreamGateway(SETTINGS)

    async def fake_execute(body, trace_id):
        gateway.bodies.append(body)
        frames = stream_frames(token_chunk("鸡腿做法"))

        async def generator():
            for frame in frames:
                yield frame

        return generator()

    gateway.execute = fake_execute
    monkeypatch.setattr(ai_service, "ModelGateway", lambda settings: gateway)

    frames = [frame async for frame in svc.chat_stream("中午吃了200克米饭，晚上鸡腿怎么做")]

    assert any(frame.startswith("event: action") for frame in frames), "记录卡必须发出"
    assert "event: message\ndata: 鸡腿做法\n\n" in frames, "同句的做菜回答不能被吞掉"
    assert frames[-1].startswith("event: done"), "两条都答完才收尾"
    # 卡未确认时不能让模型说"已记录"。
    assert "尚未写入" in gateway.bodies[0]["messages"][0]["content"]


@pytest.mark.asyncio
async def test_stream_pure_record_does_not_generate(db, factory, monkeypatch):
    """纯记录句仍然只回卡：通用化不能变成每次都多烧一次生成调用。"""
    user = await make_user(db)
    svc = AiChatService(
        db, SETTINGS, user.id,
        conversation_service=ConversationService(db, SETTINGS, session_factory=factory),
        quota=FakeQuota(),
    )
    patch_classify(monkeypatch, {
        "intents": [{"intent": "food_record", "slots": {"food_name": "米饭", "amount_g": 200}, "missing_slots": []}],
        "reply": None,
    })
    monkeypatch.setattr(AiChatService, "_safe_diet_task_turn", _fake_task_response)

    calls = use_gateway(monkeypatch, [AssertionError("纯记录不该调用生成模型")])
    frames = [frame async for frame in svc.chat_stream("吃了200克米饭")]

    assert calls == []
    assert any(frame.startswith("event: action") for frame in frames)


@pytest.mark.asyncio
async def test_nonstream_task_card_keeps_answer(db, factory, monkeypatch):
    """非流式同样要合并：卡片在前、正文在后，并且不再走旧预览（否则两张卡）。"""
    user = await make_user(db)
    svc = AiChatService(
        db, SETTINGS, user.id,
        conversation_service=ConversationService(db, SETTINGS, session_factory=factory),
        quota=FakeQuota(),
    )
    patch_classify(monkeypatch, _COOKING_AND_RECORD)
    monkeypatch.setattr(AiChatService, "_safe_diet_task_turn", _fake_task_response)

    async def fake_cooking_context(self, message, classification, knowledge, history):
        return "【候选食谱】鸡腿"

    monkeypatch.setattr(AiChatService, "_cooking_context", fake_cooking_context)
    use_gateway(monkeypatch, [{"choices": [{"message": {"content": "鸡腿先腌后煎。"}}]}])

    result = await svc.chat("中午吃了200克米饭，晚上鸡腿怎么做")

    assert result["action"] == "confirm_diet_record"
    assert "鸡腿先腌后煎" in result["reply"]
    assert result["reply"].index("请核对下方记录卡") < result["reply"].index("鸡腿先腌后煎")


def test_double_action_is_disclosed_not_dropped():
    """一句话里两个动作：本轮只处理一个，另一个必须点名，不能静默丢。"""
    classification = {
        "intents": [
            {"intent": "food_record", "slots": {"food_name": "米饭", "amount_g": 200}, "missing_slots": []},
            {"intent": "exercise_record", "slots": {"exercise_name": "跑步", "duration_min": 30}, "missing_slots": []},
        ],
        "notes": [],
    }

    from app.services.ai_service import _annotate_pending_action

    # 运动出卡时，未处理的必须是饮食；反过来也一样，不能自相矛盾。
    exercise_card = _annotate_pending_action(
        {"reply": "请核对下方记录卡。", "task": {"taskType": "exercise_record"}}, classification
    )
    assert "米饭200克" in exercise_card["reply"]

    diet_card = _annotate_pending_action(
        {"reply": "请核对下方记录卡。", "task": {"taskType": "diet_record"}}, classification
    )
    assert "跑步30分钟" in diet_card["reply"]
    assert "请核对下方记录卡。" in diet_card["reply"]


def test_pending_supplement_counts_as_answerable():
    """规则漏了第二个诉求时要继续答；补不出来最多多说一句，不能直接收尾。"""
    from app.services.ai_service import has_answerable_intent

    assert has_answerable_intent(
        {"intents": [{"intent": "exercise_record"}], "pending_supplement": ["减脂期间晚饭吃什么好"]}
    )
    assert not has_answerable_intent({"intents": [{"intent": "exercise_record"}], "pending_supplement": []})


# ---------------- 数据查询分支（text-to-SQL）----------------
# 开关默认关闭，所以这里用桩替换 TextToSqlService：只钉"结果怎么回到前端"，
# 生成与隔离由 tests/test_text_to_sql_* 覆盖。


class FakeDataQueryService:
    calls = 0

    @staticmethod
    def handles(message: str) -> bool:
        return True

    def __init__(self, settings, user_id: int) -> None:
        self.user_id = user_id

    async def answer(self, message: str, *, stats: dict | None = None) -> dict:
        FakeDataQueryService.calls += 1
        if stats is not None:
            # 真实服务在出参里回填指标；桩也要回填，否则追踪断言测的是空字典。
            stats.update(
                {
                    "kind": "query",
                    "status": "ok",
                    "catalogVersion": "test",
                    "promptVersion": "v1",
                    "rowCount": 1,
                    "generateMs": 120,
                    "executeMs": 8,
                    "tables": "analytics_diet",
                }
            )
        return {
            "reply": "上个月共 7 天有记录，10-29 最高。",
            "dataResult": {
                "status": "ok",
                "columns": [{"key": "record_date", "title": "日期", "role": "date", "unit": None}],
                "rows": [{"record_date": "2026-10-29"}],
                "rowCount": 1,
                "truncated": False,
                "chart": None,
                "assumptions": ["左闭右开"],
                "queryId": "test",
            },
            "dataQuery": {"catalogVersion": "test", "tables": ["analytics_diet"]},
        }


def enable_data_query(monkeypatch) -> None:
    monkeypatch.setattr(ai_service, "TextToSqlService", FakeDataQueryService)
    monkeypatch.setattr(ai_service.text_to_sql, "available", lambda settings: True)


@pytest.mark.asyncio
async def test_data_query_returns_structured_result(db, factory, monkeypatch) -> None:
    user = await make_user(db)
    patch_classify(monkeypatch, {"intents": [{"intent": "out_of_scope"}]})
    enable_data_query(monkeypatch)
    svc = AiChatService(
        db,
        SETTINGS,
        user.id,
        conversation_service=ConversationService(db, SETTINGS, session_factory=factory),
        quota=FakeQuota(),
    )

    result = await svc.chat("上个月我哪天的热量最高")

    assert result["dataResult"]["status"] == "ok"
    assert result["dataQuery"]["catalogVersion"] == "test"
    assert result["reply"].startswith("上个月共 7 天")
    rows = await ConversationService(db, SETTINGS, session_factory=factory).recent_messages(user.id, 10)
    assert [row.role for row in rows] == ["user", "assistant"]


@pytest.mark.asyncio
async def test_data_query_uses_separate_daily_quota(db, factory, monkeypatch) -> None:
    """数据查询扣自己的 20 次/天，不动聊天的 50 次；出了表格就不退。"""
    user = await make_user(db)
    patch_classify(monkeypatch, {"intents": [{"intent": "out_of_scope"}]})
    enable_data_query(monkeypatch)
    quota = FakeQuota()
    svc = AiChatService(
        db,
        SETTINGS,
        user.id,
        conversation_service=ConversationService(db, SETTINGS, session_factory=factory),
        quota=quota,
    )

    await svc.chat("上个月我哪天的热量最高")

    assert quota.acquired == 1, "聊天额度仍然扣一次"
    assert quota.data_acquired == 1, "数据额度也要扣一次"
    assert quota.data_refunded == 0, "已经出了表格，不该退还"


@pytest.mark.asyncio
async def test_data_query_refunds_when_model_declines(db, factory, monkeypatch) -> None:
    """模型判定"这不是查数据"时回落到普通聊天，数据额度必须退还。"""

    class DecliningService(FakeDataQueryService):
        async def answer(self, message: str, *, stats: dict | None = None):
            return None

    user = await make_user(db)
    patch_classify(monkeypatch, {"intents": [{"intent": "out_of_scope"}]})
    monkeypatch.setattr(ai_service, "TextToSqlService", DecliningService)
    monkeypatch.setattr(ai_service.text_to_sql, "available", lambda settings: True)
    quota = FakeQuota()
    svc = AiChatService(
        db,
        SETTINGS,
        user.id,
        conversation_service=ConversationService(db, SETTINGS, session_factory=factory),
        quota=quota,
    )

    await svc.chat("上个月我哪天的热量最高")

    assert quota.data_acquired == 1
    assert quota.data_refunded == 1, "没出表格就要退还，否则用户被白扣一次"


@pytest.mark.asyncio
async def test_data_query_emits_data_result_frame_before_text(db, factory, monkeypatch) -> None:
    user = await make_user(db)
    patch_classify(monkeypatch, {"intents": [{"intent": "out_of_scope"}]})
    enable_data_query(monkeypatch)
    svc = AiChatService(
        db,
        SETTINGS,
        user.id,
        conversation_service=ConversationService(db, SETTINGS, session_factory=factory),
        quota=FakeQuota(),
    )

    frames = [frame async for frame in svc.chat_stream("上个月我哪天的热量最高")]
    text = "".join(frames)

    assert "event: data_result" in text
    # 结果事件必须先于正文：前端先拿到表格，再等到一句话解读。
    assert text.index("event: data_result") < text.index("event: message")
    assert text.strip().endswith("data: " + str(default_conversation_id(user.id))) or "event: done" in text

# ---------------- 变更分支（M4 受控写操作）----------------
# 与数据查询同一思路：这里只钉"预览卡怎么回到前端"，生成/确认/幂等由
# tests/test_text_to_sql_change_*.py 覆盖。


class FakeChangeService:
    calls = 0

    @staticmethod
    def handles(message: str) -> bool:
        return True

    def __init__(self, db, settings, user_id, *, conversation_id=None):
        self.user_id = user_id
        self.conversation_id = conversation_id

    async def plan(self, message: str, *, stats: dict | None = None) -> dict:
        FakeChangeService.calls += 1
        if stats is not None:
            stats.update({"kind": "change", "status": "planned", "rowCount": 1})
        return {
            "reply": "找到 1 条匹配的记录，确认后会把份量改为 200g。",
            "changePreview": {
                "changeId": "dc_test",
                "action": "update",
                "status": "PENDING",
                "expiresAt": "2026-11-29T20:00:00",
                "itemCount": 1,
                "items": [
                    {
                        "recordId": 7,
                        "recordDate": "2026-11-26",
                        "mealType": "午餐",
                        "foodName": "米饭",
                        "quantityG": 150.0,
                        "kcal": 174.0,
                        "fields": [
                            {"key": "quantity_g", "title": "份量", "unit": "g",
                             "before": 150.0, "after": 200.0}
                        ],
                        "after": {"quantityG": 200.0, "kcal": 232.0},
                    }
                ],
                "kcalDelta": 58.0,
                "assumptions": ["按 11-26 午餐理解"],
                "warnings": [],
            },
            "dataChange": {"changeId": "dc_test", "action": "update", "catalogVersion": "test"},
        }


def enable_change(monkeypatch) -> None:
    monkeypatch.setattr(ai_service, "DietChangeService", FakeChangeService)
    monkeypatch.setattr(ai_service.diet_change, "available", lambda settings: True)


@pytest.mark.asyncio
async def test_change_preview_is_returned_and_persisted(db, factory, monkeypatch) -> None:
    user = await make_user(db)
    patch_classify(monkeypatch, {"intents": [{"intent": "out_of_scope"}]})
    enable_change(monkeypatch)
    svc = AiChatService(
        db,
        SETTINGS,
        user.id,
        conversation_service=ConversationService(db, SETTINGS, session_factory=factory),
        quota=FakeQuota(),
    )

    result = await svc.chat("把昨天午饭的米饭改成 200 克")

    assert result["changePreview"]["changeId"] == "dc_test"
    assert result["dataChange"]["action"] == "update"
    rows = await ConversationService(db, SETTINGS, session_factory=factory).recent_messages(user.id, 10)
    # 预览卡随消息一起落库，刷新后还能渲染；正文不写"已修改"。
    assert rows[-1].change_preview is not None
    assert "已更新" not in result["reply"]


@pytest.mark.asyncio
async def test_change_branch_skips_record_card(db, factory, monkeypatch) -> None:
    """"改"一句不应该同时出一张"新建记录"卡。"""
    user = await make_user(db)
    patch_classify(monkeypatch, {"intents": [{"intent": "diet_record"}]})
    enable_change(monkeypatch)

    async def boom(*args, **kwargs):
        raise AssertionError("变更分支命中后不该再进记录任务")

    monkeypatch.setattr(AiChatService, "_safe_diet_task_turn", boom)
    svc = AiChatService(
        db,
        SETTINGS,
        user.id,
        conversation_service=ConversationService(db, SETTINGS, session_factory=factory),
        quota=FakeQuota(),
    )

    result = await svc.chat("把昨天午饭的米饭改成 200 克")

    assert result["changePreview"]["changeId"] == "dc_test"


@pytest.mark.asyncio
async def test_change_preview_emits_frame_before_text(db, factory, monkeypatch) -> None:
    user = await make_user(db)
    patch_classify(monkeypatch, {"intents": [{"intent": "out_of_scope"}]})
    enable_change(monkeypatch)
    svc = AiChatService(
        db,
        SETTINGS,
        user.id,
        conversation_service=ConversationService(db, SETTINGS, session_factory=factory),
        quota=FakeQuota(),
    )

    frames = [frame async for frame in svc.chat_stream("把昨天午饭的米饭改成 200 克")]
    text = "".join(frames)

    assert "event: change_preview" in text
    assert text.index("event: change_preview") < text.index("event: message")

@pytest.mark.asyncio
async def test_data_query_trace_records_stage_metrics(db, factory, monkeypatch) -> None:
    """M5 依赖 trace 回答"慢在生成还是执行"，所以这些字段必须真的落库。"""
    user = await make_user(db)
    patch_classify(monkeypatch, {"intents": [{"intent": "out_of_scope"}]})
    enable_data_query(monkeypatch)
    svc = AiChatService(
        db,
        SETTINGS,
        user.id,
        conversation_service=ConversationService(db, SETTINGS, session_factory=factory),
        quota=FakeQuota(),
    )

    await svc.chat("上个月我哪天的热量最高")

    trace = await db.scalar(select(AiChatTrace))
    assert trace is not None
    assert trace.data_kind == "query"
    assert trace.data_status == "ok"
    assert trace.catalog_version == "test"
    assert trace.prompt_version == "v1"
    assert trace.row_count == 1
    assert trace.generate_ms == 120
    assert trace.execute_ms == 8
    assert trace.data_tables == "analytics_diet"
    assert trace.failure_code is None


@pytest.mark.asyncio
async def test_stream_data_query_writes_trace(db, factory, monkeypatch) -> None:
    """前端全走 SSE：流式分支不写追踪等于运维表里没有真实流量。"""
    user = await make_user(db)
    patch_classify(monkeypatch, {"intents": [{"intent": "out_of_scope"}]})
    enable_data_query(monkeypatch)
    svc = AiChatService(
        db,
        SETTINGS,
        user.id,
        conversation_service=ConversationService(db, SETTINGS, session_factory=factory),
        quota=FakeQuota(),
    )

    frames = [frame async for frame in svc.chat_stream("上个月我哪天的热量最高")]
    assert "event: data_result" in "".join(frames)

    trace = await db.scalar(select(AiChatTrace))
    assert trace is not None
    assert trace.data_kind == "query"
    assert trace.row_count == 1


def test_chat_prompt_never_promises_absent_card():
    """实测缺陷：没有预览卡时，模型仍按提示词说『请核对记录卡』。"""
    from app.prompts.scenarios import CHAT_PROMPT, SCENARIOS

    assert "没有卡就禁止说这两句" in CHAT_PROMPT
    assert "还不能直接改已保存记录" in CHAT_PROMPT
    assert SCENARIOS["diary-chat"].version == "v5"
    assert "禁止出现「在 App 的记录里」" in CHAT_PROMPT
