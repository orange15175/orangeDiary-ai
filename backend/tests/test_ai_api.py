"""AI 助手 HTTP 契约测试。

重点不在"能不能聊"，而在几个前端会直接踩到的边界：

- 未登录取历史必须 401（Java 的拦截器先于控制器）。
- 消息为空 / 超长必须 400 且文案是中文原文——422 会让前端把它当成系统错误弹窗。
- 流式响应的 `Content-Type` 必须带 `charset=utf-8`；少了它中文 token 会被按
  ISO-8859-1 解成问号，而且只在流式出现。
- `FEATURES_AI_CHAT_ENABLED=false` 时三个端点都 404，与 Java 的
  `@ConditionalOnProperty` 一致。
"""
from __future__ import annotations

import base64
import json
import re
from decimal import Decimal

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.api.auth import get_auth_service
from app.config import Settings
from app.db.base import Base
from app.db.session import get_session
from app.dependencies import get_session_store, get_settings
from app.main import create_app
from app.models.food import FoodItem
from app.services import ai_service
from app.services.auth_service import AuthService
from app.services.auth_session import InMemoryAuthSessionStore


def build_settings(**overrides) -> Settings:
    base = Settings(
        deepseek_api_key="test",
        deepseek_base_url="https://example.invalid",
        deepseek_model="test-model",
        deepseek_timeout_seconds=1.0,
        deepseek_input_price_per_million=0.0,
        deepseek_output_price_per_million=0.0,
        jwt_secret=base64.b64encode(b"ai-api-secret-key-32-bytes!!").decode("ascii"),
    )
    for key, value in overrides.items():
        object.__setattr__(base, key, value)
    return base


@pytest_asyncio.fixture
async def context():
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    session = factory()
    store = InMemoryAuthSessionStore()
    settings = build_settings()

    session.add(
        FoodItem(
            name="米饭",
            category="谷物",
            unit="g",
            calorie_per_100g=Decimal("116.00"),
            protein_per_100g=Decimal("2.60"),
            fat_per_100g=Decimal("0.30"),
            carb_per_100g=Decimal("25.90"),
            status="active",
        )
    )
    await session.commit()

    app = create_app()
    app.dependency_overrides[get_auth_service] = lambda: AuthService(session, store, settings)
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_session_store] = lambda: store

    async def _session_override():
        yield session

    app.dependency_overrides[get_session] = _session_override

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        # 个别用例要直接造数据（比如带结果快照的历史消息），把 session 挂出来。
        http.db_session = session
        yield http

    await session.close()
    await engine.dispose()


@pytest_asyncio.fixture
async def headers(context):
    http = context
    body = {
        "username": "AI橙子",
        "email": "ai-api@example.com",
        "password": "orange123",
        "confirmPassword": "orange123",
    }
    await http.post("/api/auth/register", json=body)
    tokens = (
        await http.post(
            "/api/auth/login", json={"account": "ai-api@example.com", "password": "orange123"}
        )
    ).json()["data"]
    return {"Authorization": f"Bearer {tokens['token']}"}


def use_text_model(monkeypatch, text: str = "建议多吃蔬菜。") -> list[dict]:
    calls: list[dict] = []

    class Gateway:
        def __init__(self, settings) -> None:
            pass

        async def execute(self, body, trace_id):
            calls.append(body)
            return {"choices": [{"message": {"content": text}}]}

    monkeypatch.setattr(ai_service, "ModelGateway", Gateway)
    return calls


def use_stream_model(monkeypatch, tokens: list[str]) -> None:
    class Gateway:
        def __init__(self, settings) -> None:
            pass

        async def execute(self, body, trace_id):
            frames = [
                "data: " + json.dumps({"choices": [{"delta": {"content": token}}]}, ensure_ascii=False) + "\n\n"
                for token in tokens
            ] + ["data: [DONE]\n\n"]

            async def generator():
                for frame in frames:
                    yield frame

            return generator()

    monkeypatch.setattr(ai_service, "ModelGateway", Gateway)


# ---------------- 鉴权与校验 ----------------


