"""意图识别：规则优先，语义模型兜底。

单进程之后，这条链路有两个调用方——内部 HTTP 接口（`/internal/ai/v2/classify`，
保留给运维脚本与灰度对比）和聊天编排（`/api/ai/chat`）。两边必须拿到**逐字相同**的
结果，否则会出现"接口说缺克数、聊天却没追问"这种自相矛盾的表现。所以把逻辑放在
这里，接口只负责鉴权与状态码。

复合句（"吃了200克米饭，再查鸡蛋热量"）分三步走：
1. 规则层按分句识别并合并，单句行为与之前完全一致；
2. 仍有整句没被规则认出来时，才对**那一句**补一次语义分类（有闸门、有超时）；
3. 补充结果只做加法：不接受 clarification、不接受带缺参的猜测。
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from app.config import Settings
from app.services.intent_result import IntentResult
from app.services.intent_router import (
    analyze_intents,
    build_clarification,
    clarification_for_slots,
)
from app.services.intent_validator import (
    MAX_SEMANTIC_INTENTS,
    normalize_semantic_batch,
    parse_semantic_json,
)
from app.services.model_gateway import ModelGateway

log = logging.getLogger("orange-diary-ai.intent")

# 语义补充只在这类分句上触发：句子里确实在提要求，而不是随口一句。
_SUPPLEMENT_MARKERS = (
    "吗", "呢", "多少", "怎么", "如何", "推荐", "应该", "能不能", "可不可以",
    "帮我", "查", "记", "吃", "喝", "跑", "练", "重", "热量", "做法", "减",
)
# 一次补充分类最多等这么久。它发生在"卡片已经给用户看过"之后，
# 所以可以比意图识别本身更耐心；仍要有上限，不能让用户干等。
_SUPPLEMENT_TIMEOUT = 6.0
# 合并后的意图上限；再多也不该在一条消息里处理完。
MAX_MERGED_INTENTS = 4


def _intent_payload(result) -> dict:
    """规则与语义路径共用同一份下发协议（snake_case）。"""
    return {
        "intent": result.intent,
        "confidence": result.confidence,
        "slots": dict(result.slots),
        "missing_slots": list(result.missing_slots),
        "source": result.source,
    }


def _semantic_content(clause: str, history: list[str] | None) -> str:
    """短追问（"不放辣"）单看一句无法判断，必须带上上文；单句时保持原样。"""
    if not history:
        return clause
    return f"【近期对话】\n" + "\n".join(history) + f"\n\n最新一句话：{clause}"


async def _run_semantic(
    settings: Settings, content: str, trace_id: str
) -> dict[str, Any] | None:
    """调一次语义分类并解析；失败只记日志，返回 None 由调用方决定降级方式。"""
    result = await ModelGateway(settings).execute(
        {
            "model": "intent-classification",
            "messages": [{"role": "user", "content": content}],
            "response_format": {"type": "json_object"},
        },
        trace_id,
    )
    raw = (result.get("choices", [{}])[0].get("message", {}) or {}).get("content", "")
    parsed = parse_semantic_json(raw)
    if parsed is None:
        return None
    return normalize_semantic_batch(parsed)


def _supplement_targets(unresolved: tuple[str, ...]) -> list[str]:
    """挑出值得补一次语义的分句：确实是请求句，而不是"今天心情不错"这类闲聊。"""
    return [
        clause
        for clause in unresolved
        if len(clause) <= 120 and any(marker in clause for marker in _SUPPLEMENT_MARKERS)
    ]


async def _supplement(
    settings: Settings,
    clauses: list[str],
    history: list[str] | None,
    trace_id: str,
    timeout: float | None = None,
) -> list[IntentResult]:
    """对未识别的分句补一次语义分类；超时或失败一律当作没有补充。"""
    content = _semantic_content("；".join(clauses), history)
    budget = _SUPPLEMENT_TIMEOUT if timeout is None else timeout
    try:
        batch = await asyncio.wait_for(
            _run_semantic(settings, content, trace_id), timeout=budget
        )
    except Exception as error:  # noqa: BLE001 - 补充失败不影响主链路（取消异常是 BaseException，不会被吞）
        log.info("[AI意图] 语义补充跳过 error=%s", error.__class__.__name__)
        return []
    if not batch:
        return []
    return [IntentResult.from_semantic_dict(item) for item in batch["intents"]]


# 只补"数量类"缺失：克数/时长可以让任务卡自己追问，用户补一句就完事。
# 但"到底是什么"（食物/运动/菜名）缺失时不能补——那是纯猜测，追问会问错东西。
_IDENTITY_SLOTS = frozenset({"food_name", "exercise_name", "dish_name"})


def _merge_supplement(
    primary: list[IntentResult], extra: list[IntentResult]
) -> list[IntentResult]:
    """补充结果只做加法，且要有底线。

    - `clarification` / `out_of_scope` 一律不收：一句闲聊分句不能让整轮回答
      被截成"请再具体描述"。
    - 身份槽位（食物/运动/菜名）缺失的不收：补充本身就是猜测，猜错主体比不答更糟。
      只有克数/时长这类数量缺失允许进来，交给任务卡去追问。
    - 同名意图不重复添加，规则结果优先保留自己的槽位。
    """
    merged = list(primary)
    names = {item.intent for item in merged}
    for item in extra:
        if item.intent in ("clarification", "out_of_scope"):
            continue
        if set(item.missing_slots) & _IDENTITY_SLOTS:
            continue
        if item.intent in names:
            continue
        merged.append(item)
        names.add(item.intent)
        if len(merged) >= MAX_MERGED_INTENTS:
            break
    return merged


async def supplement_intents(
    settings: Settings,
    classification: dict[str, Any],
    history: list[str] | None = None,
    trace_id: str = "",
    timeout: float | None = None,
) -> dict[str, Any]:
    """给已经识别过一轮的结论补上"规则没认出来的分句"。

    刻意做成**第二步**而不是塞在 `classify_message` 里：这一步要调模型，
    放在识别阶段会让每一句复合请求都在出卡前多等几秒。调用方应在
    "确实还要继续回答"时再调它（见 `AiChatService._apply_supplement`）。
    """
    targets = [str(item) for item in (classification.get("pending_supplement") or []) if str(item).strip()]
    if not targets:
        return classification
    extra = await _supplement(settings, targets, history, trace_id, timeout=timeout)
    classification["pending_supplement"] = []
    if not extra:
        return classification

    existing = classification.get("intents")
    if not isinstance(existing, list):
        existing = []
    current = [IntentResult.from_semantic_dict(item) for item in existing if isinstance(item, dict)]
    merged = _merge_supplement(current, extra)
    if len(merged) != len(current):
        log.info(
            "[AI意图] 复合句补充 intents=%s clauses=%s",
            ",".join(item.intent for item in merged[len(current):]),
            len(targets),
        )
    classification["intents"] = [_intent_payload(item) for item in merged]
    # 追问文案要用合并后的结论重算：补充进来的记录可能缺克数，旧 reply 里没有这一问。
    classification["reply"] = build_clarification(merged)
    return classification


async def classify_message(
    settings: Settings,
    message: str,
    trace_id: str = "",
    history: list[str] | None = None,
) -> dict[str, Any]:
    """识别一条消息的意图。

    返回 `{"intents": [...], "reply": str | None, "notes": [...], "pending_supplement": [...]}`：
    `reply` 是缺参追问文案，非空时调用方应直接回复它、不再调用生成模型；`notes` 是给用户的
    补充说明（例如"同一句里有两样食物，本轮只记第一条"）；`pending_supplement` 是规则没认出来
    的分句，调用方在确实还要继续回答时用它调 `supplement_intents` 补一次语义。

    `history` 是最近几轮对话的纯文本行（不含当前问题）。只用于语义路径理解
    "第二道怎么做""没有生抽了""不放辣"这类省略句——规则层不依赖它，
    所以规则命中时行为与之前完全一致。

    抛 `ModelFailure`：语义路径不可用时由调用方决定是 502 还是降级到关键词路径。
    """
    matches, meta = analyze_intents(message)
    notes: list[str] = []
    if meta.get("collapsed"):
        notes.append(f"这句话里有 {meta['collapsed'] + 1} 样内容，本轮先处理第一条，其余请下一条单独发。")

    if matches:
        results = [IntentResult.from_rule(match) for match in matches]
        targets = _supplement_targets(meta.get("unresolved") or ())
        return {
            "intents": [_intent_payload(result) for result in results],
            "reply": build_clarification(results),
            "notes": notes,
            # 留给调用方在"确实还要继续回答"时补一次语义，见 `supplement_intents`。
            "pending_supplement": targets,
        }

    batch = await _run_semantic(settings, _semantic_content(message, history), trace_id)
    if batch is None:
        # 模型没有给出可解析结果时退回追问，不静默透传空意图。
        return {
            "intents": [
                {
                    "intent": "clarification",
                    "confidence": 0.0,
                    "slots": {},
                    "missing_slots": [],
                    "source": "semantic_fallback",
                }
            ],
            "reply": None,
            "notes": notes,
        }

    results = [IntentResult.from_semantic_dict(item) for item in batch["intents"]]
    # 多意图里混进 clarification 时丢掉它：能回答的先答，别整轮变成追问。
    if len(results) > 1:
        results = [item for item in results if item.intent not in ("clarification", "out_of_scope")] or results
    results = results[:MAX_SEMANTIC_INTENTS]
    missing = next((item for item in results if item.missing_slots), None)
    # 缺参时即使模型没写 reply 也要追问，避免拿空参数继续生成答案。
    reply = batch["reply"] or (
        clarification_for_slots(dict(missing.slots), missing.missing_slots) if missing else None
    )
    return {
        "intents": [_intent_payload(result) for result in results],
        "reply": reply,
        "notes": notes,
        "pending_supplement": [],
    }
