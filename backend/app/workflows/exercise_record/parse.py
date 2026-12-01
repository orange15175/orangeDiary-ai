"""运动任务的文本解析与命令归一化。

时长直接复用意图层的 `parse_duration_minutes`，避免"半小时=30"在两处算出
不同结果；距离只认明确的公里/千米/km，不猜。
"""

from __future__ import annotations

import re
from typing import Any

from app.services.intent_router import parse_duration_minutes

_CANCEL_WORDS = ("取消", "算了", "不记了", "别记了", "不用了", "先不记")
_CONFIRM_WORDS = ("确认", "确定", "保存", "可以", "没问题", "就这样", "对")

_EXERCISE_ALIASES = {"跑": "跑步", "走": "走路", "游": "游泳", "骑": "骑行", "跳": "跳绳"}

_DISTANCE_PATTERN = re.compile(r"(?P<value>\d+(?:\.\d+)?)\s*(?:公里|千米|km|KM)")
_NAME_PREFIXES = ("我今天", "今天", "刚刚", "刚才", "我", "晚上", "早上", "中午", "下午")
_NAME_SUFFIXES = ("了", "过", "完")
_NAME_NOISE = ("运动", "训练", "记录", "大概", "大约", "左右")


def looks_like_cancel(text: str) -> bool:
    return any(word in (text or "") for word in _CANCEL_WORDS)


def looks_like_confirm(text: str) -> bool:
    """确认语只在整句很短时生效，避免"确认一下跑步姿势"被当成确认。"""
    lowered = (text or "").strip()
    if not lowered or len(lowered) > 12:
        return False
    return any(word in lowered for word in _CONFIRM_WORDS)


def normalize_command(payload: Any, *, waiting: str) -> dict[str, Any]:
    """把结构化命令或自然语言统一成图内命令。

    `waiting` 用来区分等待点：等待补时长时说"对"不算确认，只能当一句无法
    解析的补充，不能把命令类型串到别的等待点上。
    """
    if isinstance(payload, dict):
        action = str(payload.get("action") or "").strip()
        if action:
            command: dict[str, Any] = {"kind": action}
            for key in ("text", "exerciseItemId", "itemId", "fields", "previewVersion", "requestId"):
                if key in payload and payload[key] is not None:
                    command[key] = payload[key]
            return command
        if "text" in payload:
            payload = payload.get("text")

    if isinstance(payload, str):
        text = payload.strip()
        if looks_like_cancel(text):
            return {"kind": "cancel", "text": text}
        if waiting == "need_confirmation" and looks_like_confirm(text):
            return {"kind": "confirm", "text": text}
        return {"kind": "supplement", "text": text}

    return {"kind": "invalid"}


_MODIFY_VERBS = ("改成", "改为", "换成", "换为", "改到", "调到", "变成")


def strip_modify_verb(text: str) -> str:
    """去掉"改成/换成"这类动词，让后面的数字或项目名能被正常解析。

    不去掉的话，"改成40分钟"会被当成"一个叫「改成」的运动项目"，
    直接清空已有项目并回到追问——真实链路里踩过一次。
    """
    cleaned = (text or "").strip()
    for verb in _MODIFY_VERBS:
        if cleaned.startswith(verb):
            return cleaned[len(verb):].strip()
    return cleaned


def parse_duration(text: str) -> int | None:
    return parse_duration_minutes(text)


def parse_distance(text: str) -> float | None:
    matched = _DISTANCE_PATTERN.search(text or "")
    if not matched:
        return None
    value = float(matched.group("value"))
    return value if value > 0 else None


def parse_exercise_name(text: str) -> str | None:
    """从一句话里取运动项目名：剥掉时长/距离/口语前缀，单字动词还原成项目名。"""
    if not text:
        return None
    cleaned = text.strip()
    for prefix in _NAME_PREFIXES:
        if cleaned.startswith(prefix):
            cleaned = cleaned[len(prefix):]
            break
    # 时长和距离不是名字的一部分，切掉它们后面的内容（"跑步30分钟"→"跑步"）。
    for pattern in (r"\d+(?:\.\d+)?\s*(?:分钟|小时|钟头|min|公里|千米|km)", r"[一二两三四五六七八九十半]\s*(?:个)?\s*(?:半)?\s*(?:小时|分钟|钟头)"):
        matched = re.search(pattern, cleaned)
        if matched:
            cleaned = cleaned[: matched.start()]
            break
    for word in _NAME_NOISE:
        cleaned = cleaned.replace(word, "")
    cleaned = cleaned.strip(" 的了过完，,。")
    for suffix in _NAME_SUFFIXES:
        if cleaned.endswith(suffix):
            cleaned = cleaned[: -len(suffix)]
    cleaned = cleaned.strip()
    if not cleaned or len(cleaned) > 20:
        return None
    return _EXERCISE_ALIASES.get(cleaned, cleaned)


def merge_slots(state: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
    """新值覆盖旧值，空值不覆盖；项目换了就废弃旧匹配与旧预览。"""
    merged: dict[str, Any] = {}
    for key in ("exercise_name", "duration_min", "distance_km", "record_date"):
        value = patch.get(key)
        if value is not None and value != "":
            merged[key] = value
    if "exercise_name" in merged and merged["exercise_name"] != state.get("exercise_name"):
        merged["exercise_candidates"] = []
        merged["exercise_item_id"] = None
        merged["item_snapshot"] = None
        merged["matched_for"] = None
        merged["preview"] = None
    return merged


def preview_signature(state: dict[str, Any]) -> str:
    return "|".join(
        str(state.get(key) or "")
        for key in ("exercise_item_id", "duration_min", "distance_km", "record_date", "record_time")
    )


__all__ = [
    "looks_like_cancel",
    "looks_like_confirm",
    "merge_slots",
    "normalize_command",
    "parse_distance",
    "parse_duration",
    "parse_exercise_name",
    "preview_signature",
]