@pytest.mark.asyncio
async def test_chat_requires_login(context):
    response = await context.post("/api/ai/chat", json={"message": "你好"})
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_history_requires_login(context):
    response = await context.get("/api/ai/conversation/messages")
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_blank_message_returns_400(context, headers):
    response = await context.post("/api/ai/chat", headers=headers, json={"message": "   "})
    assert response.status_code == 400
    assert response.json()["message"] == "消息内容不能为空"


@pytest.mark.asyncio
async def test_too_long_message_returns_400(context, headers):
    response = await context.post("/api/ai/chat", headers=headers, json={"message": "字" * 4001})
    assert response.status_code == 400
    assert response.json()["message"] == "消息内容不能超过4000个字符"


@pytest.mark.asyncio
async def test_disabled_feature_returns_404(context, headers, monkeypatch):
    app = context._transport.app  # type: ignore[attr-defined]
    app.dependency_overrides[get_settings] = lambda: build_settings(ai_chat_enabled=False)

    response = await context.post("/api/ai/chat", headers=headers, json={"message": "你好"})
    assert response.status_code == 404

    history = await context.get("/api/ai/conversation/messages", headers=headers)
    assert history.status_code == 404


# ---------------- 非流式 ----------------


@pytest.mark.asyncio
async def test_chat_returns_reply_and_conversation_id(context, headers, monkeypatch):
    use_text_model(monkeypatch, "今天还可以吃 300 千卡。")

    response = await context.post(
        "/api/ai/chat", headers=headers, json={"message": "我今天还能吃多少"}
    )

    assert response.status_code == 200
    body = response.json()
    assert body["code"] == 0
    assert body["data"]["reply"] == "今天还可以吃 300 千卡。"
    # 会话 ID 是用户 ID 派生的 UUID v3，格式固定 36 位。
    assert re.fullmatch(r"[0-9a-f-]{36}", body["data"]["conversationId"])
    assert body["data"]["knowledgeStatus"] == "skipped"


@pytest.mark.asyncio
async def test_deprecated_conversation_id_is_ignored(context, headers, monkeypatch):
    """老前端仍会带 conversationId，不能因此 400，也不能用它换会话。"""
    use_text_model(monkeypatch, "好的。")

    response = await context.post(
        "/api/ai/chat",
        headers=headers,
        json={"message": "你好", "conversationId": "legacy-session-id"},
    )

    assert response.status_code == 200
    assert response.json()["data"]["conversationId"] != "legacy-session-id"


@pytest.mark.asyncio
async def test_model_failure_returns_502(context, headers, monkeypatch):
    class Broken:
        def __init__(self, settings) -> None:
            pass

        async def execute(self, body, trace_id):
            raise ai_service.ModelFailure("upstream_timeout", 504)

    monkeypatch.setattr(ai_service, "ModelGateway", Broken)

    response = await context.post("/api/ai/chat", headers=headers, json={"message": "你好"})

    assert response.status_code == 502
    assert response.json()["message"] == "AI 服务调用失败"


@pytest.mark.asyncio
async def test_diet_preview_is_json_serializable(context, headers, monkeypatch):
    """预览里的 Decimal 必须能被编码成 JSON 数字，否则前端拿到 500。"""
    use_text_model(monkeypatch, "已找到米饭，请确认。")

    response = await context.post(
        "/api/ai/chat", headers=headers, json={"message": "我吃了 150 克米饭"}
    )

    assert response.status_code == 200
    preview = response.json()["data"]["recordPreview"]
    assert preview["quantityG"] == 150
    assert preview["candidates"][0]["name"] == "米饭"
    assert preview["selectedFoodId"] == preview["candidates"][0]["id"]


# ---------------- 历史 ----------------


@pytest.mark.asyncio
async def test_history_starts_empty(context, headers):
    response = await context.get("/api/ai/conversation/messages", headers=headers)
    assert response.status_code == 200
    assert response.json()["data"] == []


