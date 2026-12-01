"""建立 text-to-SQL 的只读账号与分析视图，并当场验证隔离。

用法（需要 root，业务账号没有 DDL 权限）：

    export ANALYTICS_DB_ROOT_URL='mysql+asyncmy://root:<pw>@127.0.0.1:3306/calorie_tracker'
    python scripts/setup_analytics_db.py

脚本可重复执行：视图与函数每次重建，账号密码优先沿用 `.env` 里已有的
`TEXT_TO_SQL_DB_URL`，没有才生成新的并写回 `.env`。不要把密码提交进 git。

验证项（任一不通过就以非 0 退出，不能进入自由 SQL 执行）：

1. 只读账号未设置会话变量时返回 0 行（默认安全）；
2. 设置 `@current_user_id` 后只返回该用户的行，换用户行数随之变化；
3. 清除会话变量后重新回到 0 行（连接池复用不串数据）；
4. 只读账号读底表被拒绝；
5. 只读账号写操作被拒绝。
"""

from __future__ import annotations

import asyncio
import os
import re
import secrets
import sys
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit

import asyncmy
from asyncmy.errors import OperationalError, ProgrammingError

ROOT = Path(__file__).resolve().parent.parent
SQL_PATH = ROOT / "deploy" / "analytics" / "001_readonly_views.sql"
ENV_PATH = ROOT / ".env"
READONLY_USER = "orange_diary_ro"
DENIED_CODES = {1044, 1142, 1143}  # 库/表/列权限拒绝


def _parse_mysql_url(raw: str) -> dict[str, object]:
    parts = urlsplit(raw)
    if parts.scheme not in {"mysql", "mysql+asyncmy"}:
        raise SystemExit(f"只支持 mysql+asyncmy:// 形式的 URL，收到 {parts.scheme!r}")
    return {
        "host": parts.hostname or "127.0.0.1",
        "port": parts.port or 3306,
        "user": unquote(parts.username or ""),
        "password": unquote(parts.password or ""),
        "db": (parts.path or "/").lstrip("/") or "calorie_tracker",
    }


def _existing_readonly_password() -> str | None:
    if not ENV_PATH.exists():
        return None
    for line in ENV_PATH.read_text(encoding="utf-8").splitlines():
        if line.startswith("TEXT_TO_SQL_DB_URL="):
            value = line.split("=", 1)[1].strip()
            if value:
                return unquote(urlsplit(value).password or "") or None
    return None


def _statements(sql: str) -> list[str]:
    """按分号切语句；本文件没有存储过程，不需要处理 DELIMITER。"""
    without_comments = re.sub(r"--[^\n]*", "", sql)
    return [chunk.strip() for chunk in without_comments.split(";") if chunk.strip()]


def _write_env(password: str, db: str) -> None:
    url = f"mysql+asyncmy://{READONLY_USER}:{quote(password, safe='')}@127.0.0.1:3306/{db}"
    lines = ENV_PATH.read_text(encoding="utf-8").splitlines() if ENV_PATH.exists() else []
    lines = [line for line in lines if not line.startswith("TEXT_TO_SQL_DB_URL=")]
    lines.append(f"TEXT_TO_SQL_DB_URL={url}")
    ENV_PATH.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _errcode(error: Exception) -> int | None:
    for arg in error.args:
        if isinstance(arg, int):
            return arg
    return None


async def _connect(config: dict[str, object], user: str, password: str):
    return await asyncmy.connect(
        host=config["host"],
        port=config["port"],
        user=user,
        password=password,
        db=config["db"],
        autocommit=True,
    )


async def _owner_counts(config: dict[str, object]) -> list[tuple[int, int]]:
    conn = await _connect(config, str(config["user"]), str(config["password"]))
    try:
        cur = conn.cursor()
        await cur.execute(
            "SELECT user_id, COUNT(*) FROM diet_record GROUP BY user_id ORDER BY 2 DESC LIMIT 2"
        )
        return [(int(row[0]), int(row[1])) for row in await cur.fetchall()]
    finally:
        conn.close()


async def _verify(config: dict[str, object], password: str) -> None:
    failures: list[str] = []
    ro = await _connect(config, READONLY_USER, password)
    try:
        cur = ro.cursor()

        await cur.execute("SET @current_user_id = NULL")
        await cur.execute("SELECT COUNT(*) FROM analytics_diet")
        if (await cur.fetchone())[0] != 0:
            failures.append("未设置会话变量时视图仍有数据")

        for label, statement in (
            ("读底表", "SELECT COUNT(*) FROM diet_record"),
            ("写视图", "INSERT INTO analytics_food (food_id, food_name) VALUES (1, 'probe')"),
        ):
            try:
                await cur.execute(statement)
                failures.append(f"只读账号{label}成功（应被拒绝）")
            except (OperationalError, ProgrammingError) as error:
                if _errcode(error) in DENIED_CODES:
                    print(f"✓ {label}被拒绝: {error.args[1] if len(error.args) > 1 else ''}")
                else:
                    failures.append(f"{label}出现意外错误：{error}")

        pairs = await _owner_counts(config)
        if len(pairs) < 2:
            failures.append("库里不足两个有记录的用户，无法验证双用户隔离")
        else:
            actual: list[int] = []
            for user_id, _ in pairs:
                await cur.execute("SET @current_user_id = %s", (user_id,))
                await cur.execute("SELECT COUNT(*) FROM analytics_diet")
                actual.append(int((await cur.fetchone())[0]))
            # 会话变量残留会让下一次查询串用户，这里必须回到 0。
            await cur.execute("SET @current_user_id = NULL")
            await cur.execute("SELECT COUNT(*) FROM analytics_diet")
            if (await cur.fetchone())[0] != 0:
                failures.append("清除会话变量后仍有数据")
            expected = [count for _, count in pairs]
            if actual != expected:
                failures.append(f"双用户隔离不符：期望 {expected}，实际 {actual}")
            else:
                print(
                    f"✓ 双用户隔离：user_id {pairs[0][0]} → {actual[0]} 行，"
                    f"{pairs[1][0]} → {actual[1]} 行，未设置 → 0 行"
                )
    finally:
        ro.close()

    if failures:
        raise SystemExit("隔离验证未通过：\n  - " + "\n  - ".join(failures))


async def main() -> None:
    raw = os.getenv("ANALYTICS_DB_ROOT_URL", "").strip()
    if not raw:
        raise SystemExit(
            "缺少 ANALYTICS_DB_ROOT_URL（形如 mysql+asyncmy://root:<pw>@127.0.0.1:3306/calorie_tracker）"
        )
    config = _parse_mysql_url(raw)
    password = _existing_readonly_password() or secrets.token_urlsafe(24)

    conn = await _connect(config, str(config["user"]), str(config["password"]))
    try:
        cur = conn.cursor()
        sql = SQL_PATH.read_text(encoding="utf-8").replace("__READONLY_PASSWORD__", password)
        for statement in _statements(sql):
            await cur.execute(statement)
        print(f"✓ 已重建视图与只读账号 {READONLY_USER}")
    finally:
        conn.close()

    await _verify(config, password)
    _write_env(password, str(config["db"]))
    print("M0 隔离验收通过，已写入 TEXT_TO_SQL_DB_URL。")


if __name__ == "__main__":
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    asyncio.run(main())
