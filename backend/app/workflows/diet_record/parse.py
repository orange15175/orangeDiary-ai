"""确定性的槽位/命令解析。

这一层不调用任何模型：用户回"100克"、"午餐"、"确认"这类短句时，必须能在
毫秒级解析出来，既省钱也避免模型把"两个"读成"两克"。

只有质量单位（克/千克/斤/两）会被换算成克；毫升、碗、勺、个这类体积或计数
单位保持原样，交给食物库的份量映射（`FoodService.grams_for_serving`），
映射不到就继续追问——绝不按经验猜密度。
"""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta
from typing import Any

_CN_DIGITS = {
    "零": 0,
    "〇": 0,
    "一": 1,
    "二": 2,
    "两": 2,
    "三": 3,
    "四": 4,
    "五": 5,
    "六": 6,
    "七": 7,
    "八": 8,
    "九": 9,
}

# 质量单位 → 克系数。毫升/碗/个/勺不在表里，避免被当成质量单位直接换算。
_MASS_UNITS: dict[str, float] = {
    "千克": 1000.0,
    "公斤": 1000.0,
    "kg": 1000.0,
    "克": 1.0,
    "g": 1.0,
    "斤": 500.0,
    "两": 50.0,
}

_MEAL_WORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("breakfast", ("早餐", "早饭", "早上吃", "早晨吃")),
    ("lunch", ("午餐", "午饭", "中餐", "中午吃", "中午饭")),
    ("dinner", ("晚餐", "晚饭", "晚上吃", "夜里吃")),
    ("snack", ("加餐", "夜宵", "宵夜", "下午茶", "零食")),
)

_CANCEL_WORDS = ("取消", "算了", "不记了", "不记录了", "别记了", "先不记", "退出记录")
_CONFIRM_WORDS = ("确认", "保存", "记下来", "就这样", "没错", "对了就这个", "可以了", "确定")

_AMOUNT_RE = re.compile(
    r"(?P<num>\d+(?:\.\d+)?|[零〇一二两三四五六七八九十]+|半)\s*(?P<unit>千克|公斤|kg|克|g|斤|两|毫升|ml|碗|勺|个|颗|根|片|杯|份)",
    re.IGNORECASE,
)


def cn_number(text: str) -> float | None:
    """解析 0–99 的中文数字，支持"十二""二十""二十五"与"半"。"""
    value = (text or "").strip()
    if not value:
        return None
    if value == "半":
        return 0.5
    if value.isdigit():
        return float(value)
    if value == "十":
        return 10.0
    if value.startswith("十"):
        tail = value[1:]
        if not tail:
            return 10.0
        digit = _CN_DIGITS.get(tail)
        return 10.0 + digit if digit is not None and len(tail) == 1 else None
    if "十" in value:
        head, _, tail = value.partition("十")
        tens = _CN_DIGITS.get(head)
        if tens is None or len(head) != 1:
            return None
        if not tail:
            return float(tens * 10)
        ones = _CN_DIGITS.get(tail)
        if ones is None or len(tail) != 1:
            return None
        return float(tens * 10 + ones)
    if len(value) == 1:
        digit = _CN_DIGITS.get(value)
        return float(digit) if digit is not None else None
    return None


def parse_amount(text: str) -> dict[str, Any]:
    """从一句话里抽数量与单位。

    质量单位直接换算成 `quantity_g`；计数/体积单位只回 `quantity`/`unit`，
    由食物库映射决定能不能落克数。
    """
    match = _AMOUNT_RE.search(text or "")
    if match is None:
        return {}
    raw_number = match.group("num")
    unit = match.group("unit").lower()
    if unit == "ml":
        unit = "毫升"
    number = cn_number(raw_number)
    if number is None or number <= 0:
        return {}
    if unit in _MASS_UNITS:
        return {"quantity": number, "unit": unit, "quantity_g": round(number * _MASS_UNITS[unit], 3)}
    return {"quantity": number, "unit": unit}


def parse_meal_type(text: str) -> str | None:
    lowered = text or ""
    for meal, words in _MEAL_WORDS:
        if any(word in lowered for word in words):
            return meal
    return None