@pytest.mark.asyncio
async def test_history_returns_role_content_and_time(context, headers, monkeypatch):
    use_text_model(monkeypatch, "建议多喝水。")
    await context.post("/api/ai/chat", headers=headers, json={"message": "你好"})

    response = await context.get("/api/ai/conversation/messages", headers=headers)

    rows = response.json()["data"]
    assert [row["role"] for row in rows] == ["user", "assistant"]
    assert rows[0]["content"] == "你好"
    assert rows[1]["content"] == "建议多喝水。"
    # Java LocalDateTime.toString 形态：日期 + T + 时分，秒为 0 时省略。
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(:\d{2}(\.\d{1,6})?)?", rows[0]["createdAt"])


@pytest.mark.asyncio
async def test_history_limit_is_clamped(context, headers, monkeypatch):
    use_text_model(monkeypatch, "好")
    await context.post("/api/ai/chat", headers=headers, json={"message": "你好"})

    response = await context.get("/api/ai/conversation/messages?limit=0", headers=headers)
    assert len(response.json()["data"]) == 1


@pytest.mark.asyncio
async def test_history_omitted_result_carries_summary_and_can_be_fetched(
    context, headers, monkeypatch
):
    """预算外的大表：历史里给摘要（几行几列），完整内容按需单独取。

    以前超预算只回一个 dataResultOmitted=true，前端只能显示"未随历史加载"，
    用户看到的是"数据丢了"。摘要 + 单独接口让"丢了"变成"点开加载"。
    """
    from sqlalchemy import select

    from app.api import ai as ai_api
    from app.models.ai import AiConversation, AiConversationMessage
    from app.models.user import User
    from app.services.ai_conversation import default_conversation_id

    session = context.db_session
    user = await session.scalar(select(User).where(User.email == "ai-api@example.com"))
    # 历史接口只认默认会话，自造会话要挂到同一个 conversation_id 上才查得到。
    conv = AiConversation(user_id=user.id, conversation_id=default_conversation_id(user.id))
    session.add(conv)
    await session.commit()

    payload = {
        "status": "ok",
        "columns": [{"key": "record_date", "title": "日期", "type": "date"}],
        "rows": [{"record_date": "2026-10-01"}, {"record_date": "2026-10-02"}],
        "rowCount": 2,
        "truncated": False,
    }
    message = AiConversationMessage(
        conversation_id=conv.id,
        message_sequence=1,
        role="assistant",
        content="查到了两天的记录",
        data_result=json.dumps(payload, ensure_ascii=False),
    )
    session.add(message)
    await session.commit()

    # 预算压到 0：任何非空结果都会被判"超预算"。
    monkeypatch.setattr(ai_api, "_HISTORY_DATA_RESULT_BUDGET", 0)

    rows = (await context.get("/api/ai/conversation/messages", headers=headers)).json()["data"]
    target = next((row for row in rows if row["messageId"] == message.id), None)
    assert target is not None, rows
    assert target["dataResult"] is None
    assert target["dataResultOmitted"] is True
    assert target["dataSummary"] == {
        "status": "ok",
        "rowCount": 2,
        "columnCount": 1,
        "truncated": False,
    }

    detail = await context.get(
        f"/api/ai/conversation/messages/{message.id}/result", headers=headers
    )
    assert detail.status_code == 200
    assert detail.json()["data"]["rowCount"] == 2


@pytest.mark.asyncio
async def test_message_result_is_404_for_unknown_id(context, headers):
    """别人的/不存在的消息一律 404：不暴露这条消息是否存在。"""
    response = await context.get("/api/ai/conversation/messages/999999/result", headers=headers)
    assert response.status_code == 404


# ---------------- 流式 ----------------


@pytest.mark.asyncio
async def test_stream_returns_sse_with_utf8_charset(context, headers, monkeypatch):
    use_stream_model(monkeypatch, ["控制", "钠的摄入"])

    response = await context.post(
        "/api/ai/chat/stream", headers=headers, json={"message": "怎么控制钠"}
    )

    assert response.status_code == 200
    content_type = response.headers["content-type"]
    # 少了 charset，代理会按 ISO-8859-1 解中文，变成问号。
    assert "text/event-stream" in content_type
    assert "charset=utf-8" in content_type.lower()
    body = response.text
    assert "event: message\ndata: 控制\n\n" in body
    assert "event: message\ndata: 钠的摄入\n\n" in body
    assert "event: done" in body


