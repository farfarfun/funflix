"""数据库迁移与维护命令（`funflix db ...`）。"""

from __future__ import annotations

from typing import Annotated

import typer

from funflix.base.config import get_settings
from funflix.cli.common import _dim, _ok, _run, _table, _warn, db_app

# --- db ----------------------------------------------------------------------


def _alembic_config():
    """定位 alembic 配置与迁移脚本。

    两种运行场景都要成立：

    - **装出来的包**：配置和 migrations/ 都在 `funflix/` 包内（见 pyproject 的
      force-include）。此时不能依赖当前工作目录 —— 用户在任何目录敲
      `funflix db upgrade` 都该能建库。
    - **源码仓库里开发**：包内没有这两个文件，回落到仓库根目录那份。

    `script_location` 一律显式覆盖成绝对路径：alembic.ini 里写的是相对路径
    `migrations`，它按 cwd 解析，装包场景下必然找不到。
    """
    import pathlib

    from alembic.config import Config

    pkg = pathlib.Path(__file__).resolve().parent.parent
    packaged_ini = pkg / "alembic.ini"
    packaged_migrations = pkg / "migrations"

    if packaged_ini.is_file():
        cfg = Config(str(packaged_ini))
        if packaged_migrations.is_dir():
            cfg.set_main_option("script_location", str(packaged_migrations))
        return cfg

    # 源码仓库：包目录是 src/funflix，仓库根在它的上两级
    repo_root = pkg.parent.parent
    repo_ini = repo_root / "alembic.ini"
    if repo_ini.is_file():
        cfg = Config(str(repo_ini))
        cfg.set_main_option("script_location", str(repo_root / "migrations"))
        return cfg

    # 都找不到就按老行为走 cwd，让 alembic 自己报它的错
    return Config("alembic.ini")


@db_app.command("upgrade")
def db_upgrade(revision: str = "head") -> None:
    """执行数据库迁移。"""
    from alembic import command

    command.upgrade(_alembic_config(), revision)
    _ok(f"已迁移到 {revision}")


@db_app.command("downgrade")
def db_downgrade(revision: Annotated[str, typer.Argument(help="目标版本，如 -1")]) -> None:
    """回滚迁移。"""
    from alembic import command

    command.downgrade(_alembic_config(), revision)
    _ok(f"已回滚到 {revision}")


@db_app.command("current")
def db_current() -> None:
    """显示当前数据库版本。"""
    from alembic import command

    command.current(_alembic_config(), verbose=True)


@db_app.command("revision")
def db_revision(message: Annotated[str, typer.Option("-m", "--message")]) -> None:
    """按模型变更自动生成迁移脚本。"""
    from alembic import command

    command.revision(_alembic_config(), message=message, autogenerate=True)


#: 重建时清空的数据表。顺序按外键依赖从下游到上游排，
#: 即便不用 CASCADE 也能安全删。
@db_app.command("reset")
def db_reset(
    keep_documents: Annotated[
        bool, typer.Option("--keep-documents", help="保留原始文本，只重建下游解析结果")
    ] = False,
    keep_cursors: Annotated[
        bool, typer.Option("--keep-cursors", help="保留采集水位（清空原始文本时不要用）")
    ] = False,
    purge_checks: Annotated[
        bool, typer.Option("--purge-checks", help="连校验历史（link_check）一起清空，默认保留")
    ] = False,
    yes: Annotated[bool, typer.Option("--yes", "-y", help="跳过确认")] = False,
) -> None:
    """清空数据表并重建。采集源配置保留。

    默认会把采集水位一起归零 —— 原始文本被清空后若水位还留着，
    采集器会认为"都采过了"，重建后一条都拉不回来。

    校验历史（link_check）默认不清空——它按 (provider, share_id) 锚定身份，
    不依赖 resource 行；重新解析出同样身份的资源后，用 `funflix db
    relink-checks` 把历史接回来，不用重新探测一遍。真要连它一起清，加
    `--purge-checks`。
    """
    from funflix.base.db import session_scope
    from funflix.services.maintenance import data_tables, reset_pipeline_data

    tables = data_tables(keep_documents=keep_documents, purge_checks=purge_checks)
    _warn(f"将清空：{', '.join(tables)}")
    _warn("采集源配置保留" + ("，水位保留" if keep_cursors or keep_documents else "，采集水位归零"))
    _warn("校验历史清空" if purge_checks else "校验历史保留（可用 db relink-checks 重新接回）")
    if not yes and not typer.confirm("确认执行？此操作不可撤销"):
        raise typer.Abort()

    async def _do():
        async with session_scope() as session:
            return await reset_pipeline_data(
                session,
                keep_documents=keep_documents,
                keep_cursors=keep_cursors,
                purge_checks=purge_checks,
            )

    report = _run(_do)
    _table(
        [[t, report.before[t], report.after[t]] for t in report.before],
        ["表", "重建前", "重建后"],
    )
    if keep_documents:
        _dim(f"已把 {report.documents_requeued} 条原始文本的解析状态重置为待解析")
    _ok("重建完成")


