"""0014：受控写操作的变更单表 + 消息行的变更预览快照。

M4 之前所有 text-to-SQL 都是只读。写操作要解决的是"用户确认的是哪一份计划"：
模型生成 → 用户在卡片上看到具体行和前后值 → 点确认才落库。中间可能隔几分钟，
期间目标记录可能被另一台设备改掉，所以必须把计划快照和有效期一起存下来，
确认时逐行复核 before 值，不一致就拒绝而不是覆盖。

`change_id` 唯一即幂等键：重复确认（双击、超时重试、刷新后重放）读回同一条，
不会写第二遍；`(user_id, status)` 索引供"我有没有待确认的变更"这类查询。

`change_preview` 列让刷新后的历史能重新渲染这张卡；卡片状态（可确认/已应用/
已过期）由 `ai_diet_change.status` 决定，不靠前端记忆。

时间字段沿用项目惯例（MySQL datetime，本地时间）。
"""
from __future__ import annotations

from alembic import op

revision = "0014"
down_revision = "0013"
branch_labels = None
depends_on = None


def upgrade() -> None:
    _create_change_table()
    _add_preview_column()


def _create_change_table() -> None:
    conn = op.get_bind()
    exists = conn.exec_driver_sql(
        """
        SELECT COUNT(*) FROM information_schema.tables
        WHERE table_schema = DATABASE() AND table_name = 'ai_diet_change'
        """
    ).scalar()
    if exists:
        return
    op.execute(
        """
        CREATE TABLE `ai_diet_change` (
          `id`            bigint NOT NULL AUTO_INCREMENT,
          `change_id`     varchar(64)  NOT NULL COMMENT '对外变更单号，兼幂等键',
          `user_id`       bigint       NOT NULL,
          `conversation_id` varchar(64) NULL,
          `action`        varchar(16)  NOT NULL COMMENT 'update/delete',
          `status`        varchar(16)  NOT NULL DEFAULT 'PENDING'
                          COMMENT 'PENDING/APPLIED/CANCELLED/EXPIRED',
          `plan_json`     json         NOT NULL COMMENT '计划快照：目标行 before/after 与口径',
          `applied_count` int          NULL,
          `result_json`   json         NULL COMMENT '执行结果，重复确认识别原结果',
          `expires_at`    datetime     NOT NULL,
          `applied_at`    datetime     NULL,
          `created_at`    datetime     NOT NULL DEFAULT CURRENT_TIMESTAMP,
          `updated_at`    datetime     NOT NULL DEFAULT CURRENT_TIMESTAMP
                          ON UPDATE CURRENT_TIMESTAMP,
          PRIMARY KEY (`id`),
          UNIQUE KEY `uk_ai_diet_change_id` (`change_id`),
          KEY `ix_ai_diet_change_user_id` (`user_id`),
          KEY `ix_ai_diet_change_user_status` (`user_id`, `status`),
          CONSTRAINT `fk_ai_diet_change_user` FOREIGN KEY (`user_id`)
            REFERENCES `user` (`id`) ON DELETE CASCADE
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
          COMMENT='AI 饮食变更单：预览确认后才执行写入'
        """
    )


def _add_preview_column() -> None:
    """消息行加 change_preview：刷新后能重新渲染变更卡并显示真实状态。"""
    conn = op.get_bind()
    exists = conn.exec_driver_sql(
        """
        SELECT COUNT(*) FROM information_schema.columns
        WHERE table_schema = DATABASE() AND table_name = 'ai_conversation_message'
          AND column_name = 'change_preview'
        """
    ).scalar()
    if exists:
        return
    op.execute(
        """
        ALTER TABLE `ai_conversation_message`
        ADD COLUMN `change_preview` mediumtext NULL
          COMMENT '变更预览快照（JSON）；仅生成过变更卡的回答有值'
        """
    )


def downgrade() -> None:
    conn = op.get_bind()
    has_column = conn.exec_driver_sql(
        """
        SELECT COUNT(*) FROM information_schema.columns
        WHERE table_schema = DATABASE() AND table_name = 'ai_conversation_message'
          AND column_name = 'change_preview'
        """
    ).scalar()
    if has_column:
        op.execute("ALTER TABLE `ai_conversation_message` DROP COLUMN `change_preview`")

    exists = conn.exec_driver_sql(
        """
        SELECT COUNT(*) FROM information_schema.tables
        WHERE table_schema = DATABASE() AND table_name = 'ai_diet_change'
        """
    ).scalar()
    if exists:
        op.execute("DROP TABLE `ai_diet_change`")