def parse_record_date(text: str, today: date) -> str | None:
    """只处理明确的相对日期；"上周三""那天"这类歧义表达交给追问。"""
    lowered = text or ""
    if "前天" in lowered:
        return (today - timedelta(days=2)).isoformat()
    if "昨天" in lowered or "昨晚" in lowered:
        return (today - timedelta(days=1)).isoformat()
    if "今天" in lowered or "今晚" in lowered or "今早" in lowered or "刚才" in lowered:
        return today.isoformat()
    return None


def parse_food_name(text: str) -> str | None:
    """补充食物名：整句去掉数量、单位、餐次和常见动词后剩下的部分。

    只在"当前缺食物名"时调用，宁可返回 None 让用户再描述一次，也不猜。
    """
    cleaned = (text or "").strip()
    if not cleaned:
        return None
    cleaned = re.sub(r"\d+(?:\.\d+)?\s*(千克|公斤|kg|克|g|斤|两|毫升|ml|碗|勺|个|颗|根|片|杯|份)", "", cleaned, flags=re.I)
    for _, words in _MEAL_WORDS:
        for word in words:
            cleaned = cleaned.replace(word, "")
    for word in ("改成", "换成", "改为", "吃了", "喝的", "吃的", "大概", "大约", "左右", "是", "了"):
        cleaned = cleaned.replace(word, "")
    cleaned = cleaned.strip(" ，。,.")
    if not cleaned or len(cleaned) > 30:
        return None
    return cleaned


def looks_like_cancel(text: str) -> bool:
    return any(word in (text or "") for word in _CANCEL_WORDS)


def looks_like_confirm(text: str) -> bool:
    """确认语只在一句话整体很短时生效，避免"确认一下红烧肉的做法"被误判。"""
    lowered = (text or "").strip()
    if not lowered or len(lowered) > 12:
        return False
    return any(word in lowered for word in _CONFIRM_WORDS)


def normalize_command(payload: Any, *, waiting: str) -> dict[str, Any]:
    """把 API 结构化命令或自然语言统一成图内命令。

    `waiting` 是当前等待类型：等待确认时"对"才算确认，等待重量时"对"只是
    一句无法解析的补充——不能把命令类型串到别的等待点上。
    """
    if isinstance(payload, dict):
        action = str(payload.get("action") or "").strip()
        if action:
            command: dict[str, Any] = {"kind": action}
            for key in ("text", "foodItemId", "fields", "previewVersion", "requestId"):
                if key in payload and payload[key] is not None:
                    command[key] = payload[key]
            return command
        if "text" in payload:
            payload = payload.get("text")

    if isinstance(payload, str):
        text = payload.strip()
        if looks_like_cancel(text):
            return {"kind": "cancel", "text": text}
        if waiting == NEED_CONFIRMATION_ALIAS and looks_like_confirm(text):
            return {"kind": "confirm", "text": text}
        return {"kind": "supplement", "text": text}

    return {"kind": "invalid"}


# 避免 parse 层反向依赖 state 层，用同一字符串常量
NEED_CONFIRMATION_ALIAS = "need_confirmation"


def merge_slots(state: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
    """槽位合并规则：新值覆盖旧值；食物换了就废弃旧匹配与旧预览。

    显式修改才覆盖，空值不覆盖已有值——用户只回"100克"时不能把上一轮的
    午餐和菜名清掉。
    """
    merged: dict[str, Any] = {}
    for key in ("food_name", "quantity", "unit", "quantity_g", "meal_type", "record_date"):
        value = patch.get(key)
        if value is not None and value != "":
            merged[key] = value
    if "food_name" in merged:
        merged.setdefault("food_candidates", [])
        merged["food_item_id"] = patch.get("food_item_id")
        merged["food_snapshot"] = None
        merged["match_type"] = None
    if "quantity_g" in merged or "meal_type" in merged or "record_date" in merged:
        # 槽位变了，旧预览失效（由 validate 比签名后重建）。
        merged["preview"] = None
    if state.get("status") in ("COMPLETED", "CANCELLED", "EXPIRED"):
        merged["status"] = state["status"]
    return merged


def preview_signature(state: dict[str, Any]) -> str:
    """预览的槽位签名。签名一致才能复用预览，避免确认旧版本。"""
    return "|".join(
        str(state.get(key) or "")
        for key in ("food_item_id", "quantity_g", "meal_type", "record_date")
    )


def now_iso(now: datetime) -> str:
    return now.replace(microsecond=0).isoformat()