@db_app.command("retag")
def db_retag(
    yes: Annotated[bool, typer.Option("--yes", "-y", help="跳过确认")] = False,
) -> None:
    """按当前规则重新归类已有标签。

    标签维度的判定规则会迭代（比如题材白名单），但规则只影响**新建**的标签 ——
    改规则前存进去的行不会自己变。这条命令把历史数据补齐。

    同一个标签名在新旧维度下各有一行时会合并：关联迁到新行，旧行删除。
    """
    from funflix.base.db import session_scope
    from funflix.services.maintenance import retag_all

    if not yes and not typer.confirm("将重新归类全部标签并合并重复项，继续？"):
        raise typer.Abort()

    async def _do():
        async with session_scope() as session:
            return await retag_all(session)

    report = _run(_do)
    _table(
        [
            ["标签总数", report.total],
            ["改了维度", report.moved],
            ["合并删除", report.merged],
            ["修正计数", report.recounted],
        ],
        ["项", "数量"],
    )
    _ok("标签重新归类完成")


@db_app.command("requeue")
def db_requeue(
    yes: Annotated[bool, typer.Option("--yes", "-y", help="跳过确认")] = False,
) -> None:
    """把「新支持的网盘」的历史资源放回校验队列。

    落库时还不支持的网盘会被写成 unsupported 且不排复查时间，之后即使加了
    探针也永远不会被领取 —— 新链接正常校验、老链接静默地一直停在 unsupported。
    加完探针跑一次这个。
    """
    from funflix.base.db import session_scope
    from funflix.services.maintenance import requeue_now_checkable
    from funflix.services.verify.registry import supported_providers

    _dim("当前可校验：" + ", ".join(p.value for p in supported_providers()))
    if not yes and not typer.confirm("将把这些网盘的 unsupported 资源改回待校验，继续？"):
        raise typer.Abort()

    async def _do() -> int:
        async with session_scope() as session:
            return await requeue_now_checkable(session)

    count = _run(_do)
    if count:
        _ok(f"已重新排队 {count} 条资源")
    else:
        typer.echo("没有需要重新排队的资源")


@db_app.command("cleanup-resources")
def db_cleanup_resources(
    yes: Annotated[bool, typer.Option("--yes", "-y", help="跳过确认")] = False,
) -> None:
    """重分类城通链接，并清除频道自宣、短链、资料页和播放页。"""
    from funflix.base.db import session_scope
    from funflix.services.maintenance import cleanup_resources

    if not yes and not typer.confirm("将合并重复城通资源并删除黑名单链接，继续？"):
        raise typer.Abort()

    async def _do():
        async with session_scope() as session:
            return await cleanup_resources(session)

    report = _run(_do)
    _table(
        [
            ["扫描 other", report.other_scanned],
            ["识别城通", report.ctfile_found],
            ["重分类城通", report.ctfile_reclassified],
            ["合并重复", report.duplicates_merged],
            ["删除黑名单", report.blacklisted_deleted],
            ["重算作品", report.media_recounted],
        ],
        ["项", "数量"],
    )
    _ok("资源清理完成")


