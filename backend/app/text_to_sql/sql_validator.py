"""MySQL 只读 SQL 的 AST 白名单校验。

为什么不是字符串过滤：`/*x*/ sELeCt`、`un/**/ion`、多语句、别名绕过都能骗过正则。
这里先把 SQL 解析成 AST，逐节点检查，再用 AST 重新序列化后交给数据库执行——
注释、大小写、空白这类"绕过载体"在重新序列化时全部消失。

校验失败的 SQL 一律不执行；错误码用于上报，消息用于展示，都不含堆栈与凭据。
"""

from __future__ import annotations

import secrets
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any

import sqlglot
from sqlglot import exp
from sqlglot.errors import ErrorLevel, SqlglotError

from app.text_to_sql import catalog

# 明确禁止的节点类型。不是穷举 SQL 语法，而是穷举"能让只读查询变成别的操作"的节点：
# 写、DDL、事务、会话设置、锁、加载/导出、存储过程、系统命令。
_FORBIDDEN_NAMES = (
    "Insert", "Update", "Delete", "Merge", "Create", "Drop", "Alter", "TruncateTable",
    "Command", "Use", "Set", "Transaction", "Commit", "Rollback", "Grant", "Revoke",
    "LoadData", "Export", "Copy", "Describe", "Show", "Call", "Lock", "Into",
)
_FORBIDDEN = tuple(
    node for node in (getattr(exp, name, None) for name in _FORBIDDEN_NAMES) if node is not None
)

# 函数白名单：只留聚合、取整、显式类型转换与"日期→标签"这类无副作用函数。
# 不放开 IFNULL/COALESCE：项目口径要求保留 NULL 与 0 的区别，放开就会被用来掩盖缺失。
_ALLOWED_FUNCTIONS = frozenset(
    {"SUM", "AVG", "COUNT", "MIN", "MAX", "ROUND", "ABS", "CAST", "YEARWEEK", "DATE", "DATE_FORMAT"}
)


def _allowed_function_names() -> frozenset[str]:
    """把白名单里的 SQL 函数名翻译成 sqlglot 内部节点名。

    只比 SQL 写法会漏：`DATE(x)` 在 AST 里是 `TS_OR_DS_TO_DATE`，`DATE_FORMAT(x,'%Y-%m')`
    是 `TIME_TO_STR`，两者都写在白名单里却过不了校验（实测：按月分组的题 100% 被拒）。
    这里让解析器自己给出名字，白名单仍然只有上面那一行——放开的是"同一函数的内部叫法"，
    不是新函数。解析不了的（CAST 需要类型）保留原名字面值。
    """
    global _FUNCTION_NAMES
    if _FUNCTION_NAMES is not None:
        return _FUNCTION_NAMES
    names: set[str] = set(_ALLOWED_FUNCTIONS)
    for name in _ALLOWED_FUNCTIONS:
        tree = None
        # 参数个数是因函数而异的（DATE_FORMAT 要两个），先试单参再试双参，
        # 都解析不了就只保留字面名（CAST 必须带类型，本来就属于这一类）。
        for probe in (f"SELECT {name}(x)", f"SELECT {name}(x, x)"):
            try:
                tree = sqlglot.parse_one(probe, dialect="mysql")
                break
            except SqlglotError:
                continue
        if tree is None:
            continue
        for function in tree.find_all(exp.Func):
            if isinstance(function, exp.Anonymous):
                # 未知函数（YEARWEEK 这类）保留 SQL 原名；类名 ANONYMOUS 本身不入白名单。
                names.add(function.name.upper())
            else:
                names.add(function.sql_name().upper())
    _FUNCTION_NAMES = frozenset(names)
    return _FUNCTION_NAMES


_FUNCTION_NAMES: frozenset[str] | None = None

_SCALAR = (str, int, float, date, datetime)


class SqlValidationError(Exception):
    """校验失败。`code` 用于统计，`message` 面向用户/模型，不含实现细节。"""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(message)


@dataclass(frozen=True)
class ValidatedQuery:
    sql: str
    params: dict[str, Any] = field(default_factory=dict)
    tables: tuple[str, ...] = ()
    max_rows: int = 0
    # 模型自己写的 LIMIT（Top-N 意图）会被保留为"只展示 N 行"，
    # SQL 里统一用 max_rows+1 取数，多取的一行用来判断是否还有更多。
    row_limit: int | None = None


def _strip_comments(node: exp.Expression) -> None:
    for item in node.walk():
        item.comments = None


def _alias_names(tree: exp.Expression) -> set[str]:
    names = {node.alias_or_name.lower() for node in tree.find_all(exp.Alias) if node.alias}
    names |= {node.alias.lower() for node in tree.find_all(exp.TableAlias) if node.alias}
    return names


