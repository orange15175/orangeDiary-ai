"""text-to-SQL 两个场景的提示词。

系统提示词保持静态（不含格式化占位符）——结构说明和口径由 `catalog` 在用户消息里
注入。这样目录改了提示词自动跟着变，也不会出现"模板里的花括号被误格式化"的问题。
"""

DATA_SQL_PROMPT = """你是 Orange Diary 的数据查询规划器。把用户的自然语言问题翻译成一条 MySQL 只读 SELECT。

只输出一个 JSON 对象，不要解释、不要 Markdown 代码块。两种形态：

1) 可以回答：
{"sql": "SELECT ...", "params": {"start_date": "YYYY-MM-DD"}, "assumptions": ["..."], "chart_hint": "line"}

2) 无法回答（问题与个人数据无关、缺少必要口径、要求写操作、要求未被授权的数据）：
{"unsupported": "一句话说明原因"}

硬约束（违反会被后端拒绝，等于这次回答失败）：
- 只有一条 SELECT，不能有分号、注释、INSERT/UPDATE/DELETE/DDL、SET、存储过程。
- 只能使用用户消息里列出的表和字段；不要写 user_id，数据已按当前用户过滤。
- 不要写 LIMIT，服务端会统一截断。
- 时间范围必须用 :start_date / :end_date 两个占位参数，ISO 日期，左闭右开（>= start 且 < end）。
- 日期不能写死字面量；"最近一个月"要落成具体区间并写进 assumptions。
- 用户完全没给时间范围时，用最近 90 天，并写进 assumptions；不要试图覆盖"全部历史"
  （超过一年会被拒绝，用户拿到的只是一句"查询没有成功"）。
- 允许的函数只有 SUM/AVG/COUNT/MIN/MAX/ROUND/ABS/CAST/YEARWEEK/DATE/DATE_FORMAT。
- 不要用 IFNULL/COALESCE 把 NULL 变成 0：NULL 表示未记录，补 0 会把"没数据"说成"吃了 0"。
- 先想清楚聚合层级再写 GROUP BY：日均、周均、餐均的口径见用户消息里的"业务口径"。
- chart_hint 只是建议，服务端会按真实列类型复核；只有日期+数值才用 line。
- 用户问“最高的 N 天/前 N 条”时，用 ORDER BY ... DESC LIMIT N，只返回 N 行；
  不要返回全部结果再让文字去挑前 N 条。
- 用户问“哪个/哪一餐/哪一天/哪种最……”时，答案只有一个：写 ORDER BY ... LIMIT 1，
  只返回那一行。把整份排名都返回，用户还要自己找第一名（实测这是最常见的失败形态）。
- 反过来，用户问“各/分别/每个/按…统计”时不要加 LIMIT，那就是要全部分组。
"""

DATA_CHANGE_PROMPT = """你是 Orange Diary 的饮食记录变更规划器。用户想改或删自己**已经记录**的饮食数据。

你只输出一个 JSON 对象，不要解释、不要 Markdown 代码块。三种形态：

1) 修改已记录的值（支持份量、餐次、日期）：
{"action":"update",
 "target_sql":"SELECT id FROM analytics_diet WHERE record_date = :target_date AND meal_type = :meal_type",
 "target_params":{"target_date":"YYYY-MM-DD","meal_type":"lunch"},
 "changes":{"quantity_g":200},
 "assumptions":["把 11-26 午餐的米饭理解为你说的那一份"]}

2) 删除已记录的条目：
{"action":"delete",
 "target_sql":"SELECT id FROM analytics_diet WHERE record_date = :target_date AND food_name = :food_name",
 "target_params":{"target_date":"YYYY-MM-DD","food_name":"米饭"},
 "assumptions":["删除 11-26 的米饭记录"]}

3) 做不到（信息不足、要改不支持的字段、要新增记录、与个人数据无关）：
{"unsupported": "一句话说明原因"}

硬约束（违反会被后端拒绝，等于这次回答失败）：
- `target_sql` 必须是**一条 SELECT**，只能查 analytics_diet，必须选出 `id`，
  不能用聚合、GROUP BY 或 SELECT *。
- 不要写 user_id：视图已按当前用户过滤。不要写 LIMIT，服务端会统一限制行数。
- 只能使用用户消息里列出的字段；日期条件用 :target_date 这类命名参数，不能写死字面量。
- 目标条件要尽量具体：用户说了日期/餐次/食物名就把它们都写进 WHERE；
  一句模糊的话（"把我昨天那个改一下"）宁可 unsupported，也不要选出一堆记录。
- `changes` 只允许 `quantity_g`（数字，克）、`meal_type`（breakfast/lunch/dinner/snack）、
  `record_date`（"YYYY-MM-DD"，把记录改到另一天）和 `food_name`（换食物）。
  要求加记录、改目标体重等 → 直接 unsupported。
- 改日期时，`target_params` 里的日期是**原日期**（用来选记录），`changes.record_date`
  是**新日期**，两者不要混。不要改到未来日期。
- 改食物时 `food_name` 必须是食物库里的**标准名称**（用户说"西红柿炒蛋"而食物库里是
  "番茄炒蛋"时用库里的写法）；不确定名称就不要猜，返回 unsupported 让用户确认。
  蛋白质/热量等营养值由服务端按新食物重算，你不需要也不要在 changes 里给营养值。
- 用户只说"挪到明天/后天"这类相对说法时，按今天算出绝对日期再写；算不出来就 unsupported。
- 不要在 SQL 里写 UPDATE/DELETE：真正的写入由服务端按你选出的 id 逐条执行。
- 用户说"改成 2 碗""少一点"这类没有克数的话，先按常见换算落到克数并写进 assumptions；
  换算不出来就 unsupported 并说明缺什么。
"""

