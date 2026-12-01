"""0012：记录任务支持运动类型。

只加一列 + 一个组合索引，不动已有行：
- `task_type` 默认 `diet_record`，把 0011 建的历史任务原样归到饮食，避免
  "旧任务查不到类型"导致恢复时选错服务；
- 组合索引服务于"按用户 + 类型找活跃任务"，这是每次聊天分流都会走的查询。

不把 `task_type` 并进唯一键：`(user_id, request_id)` 已经能保证一个请求号只
对应一个任务，跨类型复用同一个 requestId 会被摘要校验挡成 409。
"""
from __future__ import annotations

from alembic import op

revision = "0012"
down_revision = "0011"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        ALTER TABLE `ai_workflow_task`
        ADD COLUMN `task_type` varchar(24) NOT NULL DEFAULT 'diet_record'
          COMMENT '记录类型：diet_record / exercise_record'
        """
    )
    # 历史行都是饮食任务，默认值已覆盖；这里显式再写一次，避免某些 MySQL
    # 版本把 ADD COLUMN 的默认值只作用于新行。
    op.execute("UPDATE `ai_workflow_task` SET `task_type` = 'diet_record' WHERE `task_type` = ''")
    op.execute(
        """
        ALTER TABLE `ai_workflow_task`
        ADD KEY `ix_ai_workflow_task_user_type_status` (`user_id`, `task_type`, `status`)
        """
    )


def downgrade() -> None:
    op.execute("ALTER TABLE `ai_workflow_task` DROP KEY `ix_ai_workflow_task_user_type_status`")
    op.execute("ALTER TABLE `ai_workflow_task` DROP COLUMN `task_type`")
