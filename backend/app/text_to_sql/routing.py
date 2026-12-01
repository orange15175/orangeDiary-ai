"""判断一句话要不要走数据查询分支。

这一层是**减法**：宁可不进，也不要抢走原有意图。规则只覆盖"明确在问自己数据"的句子，
拿不准就返回 False，让它走原来的汇总/明细/知识链路。

几条明确的排除：

- 含做菜词（怎么做/菜谱/食材）→ 不进。做菜是独立分支，进去只会多一次模型调用。
- 没有"我/自己/摄入"这类个人指向、也没有时间窗口 → 不进。"鸡蛋和牛奶蛋白质有什么区别"
  是知识对比，不是查我的记录。
- 只有"今天/今日"且没有统计词 → 不进，保留原来的今日汇总快捷路径。
"""

from __future__ import annotations

import re

_COOKING = ("怎么做", "做法", "菜谱", "怎么炒", "怎么煮", "怎么炖", "烹饪", "食材替换")
_PERSONAL = ("我", "自己", "摄入")
# "吃"单独列出来：用户最自然的问法是"我吃米饭一共多少次"，食物名不可能枚举，
# 而"吃 + 统计词/时间窗"已经足够表达"查我的记录"。只有这一个词不会误伤，因为
# 还需要再过 ANALYTIC / 时间窗这一道。
_DOMAIN = ("热量", "卡路里", "蛋白", "脂肪", "碳水", "摄入", "吃", "饮食", "餐", "食物", "记录")
_ANALYTIC = (
    "最高", "最低", "最多", "最少", "平均", "日均", "一共", "总共", "合计", "加起来",
    "对比", "比较", "区别", "相差", "趋势", "变化", "哪一天", "哪天", "哪一周", "每周",
    "每天", "统计", "汇总", "排名", "多少次", "几次", "占比", "分布",
    "排序", "从高到低", "从低到高", "前10条", "几条", "几天", "几顿",
)

# "吃了什么/吃了哪些"是明细问法，必须带过去时标记：`吃了` 才算。
# 不加这条，"9月1号我吃了什么"会漏判；加宽成"吃什么"又会把
# "吃什么东西能补铁"当成查记录。
_DETAIL_QUERY = re.compile(r"吃(了|过)(什么|哪些|啥)")
# 绝对月份也要认：真实用户说的是"10月我吃了多少"，而不是"上个月"。
# 只匹配"数字+月"，所以"三个月""月饼"这类不会误命中。
_TIME_WINDOW = re.compile(
    r"(最近|近[一二三四五六七八九十\d]+[天周月年]|过去|上(个)?月|上(个)?周|本周|这周|这个月|本月"
    r"|今年|去年|\d{1,2}月|前\d+天)"
)

# 建议/知识类句子一律不进：加了"吃"这类宽词之后，没有这道闸门就会把
# "我该不该每天吃鸡蛋"当成查数据。命中即放弃，不做二次判断。
_ADVICE = (
    "该不该", "应该", "推荐", "要不要", "能不能吃", "可以吃吗", "有什么好处",
    "作用", "怎么搭配", "好不好", "适合",
    # 刻意不含"区别/哪个更"：「工作日和周末蛋白质摄入有什么区别」是真正的数据对比，
    # 挡住它等于把一类正常查询判死；而「鸡蛋和牛奶哪个蛋白质更高」没有个人指向、
    # 没有时间窗，本来就进不来，不需要靠这道闸门。

)

# 变更动词。刻意不含"加/记上"：新增记录走原来的记录卡链路，那里已经有槽位追问与
# 幂等保存，不需要再开一条写路径。
_CHANGE_VERBS = (
    "改成", "改为", "改到", "改一下", "修改", "改错", "记错", "写错",
    "删掉", "删除", "删了", "去掉", "撤掉", "撤销",
)
# 变更必须落在饮食事实上。没有这些词就不是"改我的记录"（"把目标改成 50 公斤"不该进来）。
_CHANGE_DOMAIN = _DOMAIN + ("份量", "克数", "克", "餐次", "早饭", "午饭", "晚饭", "那条")


def looks_like_data_change(message: str) -> bool:
    """判断一句话是不是"改/删自己已有的饮食记录"。

    这里同样做减法：只有出现明确的变更动词 + 饮食指向才进。写操作比查询贵得多
    （要出预览卡、要用户确认），误判的代价不是多一次调用，是把一句普通问题变成
    一张"要删你记录"的卡片。
    """
    text = (message or "").strip()
    if not text or len(text) > 200:
        return False
    if any(word in text for word in _COOKING):
        return False
    if not any(verb in text for verb in _CHANGE_VERBS):
        return False
    return any(word in text for word in _CHANGE_DOMAIN)


def looks_like_data_query(message: str) -> bool:
    text = (message or "").strip()
    if not text or len(text) > 200:
        return False
    if any(word in text for word in _COOKING):
        return False
    if any(word in text for word in _ADVICE):
        return False
    if not any(word in text for word in _DOMAIN):
        return False

    has_window = bool(_TIME_WINDOW.search(text))
    has_personal = any(word in text for word in _PERSONAL)
    has_analytic = any(word in text for word in _ANALYTIC)

    if has_window and (has_analytic or "多少" in text or "哪些" in text):
        return True
    if has_window and _DETAIL_QUERY.search(text):
        return True
    return has_personal and has_analytic
