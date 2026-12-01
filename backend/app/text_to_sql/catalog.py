"""授权的分析语义目录：模型只能看到这里声明过的视图、字段和口径。

三条硬规则（改目录时不要破）：

1. **只描述视图，不描述底表**。`analytics_diet` / `analytics_food` 见
   `deploy/analytics/001_readonly_views.sql`；底表 `diet_record`、`food_item`
   不出现在这里，校验器也不允许它们。
2. **口径写在目录里，不写在提示词里**。"摄入热量取快照"、"未记录日不补 0"这类
   约定必须跟着字段走，否则换个问题就会被模型重新解释一遍。
3. **版本号跟着内容变**。`CATALOG_VERSION` 进 trace，出问题时能定位是哪一版口径。

目录是人工审核产物，不允许运行时从 information_schema 自动反射——那等于把
整个库结构交给模型。
"""

from __future__ import annotations

from dataclasses import dataclass

# 2026-11-30.3：补两条口径。
# - 「输出精度」：改前 a11 这类平均值题模型自己 ROUND 到整数（答 332，gold 331.61），
#   用户读着不算错但口径不统一、不可复现。
# - 「比较餐次用累计量」：改前 g05「哪一餐热量最高」被模型当成"日均最高"，
#   返回 AVG 值并说"无法比较其他餐次"——问的是这一餐累计吃进去多少，不是日均。
CATALOG_VERSION = "2026-11-30.3"


@dataclass(frozen=True)
class ColumnSpec:
    name: str
    title: str
    dtype: str  # date | time | number | string
    unit: str | None = None
    description: str = ""
    aliases: tuple[str, ...] = ()


@dataclass(frozen=True)
class TableSpec:
    name: str
    title: str
    description: str
    columns: tuple[ColumnSpec, ...]
    aliases: tuple[str, ...] = ()
    # 已在视图层按当前用户过滤；目录里标出来，避免模型或审阅者以为要自己加条件。
    user_scoped: bool = True


DIET = TableSpec(
    name="analytics_diet",
    title="饮食记录（当前用户）",
    description=(
        "一条记录 = 某天某一餐吃的一种食物。数值是该条记录的合计快照，不是每 100g 的值。"
        "已按当前用户过滤，SQL 里不要再写 user_id。"
    ),
    aliases=("饮食", "吃了什么", "摄入", "热量记录", "饮食明细"),
    columns=(
        ColumnSpec("id", "记录 ID", "number", None, "仅用于去重，通常不需要展示"),
        ColumnSpec("record_date", "日期", "date", None, "本地日期（Asia/Shanghai），按天分组用它",
                   ("天", "日期", "哪天", "每天")),
        ColumnSpec("meal_type", "餐次", "string", None,
                   "breakfast/lunch/dinner/snack，四类固定值", ("早餐", "午餐", "晚餐", "加餐")),
        ColumnSpec("food_name", "食物名称", "string", None, "保存当时的名称快照", ("食物", "吃了什么")),
        ColumnSpec("quantity_g", "份量", "number", "g", "保存当时的克数", ("克数", "多少克", "份量")),
        ColumnSpec("kcal", "热量", "number", "kcal",
                   "该条记录的热量快照（已按份量折算后的总量），不是每 100g", ("热量", "卡路里", "能量")),
        ColumnSpec("protein_g", "蛋白质", "number", "g", "该条记录的蛋白质快照", ("蛋白质", "蛋白")),
        ColumnSpec("fat_g", "脂肪", "number", "g", "该条记录的脂肪快照", ("脂肪",)),
        ColumnSpec("carb_g", "碳水", "number", "g", "该条记录的碳水快照", ("碳水", "碳水化合物")),
        ColumnSpec("eaten_at", "进食时间", "time", None, "当天的时间点，用于看用餐时间分布", ("几点", "时间")),
    ),
)

FOOD = TableSpec(
    name="analytics_food",
    title="食物库（公共维度）",
    description=(
        "食物基础营养，单位是每 100g，不含任何用户数据。"
        "回答“某个食物多少热量”时用它；回答“我吃了多少”必须用 analytics_diet 的快照。"
    ),
    aliases=("食物库", "食物营养", "每100克", "食材"),
    user_scoped=False,
    columns=(
        ColumnSpec("food_id", "食物 ID", "number", None, "关联用的主键"),
        ColumnSpec("food_name", "食物名称", "string", None, "标准化名称", ("食物名", "菜名")),
        ColumnSpec("category", "分类", "string", None, "如主食、蔬菜、肉类", ("类别", "分类")),
        ColumnSpec("unit", "计量单位", "string", None, "食物库的默认单位", ("单位",)),
        ColumnSpec("kcal_per_100g", "每 100g 热量", "number", "kcal/100g", "基础值，不能直接当摄入量",
                   ("每百克热量", "热量密度")),
        ColumnSpec("protein_per_100g", "每 100g 蛋白质", "number", "g/100g", "基础值"),
        ColumnSpec("fat_per_100g", "每 100g 脂肪", "number", "g/100g", "基础值"),
        ColumnSpec("carb_per_100g", "每 100g 碳水", "number", "g/100g", "基础值"),
    ),
)

TABLES: tuple[TableSpec, ...] = (DIET, FOOD)


