"""0011：AI 工作流任务表（LangGraph 饮食记录）。

三张表分别承接"任务状态投影 / 命令回执 / 永久保存结果"。检查点本身不在这里：
它由 langgraph-checkpoint-sqlite 写在 `backend/var/langgraph/checkpoints.sqlite`，
不进 MySQL，也不进仓库。

`request_id` 与 `effect` 的唯一键是并发安全的关键：两个相同请求、两个不同
confirm 同时到达时，数据库唯一键是最后一道闸，不能只靠应用层判断。
"""
from __future__ import annotations

from alembic import op

revision = "0011"
down_revision = "0010"
branch_labels = None
depends_on = None

_TABLES = [
    """
    CREATE TABLE IF NOT EXISTS `ai_workflow_task` (
      `id` bigint NOT NULL AUTO_INCREMENT,
      `task_id` varchar(64) NOT NULL COMMENT '对外暴露的任务号',
      `request_id` varchar(64) NULL COMMENT '新建请求幂等键',
      `request_digest` varchar(64) NULL COMMENT '同一请求号的内容摘要',
      `user_id` bigint NOT NULL,
      `conversation_id` varchar(64) NULL,
      `graph_version` varchar(32) NOT NULL,
      `state_schema_version` int NOT NULL DEFAULT 1,
      `status` varchar(24) NOT NULL,
      `version` int NOT NULL DEFAULT 1 COMMENT '任务版本，命令 CAS 用',
      `preview_version` int NOT NULL DEFAULT 0,
      `expires_at` datetime NULL,
      `result_ref` bigint NULL COMMENT '保存成功后的 diet_record.id',
      `error_code` varchar(64) NULL,
      `created_at` datetime NOT NULL DEFAULT CURRENT_TIMESTAMP,
      `updated_at` datetime NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
      PRIMARY KEY (`id`),
      UNIQUE KEY `uk_ai_wf_task_id` (`task_id`),
      UNIQUE KEY `uk_ai_wf_task_user_request` (`user_id`, `request_id`),
      KEY `ix_ai_workflow_task_user_status` (`user_id`, `status`),
      CONSTRAINT `fk_ai_wf_task_user` FOREIGN KEY (`user_id`) REFERENCES `user` (`id`)
        ON DELETE CASCADE ON UPDATE RESTRICT
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """,
    """
    CREATE TABLE IF NOT EXISTS `ai_workflow_command` (
      `id` bigint NOT NULL AUTO_INCREMENT,
      `task_id` varchar(64) NOT NULL,
      `request_id` varchar(64) NOT NULL,
      `payload_hash` varchar(64) NOT NULL,
      `action` varchar(24) NOT NULL,
      `status` varchar(16) NOT NULL DEFAULT 'accepted',
      `from_checkpoint` varchar(64) NULL COMMENT '命令占位时所在 checkpoint',
      `from_version` int NULL,
      `to_version` int NULL,
      `response` json NULL,
      `created_at` datetime NOT NULL DEFAULT CURRENT_TIMESTAMP,
      PRIMARY KEY (`id`),
      UNIQUE KEY `uk_ai_wf_command_task_request` (`task_id`, `request_id`),
      KEY `ix_ai_workflow_command_task` (`task_id`)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """,
    """
    CREATE TABLE IF NOT EXISTS `ai_workflow_effect` (
      `id` bigint NOT NULL AUTO_INCREMENT,
      `task_id` varchar(64) NOT NULL,
      `action_type` varchar(24) NOT NULL,
      `operation_id` varchar(64) NOT NULL,
      `request_digest` varchar(64) NOT NULL,
      `record_id` bigint NULL,
      `result` json NULL,
      `created_at` datetime NOT NULL DEFAULT CURRENT_TIMESTAMP,
      PRIMARY KEY (`id`),
      UNIQUE KEY `uk_ai_wf_effect_task_action` (`task_id`, `action_type`),
      KEY `ix_ai_workflow_effect_task` (`task_id`)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """,
]


def upgrade() -> None:
    for statement in _TABLES:
        op.execute(statement)


def downgrade() -> None:
    # 只删本 revision 建的表；checkpoint 文件不在数据库里，需要人工处理。
    for table in ("ai_workflow_effect", "ai_workflow_command", "ai_workflow_task"):
        op.execute(f"DROP TABLE IF EXISTS `{table}`")
