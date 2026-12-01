"""0013：给会话消息加 data_result，保存结构化查询结果快照。

text-to-SQL 的表格此前只存在于那一次 SSE 响应里：刷新页面后历史只剩一句话，
用户看到"上个月最高 1487 kcal"却找不到那张表，也没法复核是哪几行算出来的。
所以把结果 DTO 原样存进消息行，随 `/ai/conversation/messages` 一起返回。

为什么单独开列而不是并进 `content`：
- `content` 会被 `build_context()` 拼进下一轮 prompt，表格 JSON 混进去会直接
  污染上下文，还会按 token 计费；
- 结果要按 DTO 渲染（列类型、单位、图表建议），塞进文本就得反解析。

用 MEDIUMTEXT 而不是 JSON 类型：MySQL 的 JSON 列会校验并重排键，历史快照需要
的是"当时长什么样"，不需要被规范化。同时也是为兼容已在跑的 SQLite 开发库。

写入前按 256KB 截断（服务层负责），所以这一列不会出现异常大的行。
"""
from __future__ import annotations

from alembic import op

revision = "0013"
down_revision = "0012"
branch_labels = None
depends_on = None


def upgrade() -> None:
    conn = op.get_bind()
    exists = conn.exec_driver_sql(
        """
        SELECT COUNT(*) FROM information_schema.columns
        WHERE table_schema = DATABASE() AND table_name = 'ai_conversation_message'
          AND column_name = 'data_result'
        """
    ).scalar()
    if exists:
        return
    op.execute(
        """
        ALTER TABLE `ai_conversation_message`
        ADD COLUMN `data_result` mediumtext NULL
          COMMENT '结构化查询结果快照（JSON）；仅数据查询类回答有值'
        """
    )


def downgrade() -> None:
    conn = op.get_bind()
    exists = conn.exec_driver_sql(
        """
        SELECT COUNT(*) FROM information_schema.columns
        WHERE table_schema = DATABASE() AND table_name = 'ai_conversation_message'
          AND column_name = 'data_result'
        """
    ).scalar()
    if exists:
        op.execute("ALTER TABLE `ai_conversation_message` DROP COLUMN `data_result`")
