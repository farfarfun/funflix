"""为流水线大盘与采集源统计补齐 PostgreSQL 覆盖索引（CONCURRENTLY 非阻塞建索引）。

Revision ID: f3a4b5c6d7e8
Revises: e2f3a4b5c6d7
Create Date: 2026-12-01

线上实测（260 万~570 万行表规模）：
- `ix_link_check_checked_at_status`：消除 7 日趋势对 571 万行 link_check 全表扫描（11.6s → 毫秒级）
- `ix_raw_document_source_status`（INCLUDE id）：让采集源统计走 Index-Only Scan，避开 5.5GB 堆表
- `ix_resource_provider_status`：让网盘×状态分布统计走 Index-Only Scan
- `ix_extraction_model_tokens`（INCLUDE tokens）：让抽取器用量汇总避开 1.9GB JSON 堆表
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "f3a4b5c6d7e8"
down_revision: str | None = "e2f3a4b5c6d7"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _is_postgresql() -> bool:
    return op.get_bind().dialect.name == "postgresql"


def upgrade() -> None:
    if not _is_postgresql():
        return
    with op.get_context().autocommit_block():
        op.execute(
            "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_link_check_checked_at_status "
            "ON link_check (checked_at, status)"
        )
        op.execute(
            "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_raw_document_source_status "
            "ON raw_document (source_id, parse_status) INCLUDE (id)"
        )
        op.execute(
            "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_resource_provider_status "
            "ON resource (provider, check_status)"
        )
        op.execute(
            "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_extraction_model_tokens "
            "ON extraction (model) INCLUDE (input_tokens, output_tokens)"
        )


def downgrade() -> None:
    if not _is_postgresql():
        return
    with op.get_context().autocommit_block():
        op.execute("DROP INDEX CONCURRENTLY IF EXISTS ix_extraction_model_tokens")
        op.execute("DROP INDEX CONCURRENTLY IF EXISTS ix_resource_provider_status")
        op.execute("DROP INDEX CONCURRENTLY IF EXISTS ix_raw_document_source_status")
        op.execute("DROP INDEX CONCURRENTLY IF EXISTS ix_link_check_checked_at_status")