@pytest.mark.asyncio
async def test_stream_clarification_has_no_model_call(context, headers, monkeypatch):
    calls = use_text_model(monkeypatch)

    response = await context.post(
        "/api/ai/chat/stream", headers=headers, json={"message": "我吃了碗面条"}
    )

    body = response.text
    assert "event: message" in body
    assert "大约有多少克" in body or "大约吃了多少克" in body
    assert calls == []


# ---------------- 数据查询结果的历史恢复（M3）----------------


def use_data_query(monkeypatch) -> None:
    """把 text-to-SQL 换成立即返回的桩，只验证"结果怎么进历史"。

    真实的生成/校验/隔离由 tests/test_text_to_sql_* 覆盖，这里不重复。
    """

    class FakeService:
        @staticmethod
        def handles(message: str) -> bool:
            return True

        def __init__(self, settings, user_id: int) -> None:
            self.user_id = user_id

        async def answer(self, message: str, *, stats: dict | None = None) -> dict:
            return {
                "reply": "10-29 最高，1487 kcal。",
                "dataResult": {
                    "status": "ok",
                    "columns": [
                        {"key": "record_date", "title": "日期", "role": "date", "unit": None},
                        {"key": "kcal", "title": "热量", "role": "number", "unit": "kcal"},
                    ],
                    "rows": [{"record_date": "2026-10-29", "kcal": 1487.35}],
                    "rowCount": 1,
                    "truncated": False,
                    "chart": None,
                    "assumptions": ["左闭右开"],
                    "queryId": "stub",
                },
                "dataQuery": {"catalogVersion": "test", "tables": ["analytics_diet"]},
            }

    monkeypatch.setattr(ai_service, "TextToSqlService", FakeService)
    monkeypatch.setattr(ai_service.text_to_sql, "available", lambda settings: True)


@pytest.mark.asyncio
async def test_history_restores_data_result(context, headers, monkeypatch):
    """刷新页面后历史里必须还有那张表，而不是只剩一句"10-29 最高"。"""
    use_text_model(monkeypatch, "{}")
    use_data_query(monkeypatch)

    response = await context.post(
        "/api/ai/chat", headers=headers, json={"message": "上个月我哪天的热量最高"}
    )
    assert response.status_code == 200
    assert response.json()["data"]["dataResult"]["rowCount"] == 1

    history = await context.get("/api/ai/conversation/messages", headers=headers)
    rows = history.json()["data"]

    assert [row["role"] for row in rows] == ["user", "assistant"]
    # 用户消息不带结果，助手消息带；普通回答这一列是 null。
    assert rows[0]["dataResult"] is None
    restored = rows[1]["dataResult"]
    assert restored["rows"][0]["record_date"] == "2026-10-29"
    assert restored["columns"][1]["unit"] == "kcal"


def test_history_data_result_budget_keeps_newest_tables():
    """预算按"新→旧"发，超出的旧结果标成 omitted，不能让整页历史变慢。"""
    from types import SimpleNamespace

    from app.api import ai as ai_api

    big = '{"rows":[{"pad":"' + "x" * 600_000 + '"}]}'
    row = lambda raw: SimpleNamespace(data_result=raw, id=1)  # noqa: E731
    rows = [row(big), row(None), row(big), row(big)]

    resolved = ai_api._history_data_results(rows)

    # 三条 600KB 的结果，预算 1.5MB 只够最新的两条；最旧的一条被略过。
    assert [item[1] for item in resolved] == [True, False, False, False]
    assert resolved[-1][0] is not None and resolved[-2][0] is not None
    assert resolved[0][0] is None

# ---------------- 受控写操作：确认/取消与历史恢复 ----------------