# 口径：写成"必须先做什么、再做什么"，因为模型最容易错的是聚合层级，不是语法。
METRICS: tuple[dict[str, str], ...] = (
    {
        "name": "输出精度",
        "keywords": "平均 日均 占比 比率",
        # 放在第一条：精度是全局约定，任何聚合题都要遵守，不能只在平均数那一条里说。
        # 只约束"算出来的小数"，不动用户原始数据（份量、单条热量照原样）。
        "rule": "平均值、比率、百分比一律 ROUND(值, 2) 保留 2 位小数；"
                "总量、次数直接返回，不要额外取整。**禁止用 TRUNCATE 或 ROUND(...,0)**，"
                "否则同一问题两次跑出的数会不一致。",
    },
    {
        "name": "每日摄入热量",
        "keywords": "每天 热量 摄入 日均",
        "rule": "SUM(kcal) GROUP BY record_date。不要用 daily_summary（它是汇总缓存，不是事实来源）。",
    },
    {
        "name": "哪一餐/哪一类最高",
        "keywords": "哪一餐 哪个餐次 早餐午餐晚餐 哪类 最高",
        # 与"平均每天"区分开：问"哪一餐最高"比的是各餐**累计**吃进去多少。
        # 用 AVG 会让三餐看起来差不多，还会把"吃得最频繁"误当"吃得最多"。
        "rule": "按 meal_type（或食物名）分组后 SUM(kcal) 再比大小，不要用 AVG；"
                "问句里没有「日均/平均/每天」时，一律按累计量比较。",
    },
    {
        "name": "平均每天摄入",
        "keywords": "平均 日均 每天 平均每天",
        "rule": "SUM(kcal) / COUNT(DISTINCT record_date)：只用有记录的天数做分母，"
                "未记录日算缺失，不能补 0；**禁止用当月日历天数（30/31）或 DATEDIFF 天数做分母**。"
                "回答时说明覆盖了多少天。",
    },
    {
        "name": "哪一周日均最高",
        "keywords": "哪一周 每周 周 环比",
        "rule": "先按天聚合，再用 YEARWEEK(record_date, 3) 分组求日均；"
                "不能对明细行直接取平均。",
    },
    {
        "name": "一餐热量",
        "keywords": "一顿 一餐 早餐 午餐 晚餐",
        "rule": "先按 record_date + meal_type 汇总，再对餐求平均；不能对每条食物记录平均。",
    },
    {
        "name": "营养素合计",
        "keywords": "蛋白质 脂肪 碳水",
        "rule": "SUM(protein_g/fat_g/carb_g)。NULL 表示未知，不要用 0 代替，也不要 COALESCE 成 0。",
    },
    {
        "name": "食物基础营养",
        "keywords": "每100克 食物库 这个食物多少热量",
        "rule": "查 analytics_food.*_per_100g；用户实际摄入仍以 analytics_diet 快照为准。",
    },
    {
        "name": "吃过的食物对比食物库",
        "keywords": "我吃过的 每100克最高 热量密度",
        "rule": "问「我吃过的食物里哪个每100克…最高/最低」时，必须把 analytics_diet 与 "
                "analytics_food 按 food_name 关联后再取极值；只查 analytics_food 会答成"
                "整个食物库的第一名，把用户没吃过的食物也算进去。",
    },
    {
        "name": "改食物时的营养重算",
        "keywords": "换成 改成别的食物 换一个",
        "rule": "把一条记录换成另一种食物时，营养快照按新食物的每 100g 值 × 原份量重算；"
                "这与「改份量」不同——改份量只按原快照等比缩放，不查食物库。"
                "重算会让这条记录的值与保存时的库值产生差异，预览必须显示新旧热量。",
    },
)


def allowed_table_names() -> frozenset[str]:
    return frozenset(table.name for table in TABLES)


def allowed_columns() -> dict[str, frozenset[str]]:
    return {table.name: frozenset(column.name for column in table.columns) for table in TABLES}


def column_map(table_name: str) -> dict[str, ColumnSpec]:
    for table in TABLES:
        if table.name == table_name:
            return {column.name: column for column in table.columns}
    return {}


def table_of(column_name: str) -> TableSpec | None:
    lowered = column_name.lower()
    for table in TABLES:
        if any(column.name == lowered for column in table.columns):
            return table
    return None


def describe_for_prompt() -> str:
    """给模型的紧凑结构说明；不含底表、账号、库名等实现细节。"""
    lines: list[str] = []
    for table in TABLES:
        scope = "（已按当前用户过滤）" if table.user_scoped else "（公共数据）"
        lines.append(f"表 {table.name}{scope}：{table.description}")
        for column in table.columns:
            unit = f"，单位 {column.unit}" if column.unit else ""
            lines.append(f"  - {column.name}（{column.title}，{column.dtype}{unit}）：{column.description}")
        lines.append("")
    return "\n".join(lines).strip()


def describe_metrics() -> str:
    return "\n".join(f"- {metric['name']}：{metric['rule']}" for metric in METRICS)


def catalog_snapshot() -> dict[str, object]:
    """给测试与调试用的只读快照。"""
    return {
        "version": CATALOG_VERSION,
        "tables": {
            table.name: {
                "title": table.title,
                "user_scoped": table.user_scoped,
                "columns": [column.name for column in table.columns],
            }
            for table in TABLES
        },
        "metrics": [metric["name"] for metric in METRICS],
    }