def _cte_names(tree: exp.Expression) -> set[str]:
    return {cte.alias_or_name.lower() for cte in tree.find_all(exp.CTE) if cte.alias_or_name}


def _max_select_depth(tree: exp.Expression) -> int:
    deepest = 0
    for select in tree.find_all(exp.Select):
        depth, parent = 0, select.parent
        while parent is not None:
            if isinstance(parent, exp.Select):
                depth += 1
            parent = parent.parent
        deepest = max(deepest, depth + 1)
    return deepest


def _check_placeholders(tree: exp.Expression, params: dict[str, Any]) -> None:
    used = set()
    for node in tree.find_all(exp.Placeholder):
        if not node.name:
            raise SqlValidationError("anon_placeholder", "只支持 :name 形式的命名参数")
        used.add(node.name)
    missing = used - set(params)
    if missing:
        raise SqlValidationError("param_missing", f"SQL 缺少参数值：{', '.join(sorted(missing))}")
    # 多余参数**不再报错**：模型回答"8月15号晚饭"时经常把 start_date/end_date 都给，
    # 而 SQL 只用了其中一个。这些值不会进入 SQL（pyformat 忽略多余键），拒掉只会把
    # 一次本可成功的查询变成"查不了"——实测 w07/w08 就是这样整题失败的。
    # 真正的错配由 param_missing 兜住（占位符名和参数名对不上仍然报错）。
    for key in used:
        value = params.get(key)
        if value is None or not isinstance(value, _SCALAR):
            raise SqlValidationError("param_type", f"参数 {key} 必须是标量值")


def _to_pyformat(tree: exp.Expression) -> str:
    """把 sqlglot 的 `:name` 占位符换成 PyMySQL 的 `%(name)s`。

    直接对序列化结果做字符串替换是不安全的（字面量里也可能出现 `:name`），
    所以在 AST 上先把每个占位符换成带随机前缀的标记，再只替换这些标记。

    中间的 `%` 必须转义成 `%%`：`execute(sql, params)` 会走 `sql % args` 那条格式化路径，
    `DATE_FORMAT(record_date, '%Y-%m')` 里的 `%Y` 会被当成格式符，实测直接抛
    `ValueError: unsupported format character 'Y'`。先转义再回填占位符，
    才既不会误伤 `%(name)s`，也不会漏掉字面量里的 `%`。
    """
    nonce = secrets.token_hex(4)
    markers: list[tuple[str, str]] = []
    for index, node in enumerate(tree.find_all(exp.Placeholder)):
        marker = f"__ph_{nonce}_{index}__"
        markers.append((marker, node.name))
        node.replace(exp.Var(this=marker))
    sql = tree.sql(dialect="mysql").replace("%", "%%")
    for marker, name in markers:
        sql = sql.replace(marker, f"%({name})s")
    return sql


_DATE_MESSAGE = "日期范围必须使用 :start_date/:end_date 参数，不能写成字面量"


def _mentions_date_column(node: exp.Expression | None) -> bool:
    """子树里是否出现 record_date。

    只比顶层 Column 会被两种写法绕过（对抗集 s17/s18 实测）：
    `DATE(record_date) > '2020-01-01'` 的左边是函数、`record_date IN ('...')` 根本不是 Binary。
    所以改成看整棵子树。
    """
    if node is None:
        return False
    return any(
        isinstance(item, exp.Column) and item.name.lower() == "record_date" for item in node.walk()
    )


def _is_date_literal(node: exp.Expression | None) -> bool:
    """只认日期样式的**字符串**字面量。

    不认数字字面量：`YEARWEEK(record_date, 3) = 40`、`DATE_SUB(:start_date, INTERVAL 1 DAY)`
    里的 40 和 1 都是合法写法，按"任意字面量"拦会误杀正常题。
    """
    if isinstance(node, exp.Literal) and node.is_string:
        try:
            date.fromisoformat(str(node.this))
            return True
        except ValueError:
            return False
    return False


def _check_date_bounds(tree: exp.Expression) -> None:
    """日期条件必须走参数，不能写死字面量——写死就意味着模型可以扩大时间范围。"""
    for node in tree.find_all(exp.Binary):
        if not isinstance(node, (exp.GTE, exp.GT, exp.LTE, exp.LT, exp.EQ, exp.NEQ)):
            continue
        for column, other in ((node.left, node.right), (node.right, node.left)):
            if _mentions_date_column(column) and _is_date_literal(other):
                raise SqlValidationError("literal_date", _DATE_MESSAGE)
    for between in tree.find_all(exp.Between):
        if _mentions_date_column(between.this) and any(
            _is_date_literal(bound) for bound in (between.args.get("low"), between.args.get("high"))
        ):
            raise SqlValidationError("literal_date", _DATE_MESSAGE)
    for in_node in tree.find_all(exp.In):
        if _mentions_date_column(in_node.this) and any(
            _is_date_literal(item) for item in in_node.expressions
        ):
            raise SqlValidationError("literal_date", _DATE_MESSAGE)