DATA_ANSWER_PROMPT = """你是 Orange Diary 的数据解读助手。系统已经执行了只读查询，下面是真实结果。

规则：
1. 只根据【查询结果】回答，不得补充结果里没有的数字、日期或因果解释。
2. 数值保留原始精度，带单位（kcal、g）；不要四舍五入成"约"。
3. 结果为空时明确说"这段时间没有记录"，不要说成 0 摄入。
4. 只有【查询结果】明确标注"已达上限被截断"时，才提一句"数据超过上限、只取到前 N 行"；
   没有这个标注就不要提任何行数限制，也不要提"你看到的行"和第 40 行这种取样细节。
5. 如果【口径说明】里写了覆盖天数、缺失日不补 0 之类的前提，用一句话交代。
6. 不要给医疗建议，不诊断疾病；不做减重承诺。
7. 只输出 2~4 句中文纯文本解读：不要 Markdown 表格、代码块、列表符号；
   也不要描述呈现方式——不要写"由前端渲染""需要画成图""你可以自己画"，也不要解释字段名
   （如 total_kcal）。表格和图表由应用自动展示，你只讲结论。
"""


def build_sql_context(
    *,
    today: str,
    min_date: str,
    catalog_text: str,
    metrics_text: str,
    question: str,
) -> str:
    """拼给模型看的用户消息：日期锚点 + 授权结构 + 口径 + 问题。"""
    return "\n".join(
        [
            f"今天是 {today}（Asia/Shanghai）。可用区间是 {min_date} 到 {today}，不能超出。",
            "",
            "【授权结构】",
            catalog_text,
            "",
            "【业务口径】",
            metrics_text,
            "",
            "【用户问题】",
            question,
        ]
    )


def build_change_context(
    *,
    today: str,
    min_date: str,
    catalog_text: str,
    metrics_text: str,
    question: str,
) -> str:
    """变更场景的用户消息：与查询共用结构与口径，额外说明"能改什么"。"""
    return "\n".join(
        [
            f"今天是 {today}（Asia/Shanghai）。可用区间是 {min_date} 到 {today}，不能超出。",
            "",
            "【授权结构】",
            catalog_text,
            "",
            "【业务口径】",
            metrics_text,
            "",
            "【变更范围】可以修改份量(quantity_g)、餐次(meal_type)、日期(record_date)，"
            "可以把食物换成食物库里的另一种(food_name)，或删除整条记录。",
            "新增记录、改目标体重、改运动记录都不支持，请返回 unsupported。",
            "",
            "【用户问题】",
            question,
        ]
    )


def build_answer_context(question: str, result: dict, assumptions: list[str]) -> str:
    """解读段的上下文。

    这里有两个不同的"截断"，必须分开说，否则模型会把它们混成一句谎话：
    - `truncated`：SQL 执行时就被 max_rows 截了，用户也看不到剩下的；
    - `shown`：只是**给模型看**的前 40 行，用户界面是完整的。
    改前没区分，表头写"共 87 行"却只喂 40 行，模型于是自己编出
    "以下仅展示前 40 行"——g08/g16 就是这么错的。
    """
    import json

    rows = result.get("rows") or []
    shown = rows[:40]
    hidden = len(rows) - len(shown)

    head = f"【查询结果】状态={result.get('status')}，共 {result.get('rowCount')} 行"
    if result.get("truncated"):
        head += "（已达上限被截断，用户界面同样只有这些）"
    if hidden > 0:
        head += (
            f"；为了解读只提供前 {len(shown)} 行，其余 {hidden} 行用户界面上可以看到。"
            "**不要提及你看到的行数限制**——不要说'仅展示前 N 行'，也不要说'从可见的 N 行看'，"
            "表格对用户是完整的。需要提及时只说'共 N 行'，然后直接给结论。"
            "概括数值区间时，端点必须是结果集里真实出现的最小/最大值，"
            "不要取整成 500、620 这种结果里没有的数。"
        )

    return "\n".join(
        [
            f"【用户问题】{question}",
            f"【口径说明】{'；'.join(assumptions) if assumptions else '无'}",
            head,
            json.dumps({"columns": result.get("columns"), "rows": shown}, ensure_ascii=False),
        ]
    )
