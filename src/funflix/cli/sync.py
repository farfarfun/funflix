"""本地库与远端库同步命令（`funflix sync ...`）。"""

from __future__ import annotations

from typing import TYPE_CHECKING, Annotated, Literal

import typer

from funflix.base.config import get_settings
from funflix.cli.common import _ok, _run, _table, _warn, sync_app

if TYPE_CHECKING:
    from funflix.services.sync import SyncReport


# --- sync ----------------------------------------------------------------------


def _print_sync_report(report: SyncReport) -> None:
    _table(
        [[t.table, t.fetched, t.applied, t.skipped_conflicts] for t in report.tables],
        ["表", "拉到", "应用", "冲突跳过"],
    )
    if report.total_skipped:
        _warn(f"共 {report.total_skipped} 行因业务唯一键冲突被跳过，详见日志")


def _resolve_sync_tables(job: str | None) -> tuple[str, ...] | None:
    """`--job` 给定时按 `JOB_TABLES` 收窄同步范围；不给时同步全部表（人工场景）。"""
    from funflix.services.sync import JOB_TABLES

    if job is None:
        return None
    try:
        return JOB_TABLES[job]
    except KeyError:
        raise typer.BadParameter(f"未知 job: {job!r}，可选值：{', '.join(JOB_TABLES)}") from None


async def _run_sync_direction(
    direction: Literal["pull", "push"], tables: tuple[str, ...] | None
) -> SyncReport:
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from funflix.base.config import Settings
    from funflix.base.db import create_engine, session_scope
    from funflix.services import sync as sync_service

    remote_engine = create_engine(Settings(database_url=get_settings().remote_database_url))
    try:
        remote_maker = async_sessionmaker(remote_engine, expire_on_commit=False)
        async with session_scope() as local, remote_maker() as remote:
            action = sync_service.pull if direction == "pull" else sync_service.push
            return await action(local, remote, tables=tables)
    finally:
        await remote_engine.dispose()


_JobOption = Annotated[
    str | None,
    typer.Option(help="只同步该 job 需要的表（collect/parse/verify），不给则同步全部表"),
]


@sync_app.command("pull")
def sync_pull(job: _JobOption = None) -> None:
    """从远端库拉取变更到本地库（远端为准，last-write-wins）。"""
    tables = _resolve_sync_tables(job)

    async def _do() -> SyncReport:
        return await _run_sync_direction("pull", tables)

    report = _run(_do)
    _print_sync_report(report)
    _ok(f"拉取完成，共应用 {report.total_applied} 行")


@sync_app.command("push")
def sync_push(job: _JobOption = None) -> None:
    """把本地库的变更推送到远端库（按行 last-write-wins，冲突跳过不中断整批）。"""
    tables = _resolve_sync_tables(job)

    async def _do() -> SyncReport:
        return await _run_sync_direction("push", tables)

    report = _run(_do)
    _print_sync_report(report)
    _ok(f"推送完成，共应用 {report.total_applied} 行")