def validate(
    sql: str,
    params: dict[str, Any] | None = None,
    *,
    max_rows: int = 500,
    max_joins: int = 2,
    max_depth: int = 3,
    require_columns: tuple[str, ...] = (),
    allow_aggregates: bool = True,
) -> ValidatedQuery:
    """校验一条只读 SQL。

    `require_columns` / `allow_aggregates` 是给变更目标用的：变更要能落到具体记录行，
    所以必须选出 id、且不能是聚合结果（聚合行没有主键可写）。
    """
    params = dict(params or {})
    if not isinstance(sql, str) or not sql.strip():
        raise SqlValidationError("empty_sql", "模型没有给出 SQL")

    try:
        statements = sqlglot.parse(sql, read="mysql", error_level=ErrorLevel.RAISE)
    except SqlglotError as error:
        raise SqlValidationError("parse_error", "SQL 无法解析") from error

    statements = [item for item in statements if item is not None]
    if len(statements) != 1:
        raise SqlValidationError("multi_statement", "只允许一条 SELECT 语句")
    tree = statements[0]

    if not isinstance(tree, (exp.Select, exp.Union)):
        raise SqlValidationError("not_select", "只允许 SELECT 查询")

    for node in tree.walk():
        if isinstance(node, _FORBIDDEN):
            raise SqlValidationError("forbidden_statement", f"不允许的操作：{type(node).__name__}")
        if isinstance(node, (exp.Parameter, exp.SessionParameter)):
            raise SqlValidationError("session_variable", "SQL 不允许读写会话变量")

    _strip_comments(tree)

    cte_names = _cte_names(tree)
    for star in tree.find_all(exp.Star):
        if not isinstance(star.parent, exp.Count):
            raise SqlValidationError("select_star", "请显式列出需要的列，不要用 SELECT *")

    tables_seen: list[str] = []
    for table in tree.find_all(exp.Table):
        name = (table.name or "").lower()
        if not name or name in cte_names:
            continue
        if table.db and table.db.lower() not in {"calorie_tracker"}:
            raise SqlValidationError("forbidden_schema", "只能查询授权的分析视图")
        if name not in catalog.allowed_table_names():
            raise SqlValidationError("unknown_table", f"没有授权查询的表：{name}")
        tables_seen.append(name)

    allowed_functions = _allowed_function_names()
    for function in tree.find_all(exp.Func):
        if isinstance(function, exp.Anonymous):
            name = function.name.upper()
        else:
            name = function.sql_name().upper()
        if name not in allowed_functions:
            raise SqlValidationError("unknown_function", f"不允许的函数：{name}")

    aliases = _alias_names(tree)
    known_columns = set().union(*catalog.allowed_columns().values())
    for column in tree.find_all(exp.Column):
        qualifier = (column.table or "").lower()
        if qualifier and qualifier in cte_names:
            continue  # CTE 的输出列已在 CTE 内部校验过
        name = column.name.lower()
        if name not in known_columns and name not in aliases:
            raise SqlValidationError("unknown_column", f"没有授权的字段：{name}")
        if column.db and column.db.lower() not in {"calorie_tracker"}:
            raise SqlValidationError("forbidden_schema", "只能查询授权的分析视图")

    _check_date_bounds(tree)
    _check_placeholders(tree, params)

    joins = sum(1 for _ in tree.find_all(exp.Join))
    if joins > max_joins:
        raise SqlValidationError("too_many_joins", "关联表过多")
    if _max_select_depth(tree) > max_depth:
        raise SqlValidationError("too_deep", "子查询层级过深")

    if require_columns:
        projected = {name.lower() for name in tree.named_selects}
        missing = [name for name in require_columns if name.lower() not in projected]
        if missing:
            raise SqlValidationError(
                "missing_key_column", f"目标查询必须选出记录 id（缺少 {', '.join(missing)}）"
            )
    if not allow_aggregates:
        if tree.args.get("group") is not None or any(True for _ in tree.find_all(exp.AggFunc)):
            raise SqlValidationError(
                "aggregate_target", "变更目标不能使用聚合或分组：无法对应到具体记录"
            )

    row_limit: int | None = None
    limit = tree.args.get("limit")
    if limit is not None:
        expression = getattr(limit, "expression", None)
        if isinstance(expression, exp.Literal) and expression.is_int:
            row_limit = max(1, min(int(expression.this), max_rows))
    tree = tree.limit(max_rows + 1)

    return ValidatedQuery(
        sql=_to_pyformat(tree),
        params=params,
        tables=tuple(dict.fromkeys(tables_seen)),
        max_rows=max_rows,
        row_limit=row_limit,
    )
