"""CLI 公共根应用与终端输出辅助函数。"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any, NoReturn

import typer
from farlog import getLogger
from tqdm import tqdm

logger = getLogger("funflix")

app = typer.Typer(help="funflix 命令行工具")
db_app = typer.Typer(help="数据库迁移与检查", no_args_is_help=True)
source_app = typer.Typer(help="采集源管理与采集", no_args_is_help=True)
sync_app = typer.Typer(help="本地库与远端库同步（自建 self-hosted runner）", no_args_is_help=True)
user_app = typer.Typer(help="登录账号管理", no_args_is_help=True)
invite_app = typer.Typer(help="注册邀请码管理", no_args_is_help=True)
canon_app = typer.Typer(help="搜索结果归一（Work 实体 + 季子层）", no_args_is_help=True)
repair_app = typer.Typer(help="持续修复（规则更新后把旧数据刷对）", no_args_is_help=True)
app.add_typer(db_app, name="db")
app.add_typer(canon_app, name="canon")
app.add_typer(repair_app, name="repair")
app.add_typer(source_app, name="source")
app.add_typer(sync_app, name="sync")
app.add_typer(user_app, name="user")
app.add_typer(invite_app, name="invite")


# --- 输出 helpers ------------------------------------------------------------


def _run[T](factory: Callable[[], Awaitable[T]]) -> T:
    """跑一个协程；退出前释放异步引擎，避免交互式菜单多次调用撞上已关闭的事件循环。"""
    from funflix.base.db import dispose_engine

    async def _runner() -> T:
        try:
            return await factory()
        finally:
            await dispose_engine()

    return asyncio.run(_runner())


def _fail(message: str) -> NoReturn:
    typer.secho(message, fg=typer.colors.RED, err=True)
    raise typer.Exit(1)


def _ok(message: str) -> None:
    typer.secho(message, fg=typer.colors.GREEN)


def _warn(message: str) -> None:
    typer.secho(message, fg=typer.colors.YELLOW)


def _dim(message: str) -> None:
    typer.secho(message, fg=typer.colors.BRIGHT_BLACK)


def _heading(message: str) -> None:
    typer.secho(message, fg=typer.colors.CYAN, bold=True)


def _width(text: str) -> int:
    """显示宽度。中文占两格，不算的话表格会错位。"""
    return sum(2 if ord(ch) > 0x2E80 else 1 for ch in text)


def _table(rows: list[list[Any]], headers: list[str]) -> None:
    """按列宽对齐打印一张表，表头用暗色。列宽按中文占两格计算。"""
    cells = [[str(c) for c in row] for row in rows]
    widths = [
        max([_width(headers[i])] + [_width(row[i]) for row in cells]) for i in range(len(headers))
    ]

    def render(values: list[str]) -> str:
        """把一行单元格按算好的列宽右侧补空格拼成一行。"""
        return "  ".join(v + " " * (widths[i] - _width(v)) for i, v in enumerate(values))

    _dim(render(headers))
    for row in cells:
        typer.echo(render(row))


def _progress(items: list[Any], desc: str, unit: str) -> Any:
    """统一的进度条。只有多于一项时才显示，避免单条任务被进度条刷屏。"""
    return tqdm(items, desc=desc, unit=unit, leave=False, disable=len(items) <= 1)
