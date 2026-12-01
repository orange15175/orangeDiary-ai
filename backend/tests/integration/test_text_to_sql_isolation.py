"""真实 MySQL 上的隔离验收：只读账号、视图过滤、连接复用不串用户。

跑之前先执行 `python scripts/setup_analytics_db.py`。没有 `TEXT_TO_SQL_DB_URL` 时整组跳过，
不能拿业务账号"假装"只读账号——那是把隔离验证变成演戏。
"""

import asyncio
import unittest
from urllib.parse import unquote, urlsplit

import asyncmy
import pytest

from app.config import Settings
from app.text_to_sql import catalog
from app.text_to_sql.read_executor import ReadExecutor
from app.text_to_sql.sql_validator import validate

SETTINGS = Settings.from_env()
RO_URL = SETTINGS.text_to_sql_db_url.strip()
pytestmark = pytest.mark.integration
APP_URL = SETTINGS.database_url.strip()


def _dsn(url: str) -> dict:
    parts = urlsplit(url)
    return {
        "host": parts.hostname or "127.0.0.1",
        "port": parts.port or 3306,
        "user": unquote(parts.username or ""),
        "password": unquote(parts.password or ""),
        "db": (parts.path or "/").lstrip("/") or "calorie_tracker",
    }


def run(coro):
    return asyncio.run(coro)


@unittest.skipUnless(RO_URL, "未配置 TEXT_TO_SQL_DB_URL，跳过真实隔离验收")
class ReadOnlyIsolationTests(unittest.TestCase):
    def test_readonly_account_cannot_touch_base_table(self):
        async def body():
            conn = await asyncmy.connect(**_dsn(RO_URL))
            try:
                cursor = conn.cursor()
                with self.assertRaises(asyncmy.errors.OperationalError) as ctx:
                    await cursor.execute("SELECT COUNT(*) FROM diet_record")
                self.assertEqual(ctx.exception.args[0], 1142)
            finally:
                conn.close()

        run(body())

    def test_views_match_catalog(self):
        async def body():
            conn = await asyncmy.connect(**_dsn(RO_URL))
            try:
                cursor = conn.cursor()
                for table in catalog.TABLES:
                    await cursor.execute(
                        "SELECT column_name FROM information_schema.columns "
                        "WHERE table_schema = DATABASE() AND table_name = %s",
                        (table.name,),
                    )
                    live = {row[0].lower() for row in await cursor.fetchall()}
                    declared = {column.name for column in table.columns}
                    self.assertEqual(live, declared, f"{table.name} 的视图列与目录不一致")
            finally:
                conn.close()

        run(body())

    def test_two_users_do_not_leak_into_each_other(self):
        async def body():
            owner = await asyncmy.connect(**_dsn(APP_URL))
            try:
                cursor = owner.cursor()
                await cursor.execute(
                    "SELECT user_id, COUNT(*) FROM diet_record GROUP BY user_id "
                    "HAVING COUNT(*) > 1 ORDER BY 2 DESC LIMIT 2"
                )
                pairs = [(int(row[0]), int(row[1])) for row in await cursor.fetchall()]
            finally:
                owner.close()
            self.assertEqual(len(pairs), 2, "至少需要两个有记录的用户才能验证隔离")

            query = validate("SELECT COUNT(*) AS n FROM analytics_diet")
            executor = ReadExecutor(RO_URL, max_rows=10, timeout_ms=3000, pool_size=1)
            try:
                # 交替执行两次：连接池复用是串用户最容易发生的地方。
                for _ in range(2):
                    for user_id, expected in pairs:
                        result = await executor.run(query, user_id)
                        self.assertEqual(int(result.rows[0][0]), expected, f"user {user_id} 行数不符")
            finally:
                await executor.close()

        run(body())

    def test_truncation_flag_and_row_cap(self):
        async def body():
            owner = await asyncmy.connect(**_dsn(APP_URL))
            try:
                cursor = owner.cursor()
                await cursor.execute(
                    "SELECT user_id FROM diet_record GROUP BY user_id ORDER BY COUNT(*) DESC LIMIT 1"
                )
                user_id = int((await cursor.fetchone())[0])
            finally:
                owner.close()
            query = validate("SELECT id, record_date FROM analytics_diet")
            executor = ReadExecutor(RO_URL, max_rows=5, timeout_ms=3000, pool_size=1)
            try:
                result = await executor.run(query, user_id)
            finally:
                await executor.close()
            self.assertEqual(len(result.rows), 5)
            self.assertTrue(result.truncated)

        run(body())


if __name__ == "__main__":
    unittest.main()