@db_app.command("prune-works")
def db_prune_works(
    limit: Annotated[
        int | None,
        typer.Option("--limit", help="每一级最多删多少行，用于分轮磨完积压；默认删到没有为止"),
    ] = None,
    yes: Annotated[bool, typer.Option("--yes", "-y", help="跳过确认")] = False,
) -> None:
    """删掉空壳：先删没有资源的季，再删没有季的作品。

    空壳是一条链 —— 资源没了季就空了，季没了作品就空了。季那一级是 rehome /
    merge 和资源清理的残留，作品那一级是 media 搬走或被合并掉之后没人负责删的
    原作品。两级都会在界面上显示成一行「0 条资源」，点进去什么都没有。

    顺序不能反：先删作品的话，那些还挂着空季的作品看着不空，一轮下来界面上的
    「0 条资源」一行都不会少。不带 `--limit` 时一轮就收敛；带了就反复跑到两个
    删除数都是 0 —— 每一步都是幂等的。

    判定只认「真的没有下级」，不信 `season_count` / `resource_count` 这类冗余
    计数 —— 理由见 `services/maintenance.py::_empty_work_ids`。
    """
    from funflix.base.db import session_scope
    from funflix.services.maintenance import prune_empty_shells

    if not yes and not typer.confirm("将删除没有资源的空壳季和没有季的空壳作品，继续？"):
        raise typer.Abort()

    async def _do():
        async with session_scope() as session:
            return await prune_empty_shells(session, limit=limit)

    report = _run(_do)
    _table(
        [
            ["删除空壳季", report.media.deleted],
            ["删除空壳作品", report.works.deleted],
            ["本轮没排上", report.remaining],
        ],
        ["项", "数量"],
    )
    if report.remaining:
        _warn(f"还有 {report.remaining} 行没排上（--limit 截断），再跑一轮")
    _ok("空壳清理完成")


@db_app.command("relink-checks")
def db_relink_checks(
    yes: Annotated[bool, typer.Option("--yes", "-y", help="跳过确认")] = False,
) -> None:
    """用已有校验历史恢复重新解析后新建资源的校验状态。

    典型顺序：`db reset --keep-documents` 清空重建 resource → 重新跑一遍
    `parse` → 这条命令。`link_check` 跟 resource 没有外键，完全独立存储，
    只按 (provider, share_id) 找回每条链接最新一条历史，把新 resource 的
    check_status/last_checked_at/next_check_at 恢复回去，不用重新探测。
    """
    from funflix.base.db import session_scope
    from funflix.services.maintenance import relink_checks

    if not yes and not typer.confirm("将按 (provider, share_id) 恢复校验状态，继续？"):
        raise typer.Abort()

    async def _do():
        async with session_scope() as session:
            return await relink_checks(session)

    report = _run(_do)
    rows: list[list[object]] = [["恢复状态", report.hydrated]]
    if report.conflicted:
        rows.append(["撞车放弃", report.conflicted])
    _table(rows, ["项", "数量"])
    if report.conflicted:
        # 不算失败：这些行留在 UNCHECKED，verify 会照常探，只是省不下那次请求。
        _warn(f"有 {report.conflicted} 行撞并发写入冲突、重试耗尽，留给 verify 正常探测")
    _ok("校验状态恢复完成")


@db_app.command("reconcile-counters")
def db_reconcile_counters(
    limit: Annotated[
        int | None,
        typer.Option("--limit", help="每级最多修复多少行，默认全量对账"),
    ] = None,
    yes: Annotated[bool, typer.Option("--yes", "-y", help="跳过确认")] = False,
) -> None:
    """对账并修复漂移的季/作品冗余计数（resource_count / valid_resource_count）。"""
    from funflix.base.db import session_scope
    from funflix.services.counters import reconcile_counters

    if not yes and not typer.confirm("将扫描并修复计数漂移的 Media 与 Work 行，继续？"):
        raise typer.Abort()

    async def _do():
        async with session_scope() as session:
            return await reconcile_counters(session, limit=limit)

    report = _run(_do)
    _table(
        [
            ["漂移季（Media）", report.media_drifted],
            ["已修复季", report.media_repaired],
            ["漂移作品（Work）", report.work_drifted],
            ["已修复作品", report.work_repaired],
        ],
        ["项", "数量"],
    )
    _ok("冗余计数对账完成")


@db_app.command("info")
def db_info() -> None:
    """显示当前连接的数据库（只显示方言，URL 含密码不打印）。"""
    settings = get_settings()
    typer.echo(f"  方言    {settings.database_url.split('://', 1)[0]}")
    typer.echo(f"  SQLite  {settings.is_sqlite}")
