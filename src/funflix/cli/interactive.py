"""交互式菜单与顶层回调入口。"""

from __future__ import annotations

from typing import Annotated, Any

import click
import questionary
import typer

from funflix import __version__
from funflix.cli.common import _dim, _run, _warn, _width, app
from funflix.cli.pipeline import _print_work_detail, _search_work_rows


def _version_callback(value: bool) -> None:
    if value:
        typer.echo(__version__)
        raise typer.Exit()


@app.callback(invoke_without_command=True)
def _main(
    ctx: typer.Context,
    version: Annotated[
        bool,
        typer.Option(
            "--version", callback=_version_callback, is_eager=True, help="打印版本号后退出"
        ),
    ] = False,
) -> None:
    """不带子命令直接执行 `funflix` 时，进交互菜单，而不是打印帮助。"""
    if ctx.invoked_subcommand is None:
        _interactive_menu()


# --- 交互式菜单 ----------------------------------------------------------------
#
# 全量覆盖：菜单项直接从 Typer/Click 的命令树里反射出来（`db`/`source` 这些子
# 分组也会递归进去），不用给每条命令另外手写一遍参数收集逻辑——新增命令、改
# 选项都不需要再回来同步这里。`search` 是唯一的例外：它有单独一套"关键词 ->
# 结果列表 -> 选一条看详情"的体验，比"逐个参数问一遍再原样拼回命令行"更顺手，
# 所以在分发时特判掉，其余命令一律走通用的“列参数、挨个问、拼成 argv、交给
# Click 自己解析校验”这条路径。


def _interactive_search() -> None:
    while True:
        keyword = typer.prompt(
            "请输入搜索关键词（直接回车返回菜单）", default="", show_default=False
        ).strip()
        if not keyword:
            return

        backend_name, rows, resources, total = _run(lambda kw=keyword: _search_work_rows(kw))
        _dim(
            f"搜索后端 {backend_name}"
            + (f"，共 {total} 部，显示前 {len(rows)} 部" if total > len(rows) else "")
        )
        if not rows:
            typer.echo(f"没有匹配 {keyword!r} 的作品")
            continue

        typer.echo()
        headers = ["作品", "类型", "季", "资源", "有效"]
        table_rows: list[list[Any]] = []
        for work in rows:
            year = f" ({work.year})" if work.year else ""
            # 计数读 Work 上的反规范化字段，不是数 `resources` 字典 ——
            # 那里面的条数是截断的（见 `DEFAULT_SEASON_LINKS`）。
            table_rows.append(
                [
                    f"{work.title}{year}",
                    work.media_type.value,
                    work.season_count,
                    work.resource_count,
                    work.valid_resource_count,
                ]
            )
        widths = [
            max([_width(headers[i])] + [_width(str(row[i])) for row in table_rows])
            for i in range(len(headers))
        ]

        def render(values: list[Any], widths: list[int] = widths) -> str:
            """把一行单元格按列宽补齐成一行；`widths` 用默认参数绑定当前轮的列宽。"""
            return "  ".join(
                str(v) + " " * (widths[i] - _width(str(v))) for i, v in enumerate(values)
            )

        _dim(render(headers))
        select_choices = [
            questionary.Choice(title=render(row), value=i) for i, row in enumerate(table_rows)
        ]
        select_choices.append(questionary.Choice(title="重新搜索", value=None))

        while True:
            choice = questionary.select("选择要查看的作品：", choices=select_choices).ask()
            if choice is None:
                break
            typer.echo()
            _print_work_detail(rows[choice], resources)
            typer.echo()


def _prompt_param_tokens(param: click.Parameter) -> list[str]:
    """为一个 click 参数交互式问值，返回要拼进 argv 的 token；留空且非必填就返回
    空列表，让 Click 自己套用默认值——不用在这儿重复一遍每个命令的默认值。"""
    label = param.opts[0] if isinstance(param, click.Option) else param.name
    help_text = (getattr(param, "help", None) or "").strip()
    hint = f"  ({help_text})" if help_text else ""

    if isinstance(param, click.Option) and param.is_flag:
        default_bool = bool(param.default)
        answer = typer.confirm(f"{label}{hint}", default=default_bool)
        if answer == default_bool:
            return []
        if answer and param.opts:
            return [param.opts[0]]
        if not answer and getattr(param, "secondary_opts", None):
            return [param.secondary_opts[0]]
        return []

    required = bool(getattr(param, "required", False))

    choices = getattr(param.type, "choices", None)
    if choices:
        # 有限选项集直接上下箭头选，不用记住/敲对拼写
        select_choices = [questionary.Choice(title=c, value=c) for c in choices]
        if not required:
            default_hint = f" {param.default}" if param.default not in (None, ...) else ""
            select_choices.append(
                questionary.Choice(title=f"（跳过，用默认{default_hint}）", value=None)
            )
        answer = questionary.select(f"{label}{hint}", choices=select_choices).ask()
        if answer is None:
            if required:
                raise click.Abort()
            return []
        return [answer] if isinstance(param, click.Argument) else [param.opts[0], answer]

    default_display = "" if param.default in (None, ...) else f" [默认 {param.default}]"
    while True:
        raw = typer.prompt(
            f"{label}{hint}{default_display}", default="", show_default=False
        ).strip()
        if raw:
            break
        if required:
            _warn("必填，不能留空")
            continue
        return []

    return [raw] if isinstance(param, click.Argument) else [param.opts[0], raw]


def _run_leaf_command(cmd: click.Command, qualified_name: str) -> None:
    try:
        argv: list[str] = []
        for param in cmd.params:
            if isinstance(param, click.Option) and "--help" in param.opts:
                continue
            argv.extend(_prompt_param_tokens(param))

        typer.echo()
        cmd.main(args=argv, prog_name=f"funflix {qualified_name}", standalone_mode=False)
    except (click.exceptions.Exit, typer.Exit, SystemExit):
        pass
    except (click.Abort, typer.Abort, KeyboardInterrupt):
        typer.echo()
        _warn("已取消")
    except click.ClickException as exc:
        exc.show()


def _menu_loop(group: click.Group, *, path: list[str]) -> None:
    while True:
        typer.echo()
        select_choices = []
        for name, sub in group.commands.items():
            desc = (sub.help or sub.short_help or "").strip().splitlines()[0] if sub.help else ""
            title = f"{name}  {desc}" if desc else name
            select_choices.append(questionary.Choice(title=title, value=name))
        select_choices.append(
            questionary.Choice(title="退出" if not path else "返回上级", value=None)
        )

        message = "请选择操作：" if not path else f"{' '.join(path)} 下的操作："
        name = questionary.select(message, choices=select_choices).ask()
        if name is None:
            return

        sub = group.commands[name]
        qualified = [*path, name]

        if not path and name == "search":
            _interactive_search()
            continue
        if isinstance(sub, click.Group):
            _menu_loop(sub, path=qualified)
            continue
        _run_leaf_command(sub, " ".join(qualified))


def _interactive_menu() -> None:
    root = typer.main.get_command(app)
    assert isinstance(root, click.Group)
    try:
        _menu_loop(root, path=[])
    except (click.Abort, typer.Abort, KeyboardInterrupt):
        typer.echo()
