"""0015：`ai_chat_trace` 记录数据查询的阶段性指标。

M5 要求「记录 trace ID、阶段耗时、目录/模型版本、结果状态和行数；避免记录用户
完整健康数据、凭据或原始 SQL 参数」。原来的追踪表只有检索侧字段（source_count /
retrieval_ms / rerank_state），数据查询走的是另一条链路，落进来只有一个 intent，
既看不出慢在生成还是执行，也分不清「没结果」是空表还是超时。

新增字段的取舍：

- `data_kind` = query / change：同一张表里两类链路分开统计，不靠 intent 猜。
- `generate_ms` / `execute_ms`：模型调用与只读执行分开，这是排障最常问的两段。
- `catalog_version` / `prompt_version`：口径和提示词都会改，不记版本事后无法解释
  "同一道题上个月对、这个月错"。
- `row_count` / `data_status`：结果状态必须能区分 ok / empty / truncated / failed，
  把"超时"记成"空结果"是最坏的一种错误。
- `failure_code`：只存短码（unsupported / timeout / validation:xxx），不存错误详情。
- `data_tables`：模型实际选了哪张视图，用来评 Schema 召回；只是视图名，不含数据。

**不存**：SQL 原文、SQL 参数、结果行内容、用户完整问题（沿用前 20 字 + 哈希）。
"""
from __future__ import annotations

from alembic import op

revision = "0015"
down_revision = "0014"
branch_labels = None
depends_on = None

_COLUMNS = (
    ("data_kind", "varchar(16) NULL COMMENT 'query/change；非数据查询为空'"),
    ("data_status", "varchar(16) NULL COMMENT 'ok/empty/truncated/failed/planned/unsupported'"),
    ("catalog_version", "varchar(32) NULL COMMENT '语义目录版本'"),
    ("prompt_version", "varchar(32) NULL COMMENT '生成场景提示词版本'"),
    ("row_count", "int NULL COMMENT '返回行数；变更类为影响行数'"),
    ("generate_ms", "int NULL COMMENT '模型生成耗时'"),
    ("execute_ms", "int NULL COMMENT '只读执行耗时'"),
    ("failure_code", "varchar(64) NULL COMMENT '失败短码，不含详情'"),
    ("data_tables", "varchar(128) NULL COMMENT '模型选中的视图名，逗号分隔'"),
)


def upgrade() -> None:
    for name, definition in _COLUMNS:
        if _has_column(name):
            continue
        op.execute(f"ALTER TABLE `ai_chat_trace` ADD COLUMN `{name}` {definition}")


def downgrade() -> None:
    for name, _ in _COLUMNS:
        if _has_column(name):
            op.execute(f"ALTER TABLE `ai_chat_trace` DROP COLUMN `{name}`")


def _has_column(name: str) -> bool:
    conn = op.get_bind()
    return bool(
        conn.exec_driver_sql(
            """
            SELECT COUNT(*) FROM information_schema.columns
            WHERE table_schema = DATABASE() AND table_name = 'ai_chat_trace'
              AND column_name = %s
            """,
            (name,),
        ).scalar()
    )
