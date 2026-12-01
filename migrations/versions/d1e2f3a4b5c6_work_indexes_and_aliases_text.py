"""补齐 work 排序/筛选索引，并增加 aliases_text 供 PG 原名/别名 trigram 检索。

Revision ID: d1e2f3a4b5c6
Revises: c9d0e1f2a3b4
Create Date: 2026-12-01
"""

from __future__ import annotations

import json
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "d1e2f3a4b5c6"
down_revision: str | None = "c9d0e1f2a3b4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _is_postgresql() -> bool:
    return op.get_bind().dialect.name == "postgresql"


def _backfill_aliases_text() -> None:
    bind = op.get_bind()
    if _is_postgresql():
        op.execute(
            sa.text(
                """
                UPDATE work
                SET aliases_text = COALESCE(
                    (
                        SELECT string_agg(trim(elem), ' ')
                        FROM jsonb_array_elements_text(work.aliases) AS elem
                        WHERE trim(elem) <> ''
                    ),
                    ''
                )
                WHERE jsonb_typeof(work.aliases) = 'array'
                  AND jsonb_array_length(work.aliases) > 0
                """
            )
        )
        return

    rows = bind.execute(sa.text("SELECT id, aliases FROM work WHERE aliases IS NOT NULL")).all()
    work_table = sa.table(
        "work",
        sa.column("id", sa.Uuid(as_uuid=True)),
        sa.column("aliases_text", sa.Text()),
    )
    for work_id, raw_aliases in rows:
        if isinstance(raw_aliases, str):
            try:
                parsed = json.loads(raw_aliases)
            except ValueError:
                continue
        else:
            parsed = raw_aliases
        if not isinstance(parsed, list) or not parsed:
            continue
        joined = " ".join(p.strip() for p in parsed if isinstance(p, str) and p.strip())
        if joined:
            bind.execute(
                work_table.update().where(work_table.c.id == work_id).values(aliases_text=joined)
            )


def upgrade() -> None:
    op.add_column(
        "work",
        sa.Column("aliases_text", sa.Text(), nullable=False, server_default=""),
    )
    _backfill_aliases_text()

    if _is_postgresql():
        with op.get_context().autocommit_block():
            op.execute(
                "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_work_sort_resources "
                "ON work (resource_count, valid_resource_count, id)"
            )
            op.execute(
                "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_work_sort_valid "
                "ON work (valid_resource_count, resource_count, id)"
            )
            op.execute(
                "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_work_type_year "
                "ON work (media_type, year)"
            )
            op.execute(
                "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_work_original_title_trgm "
                "ON work USING gin (original_title gin_trgm_ops)"
            )
            op.execute(
                "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_work_aliases_text_trgm "
                "ON work USING gin (aliases_text gin_trgm_ops)"
            )
    else:
        op.create_index(
            "ix_work_sort_resources", "work", ["resource_count", "valid_resource_count", "id"]
        )
        op.create_index(
            "ix_work_sort_valid", "work", ["valid_resource_count", "resource_count", "id"]
        )
        op.create_index("ix_work_type_year", "work", ["media_type", "year"])


def downgrade() -> None:
    if _is_postgresql():
        with op.get_context().autocommit_block():
            op.execute("DROP INDEX CONCURRENTLY IF EXISTS ix_work_aliases_text_trgm")
            op.execute("DROP INDEX CONCURRENTLY IF EXISTS ix_work_original_title_trgm")
            op.execute("DROP INDEX CONCURRENTLY IF EXISTS ix_work_type_year")
            op.execute("DROP INDEX CONCURRENTLY IF EXISTS ix_work_sort_valid")
            op.execute("DROP INDEX CONCURRENTLY IF EXISTS ix_work_sort_resources")
    else:
        op.drop_index("ix_work_type_year", table_name="work")
        op.drop_index("ix_work_sort_valid", table_name="work")
        op.drop_index("ix_work_sort_resources", table_name="work")

    op.drop_column("work", "aliases_text")
