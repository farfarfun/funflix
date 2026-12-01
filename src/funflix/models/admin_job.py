"""管理员异步运维任务持久化模型。

把原本只存在单进程内存里的运维任务落库，支持多 worker 实例共享查询与服务重启后保留审计历史。
"""

from __future__ import annotations

from datetime import datetime

import sqlalchemy as sa
from sqlalchemy.orm import Mapped, mapped_column

from funflix.models.base import Base, UTCDateTime, utcnow


class AdminJob(Base):
    """管理员触发的后台异步运维任务记录（采集 / 解析 / 校验 / 富化 / 对账）。"""

    __tablename__ = "admin_job"

    id: Mapped[str] = mapped_column(sa.String(64), primary_key=True)
    kind: Mapped[str] = mapped_column(sa.String(32), nullable=False)
    target: Mapped[str] = mapped_column(sa.String(255), nullable=False)
    target_label: Mapped[str | None] = mapped_column(sa.String(255))
    status: Mapped[str] = mapped_column(sa.String(16), nullable=False, default="queued")
    summary: Mapped[str | None] = mapped_column(sa.Text)
    error: Mapped[str | None] = mapped_column(sa.Text)

    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow, nullable=False)
    started_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime)

    __table_args__ = (
        sa.Index("ix_admin_job_status_created", "status", "created_at"),
        sa.Index("ix_admin_job_created_at", "created_at"),
    )
