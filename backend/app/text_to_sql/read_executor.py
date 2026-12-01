"""只读执行层：独立只读账号 + 只读事务 + 会话级用户上下文。

隔离靠三件事叠加，缺一不可：

1. 账号 `orange_diary_ro` 只对两张视图有 SELECT，读底表直接被 MySQL 拒绝
   （见 `deploy/analytics/001_readonly_views.sql` 与 `scripts/setup_analytics_db.py` 的验收）。
2. 每次查询前在**当前连接**上设置 `@current_user_id`，视图据此过滤；查询结束无论
   成功失败都清除，避免连接池复用把上一个用户的行带出来。
3. 事务声明为 READ ONLY，即使账号权限被误改，也写不进去。

注意：这里绝不回落到业务库连接（`DATABASE_URL`）。没有只读账号就等于没有隔离，
应当直接不可用，而不是"先跑起来"。
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from typing import Any

import asyncmy
from asyncmy.errors import OperationalError, ProgrammingError

from app.text_to_sql.sql_validator import ValidatedQuery

# MySQL 8.0 的语句级超时错误码：max_execution_time 触发或被 kill。
_TIMEOUT_CODES = {1317, 3024}


class ExecuteError(Exception):
    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(message)


@dataclass(frozen=True)
class QueryResult:
    columns: tuple[str, ...]
    rows: list[tuple[Any, ...]]
    truncated: bool
    elapsed_ms: int


def _parse_url(url: str) -> dict[str, Any]:
    from urllib.parse import unquote, urlsplit

    parts = urlsplit(url)
    if parts.scheme not in {"mysql", "mysql+asyncmy"}:
        raise ExecuteError("bad_dsn", "只读连接串格式不正确")
    return {
        "host": parts.hostname or "127.0.0.1",
        "port": parts.port or 3306,
        "user": unquote(parts.username or ""),
        "password": unquote(parts.password or ""),
        "db": (parts.path or "/").lstrip("/") or "calorie_tracker",
    }


class ReadExecutor:
    def __init__(
        self,
        url: str,
        *,
        max_rows: int = 500,
        timeout_ms: int = 3000,
        pool_size: int = 2,
        max_bytes: int = 512 * 1024,
    ) -> None:
        self._url = url
        self._max_rows = max_rows
        self._timeout_ms = timeout_ms
        self._pool_size = pool_size
        self._max_bytes = max_bytes
        self._pool: Any = None
        self._lock = asyncio.Lock()

    async def _get_pool(self):
        if self._pool is not None:
            return self._pool
        async with self._lock:
            if self._pool is None:
                config = _parse_url(self._url)
                self._pool = await asyncmy.create_pool(
                    minsize=0,
                    maxsize=self._pool_size,
                    autocommit=True,
                    **config,
                )
        return self._pool

    async def run(self, query: ValidatedQuery, user_id: int) -> QueryResult:
        pool = await self._get_pool()
        started = time.perf_counter()
        try:
            async with pool.acquire() as conn:
                cursor = conn.cursor()
                try:
                    await cursor.execute("SET SESSION max_execution_time = %s", (self._timeout_ms,))
                    await cursor.execute("START TRANSACTION READ ONLY")
                    # 用户身份只在这里注入；模型 SQL 里出现 @ 变量会被校验器直接拒绝。
                    await cursor.execute("SET @current_user_id = %s", (int(user_id),))
                    # 服务端 max_execution_time 只管执行，不管网络；再套一层客户端兜底，
                    # 否则上游连接卡住会把整个聊天请求拖到 Java 侧超时。
                    await asyncio.wait_for(
                        cursor.execute(query.sql, query.params),
                        timeout=self._timeout_ms / 1000 + 2,
                    )
                    rows = list(await cursor.fetchmany(self._max_rows + 1))
                    columns = tuple(item[0] for item in (cursor.description or ()))
                finally:
                    await self._reset(conn)
        except (OperationalError, ProgrammingError) as error:
            code = error.args[0] if error.args and isinstance(error.args[0], int) else None
            if code in _TIMEOUT_CODES:
                raise ExecuteError("timeout", "查询超时") from error
            raise ExecuteError("query_failed", "查询执行失败") from error
        except asyncio.TimeoutError as error:
            raise ExecuteError("timeout", "查询超时") from error

        elapsed_ms = int((time.perf_counter() - started) * 1000)
        # 模型写 LIMIT 3 是"用户要前 3 条"，不是"系统截断"，不能标 truncated——
        # 否则解读会补一句"仅展示前 3 行"，把用户自己的要求说成系统限制。
        # 只有"没写 LIMIT"或"写的上限被 max_rows 钳制"才可能是真截断。
        wanted = query.row_limit or self._max_rows
        more = len(rows) > wanted
        truncated = more and (query.row_limit is None or query.row_limit >= self._max_rows)
        rows = rows[:wanted]
        if self._size_of(rows) > self._max_bytes:
            raise ExecuteError("result_too_large", "结果过大，请缩小查询范围")
        return QueryResult(columns=columns, rows=rows, truncated=truncated, elapsed_ms=elapsed_ms)

    async def _reset(self, conn) -> None:
        """清上下文并结束只读事务；连接已断开时直接丢弃，不把脏状态还回池。"""
        cursor = conn.cursor()
        try:
            await cursor.execute("SET @current_user_id = NULL")
            await cursor.execute("ROLLBACK")
        except Exception:  # noqa: BLE001 - 连接坏了就让 asyncmy 丢弃它
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass

    @staticmethod
    def _size_of(rows: list[tuple[Any, ...]]) -> int:
        total = 0
        for row in rows:
            for value in row:
                total += len(value) if isinstance(value, str) else 8
            if total > 512 * 1024 * 2:
                break
        return total

    async def close(self) -> None:
        if self._pool is not None:
            self._pool.close()
            await self._pool.wait_closed()
            self._pool = None
