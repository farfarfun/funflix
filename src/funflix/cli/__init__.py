"""funflix 命令行入口。

按领域拆分为多个子模块，对外保持 `funflix.cli:app` 及既有辅助符号的完全兼容。
"""

from __future__ import annotations

# 按顺序导入子模块，注册所有 Typer 命令与子命令组
from funflix.cli import (  # noqa: F401
    account,
    canon_repair,
    db,
    interactive,
    pipeline,
    source,
    sync,
)
from funflix.cli.common import (
    app,
    canon_app,
    db_app,
    invite_app,
    repair_app,
    source_app,
    sync_app,
    user_app,
)
from funflix.cli.db import _alembic_config
from funflix.cli.sync import _resolve_sync_tables

__all__ = [
    "app",
    "canon_app",
    "db_app",
    "invite_app",
    "repair_app",
    "source_app",
    "sync_app",
    "user_app",
    "_alembic_config",
    "_resolve_sync_tables",
]