def use_diet_change(monkeypatch, status: str = "PENDING") -> None:
    """把变更分支换成立即出卡，并把变更单写成指定状态。"""

    class FakeChangeService:
        @staticmethod
        def handles(message: str) -> bool:
            return True

        def __init__(self, db, settings, user_id, *, conversation_id=None):
            self.db = db
            self.user_id = user_id

        async def plan(self, message: str, *, stats: dict | None = None) -> dict:
            from app.models.ai_change import AiDietChange

            change = AiDietChange(
                change_id="dc_api",
                user_id=self.user_id,
                action="update",
                status=status,
                plan_json={"items": [], "assumptions": []},
                expires_at=__import__("datetime").datetime(2030, 1, 1),
            )
            self.db.add(change)
            await self.db.commit()
            return {
                "reply": "找到 1 条匹配的记录，确认后会删除。",
                "changePreview": {
                    "changeId": "dc_api",
                    "action": "delete",
                    "status": "PENDING",
                    "expiresAt": "2030-01-01T00:00:00",
                    "itemCount": 1,
                    "items": [],
                    "kcalDelta": None,
                    "assumptions": [],
                    "warnings": ["删除后无法恢复，需要重新记录"],
                },
                "dataChange": {"changeId": "dc_api", "action": "delete"},
            }

    monkeypatch.setattr(ai_service, "DietChangeService", FakeChangeService)
    monkeypatch.setattr(ai_service.diet_change, "available", lambda settings: True)


@pytest.mark.asyncio
async def test_history_restores_change_preview_with_real_status(context, headers, monkeypatch):
    """历史里的卡片状态要跟变更单走，不能相信快照里写死的 PENDING。"""
    use_text_model(monkeypatch, "{}")
    use_diet_change(monkeypatch, status="APPLIED")

    await context.post("/api/ai/chat", headers=headers, json={"message": "删掉昨天的午餐"})
    history = await context.get("/api/ai/conversation/messages", headers=headers)
    rows = history.json()["data"]

    assert rows[1]["changePreview"]["changeId"] == "dc_api"
    assert rows[1]["changePreview"]["status"] == "APPLIED"
    assert rows[1]["changePreview"]["warnings"]


@pytest.mark.asyncio
async def test_history_change_preview_of_replaced_change_is_expired(context, headers, monkeypatch):
    from types import SimpleNamespace

    from app.api import ai as ai_api

    class EmptyDB:
        async def execute(self, statement):
            class Rows:
                def all(self):
                    return []

            return Rows()

    raw = '{"changeId":"dc_missing","status":"PENDING","items":[]}'
    previews = await ai_api._history_change_previews(
        [SimpleNamespace(change_preview=raw)], EmptyDB()
    )
    # 变更单查不到时按已过期处理：不给一个点下去必然失败的按钮。
    assert previews[0]["status"] == "EXPIRED"


@pytest.mark.asyncio
async def test_change_endpoints_404_when_flag_off(context, headers):
    """默认关闭时路径不存在，前端不需要额外分支。"""
    response = await context.post("/api/ai/diet-change/dc_api/confirm", headers=headers)
    assert response.status_code == 404


@pytest.mark.asyncio
async def test_confirm_endpoint_delegates_and_returns_result(context, headers, monkeypatch):
    from app.api import ai as ai_api

    class FakeService:
        def __init__(self, db, settings, user_id):
            self.calls = []

        async def confirm(self, change_id):
            self.calls.append(change_id)
            return {"changeId": change_id, "status": "APPLIED", "appliedCount": 1}

    monkeypatch.setattr(ai_api, "DietChangeService", FakeService)
    monkeypatch.setattr(ai_api.change_service, "available", lambda settings: True)

    response = await context.post("/api/ai/diet-change/dc_api/confirm", headers=headers)

    assert response.status_code == 200
    assert response.json()["data"]["status"] == "APPLIED"


@pytest.mark.asyncio
async def test_cancel_endpoint_returns_status(context, headers, monkeypatch):
    from app.api import ai as ai_api

    class FakeService:
        def __init__(self, db, settings, user_id):
            pass

        async def cancel(self, change_id):
            return {"changeId": change_id, "status": "CANCELLED"}

    monkeypatch.setattr(ai_api, "DietChangeService", FakeService)
    monkeypatch.setattr(ai_api.change_service, "available", lambda settings: True)

    response = await context.post("/api/ai/diet-change/dc_api/cancel", headers=headers)

    assert response.status_code == 200
    assert response.json()["data"]["status"] == "CANCELLED"
