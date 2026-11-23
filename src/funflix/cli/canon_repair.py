"""作品归一（`funflix canon ...`）与持续修复（`funflix repair ...`）命令。"""

from __future__ import annotations

from typing import Annotated

import typer
from tqdm import tqdm

from funflix.cli.common import (
    _dim,
    _fail,
    _heading,
    _ok,
    _run,
    _table,
    _warn,
    canon_app,
    repair_app,
)

_CanonKeyOption = Annotated[
    str | None,
    typer.Option("--key", help="只处理这一个作品归一键（series_norm_key），用于单组演练"),
]
#: 归一命令**默认 dry-run**。这几条命令会不可逆地删改几十万行 media，
#: 默认空跑、要写库必须显式 `--apply`，这样手滑敲错命令的后果是看一眼报告。
_CanonApplyOption = Annotated[
    bool, typer.Option("--apply", help="真正写库。不传则只统计和抽样（dry-run）")
]


def _samples_block(samples: list[str], heading: str) -> None:
    if not samples:
        return
    _heading(heading)
    for line in samples:
        _dim(f"  {line}")


@canon_app.command("purge")
def canon_purge(
    apply: _CanonApplyOption = False,
    key: _CanonKeyOption = None,
    limit: Annotated[int | None, typer.Option("--limit", help="最多删多少行，用于小步试探")] = None,
    yes: Annotated[bool, typer.Option("--yes", "-y", help="跳过确认")] = False,
) -> None:
    """删掉根本不是作品的 media 行（页面文案、提取码、分享 ID、磁力链、安装包）。

    resource 行**不删** —— 链接是真的，只是归属错了，删掉关联之后它们变成
    未归属资源。这一步碰不到 resource / link_check / raw_document。

    先空跑看报告，确认无误再加 `--apply`。
    """
    from funflix.base.db import session_scope
    from funflix.services.canon import purge_junk_media

    if apply and not yes and not typer.confirm("将**不可逆地删除**命中的 media 行，继续？"):
        raise typer.Abort()

    async def _do():
        async with session_scope() as session:
            return await purge_junk_media(session, dry_run=not apply, key=key, limit=limit)

    report = _run(_do)
    _table(
        [
            ["扫描 media", report.scanned],
            ["判为垃圾", report.junk],
            ["实际删除", report.deleted],
            ["断开资源关联", report.links_detached],
            ["断开标签关联", report.tags_detached],
            ["修正标签计数", report.tags_recounted],
            ["标签计数撞车放弃", report.tags_recount_abandoned],
            ["重算 Work 计数", report.works_recounted],
        ],
        ["项", "数量"],
    )
    _samples_block(report.samples, "命中样例")
    if report.dry_run:
        _warn("dry-run：没有写库。确认报告无误后加 --apply 执行")
    else:
        _ok("垃圾行清理完成")


@canon_app.command("rebuild")
def canon_rebuild(
    apply: _CanonApplyOption = False,
    key: _CanonKeyOption = None,
    yes: Annotated[bool, typer.Option("--yes", "-y", help="跳过确认")] = False,
) -> None:
    """按当前规则重算归一键，建 Work，回填 media 归属，合并撞车的季。

    零 LLM 调用 —— 这一步靠规则就能搬掉绝大部分重复。跑完之后剩下的
    残局（同一部剧因为别名、演员列、季号歧义而没并上的）交给 `canon resolve`。

    建议顺序：先 `canon purge`，再这一条。垃圾行没清掉的话会凭空造出
    十几万个垃圾 Work（这里会跳过它们，但单组演练时容易看花眼）。
    """
    from funflix.base.db import session_scope
    from funflix.services.canon import rebuild_works

    if apply and not yes and not typer.confirm("将重算全部 media 的归属并合并重复季，继续？"):
        raise typer.Abort()

    async def _do():
        async with session_scope() as session:
            return await rebuild_works(session, dry_run=not apply, key=key)

    report = _run(_do)
    _table(
        [
            ["扫描 media", report.scanned],
            ["跳过垃圾行", report.skipped_junk],
            ["跳过已裁决", report.skipped_decided],
            ["作品归一键", report.keys],
            ["新建 Work", report.works_created],
            ["复用 Work", report.works_existing],
            ["回填 media", report.media_updated],
            ["撞车的季", report.season_conflicts],
            ["合并删除 media", report.media_merged],
            ["迁移资源关联", report.links_moved],
            ["丢弃重复关联", report.links_dropped],
            ["换位腾挪", report.parked],
            ["重算 Work 计数", report.works_recounted],
        ],
        ["项", "数量"],
    )
    _samples_block(report.samples, "最大的归一组")
    if report.dry_run:
        _warn("dry-run：没有写库。确认报告无误后加 --apply 执行")
    else:
        _ok("归一键重算完成")


@canon_app.command("resolve")
def canon_resolve(
    apply: _CanonApplyOption = False,
    key: Annotated[
        str | None,
        typer.Option("--key", help="只处理这一个候选块（block_key），用于单组演练"),
    ] = None,
    limit: Annotated[
        int | None, typer.Option("--limit", help="最多送多少个块，用于小额预算试探")
    ] = None,
    classify_limit: Annotated[
        int,
        typer.Option(
            "--classify-limit",
            help="再给单候选项块标多少包类型（一包 50 个键 = 一次调用），0 不跑",
        ),
    ] = 0,
    concurrency: Annotated[int, typer.Option("--concurrency", help="并发调用数")] = 8,
    call_interval: Annotated[
        float,
        typer.Option(
            "--call-interval",
            help="两次调用起跑时刻的最小间隔（秒），0 不节流。网关限的是速率不是并发",
        ),
    ] = 4.0,
    yes: Annotated[bool, typer.Option("--yes", "-y", help="跳过确认")] = False,
) -> None:
    """把规则搞不定的残局送 LLM 裁决，结果写 `title_canon`。

    这一步**不动 media 一个字段** —— 只往 `title_canon` 写裁决。要落到库上得
    再跑 `canon merge`。分两步是故意的：裁决是花钱买来的，先落盘、再人工抽查，
    确认没有误并才应用。

    ## 两个阶段

    `--limit` 管**归一**：只送候选项 ≥2 的块，判"这些键里哪些是同一部作品"。

    `--classify-limit` 管**分类**：送单候选项的块，判孤立键的类型。它默认 0
    即不跑，因为规模完全不同 —— 生产库 18.5 万个块里 99.2% 只有一个候选项，
    其中 6.4 万个键的 `media_type` 还是 unknown，而规则那边已经到顶
    （`guess_media_type` 对抽样 100% 返回 unknown，短剧标题不带类型信号）。
    这一路**不问作品名**，所以结构性地不可能误并。

    额度按"包"而不是按"键"给：一包 50 个键 = 一次调用，乘以 `--call-interval`
    就是耗时下限。每轮能给多少取决于 job 还剩多少时间，不取决于还有多少键。

    已经是 `decided` 的键两个阶段都会跳过，所以中断后重跑只打残局，不重复付费。

    每轮开头还会先免费沉淀一批：字面恰好等于某个**已知作品键**的未裁决键，
    答案已经在库里了，不必再问模型（见 `services/canon/sediment.py`）。
    """
    from funflix.base.db import session_scope
    from funflix.services.canon import resolve_canon

    if apply and not yes and not typer.confirm("将发起真实 LLM 调用并产生费用，继续？"):
        raise typer.Abort()

    async def _do():
        async with session_scope() as session:
            return await resolve_canon(
                session,
                dry_run=not apply,
                key=key,
                limit=limit,
                classify_limit=classify_limit,
                concurrency=concurrency,
                call_interval=call_interval,
            )

    report = _run(_do)
    _table(
        [
            ["沉淀免费判掉", report.settled],
            ["扫描 media", report.scanned],
            ["候选块总数", report.blocks],
            ["① 归一｜够格送裁决", report.blocks_eligible],
            ["① 归一｜本次送出", report.blocks_sent],
            ["① 归一｜调用次数", report.calls],
            ["① 归一｜调用失败", report.calls_failed],
            ["① 归一｜写入裁决", report.decided],
            ["① 归一｜其中判为垃圾", report.junk],
            ["① 归一｜校验不通过", report.rejected],
            ["① 归一｜模型漏答", report.missing],
            ["② 分类｜单候选项块", report.singles],
            ["② 分类｜够格标类型", report.singles_eligible],
            ["② 分类｜本次送出", report.singles_sent],
            ["② 分类｜调用次数", report.classify_calls],
            ["② 分类｜调用失败", report.classify_calls_failed],
            ["② 分类｜写入类型", report.classified],
            ["② 分类｜其中判为垃圾", report.classify_junk],
            ["② 分类｜模型判不出", report.classify_unknown],
            ["② 分类｜校验不通过", report.classify_rejected],
            ["② 分类｜模型漏答", report.classify_missing],
            ["输入 token", report.input_tokens],
            ["输出 token", report.output_tokens],
        ],
        ["项", "数量"],
    )
    _samples_block(report.samples, "① 待裁决的候选块（同块内的候选项）")
    _samples_block(report.classify_samples, "② 待标类型的孤立键")
    if report.dry_run:
        _warn("dry-run：一次调用都没发。确认要送的块无误后加 --apply 执行")
    else:
        _ok("裁决完成，接下来用 canon merge 应用")


@canon_app.command("merge")
def canon_merge(
    apply: _CanonApplyOption = False,
    key: Annotated[
        str | None,
        typer.Option("--key", help="只应用这一条裁决（title_canon.norm_key）"),
    ] = None,
    limit: Annotated[
        int | None,
        typer.Option("--limit", help="这一轮最多应用多少个真有活要干的键，用于分轮磨完积压"),
    ] = None,
    yes: Annotated[bool, typer.Option("--yes", "-y", help="跳过确认")] = False,
) -> None:
    """把 `title_canon` 里已裁决的结果落到 media / work 上。

    `is_junk` 的键走和 `canon purge` 完全一样的删除路径（resource 行保留）。
    其余键把 media 重挂到裁决出的 Work 上；裁决给了具体季号的覆盖季号，
    给 null 的**不动**规则逐行判出的季号 —— null 的意思是"这个键没锁定某一季"，
    不是"第 0 季"。

    每一轮都会把全部已裁决的键过一遍（新进的 media 得按老裁决归位），但其中
    「上一轮已经落完、这一轮没新活」的会被整键跳过，报告里的**已就位跳过**就是
    这个数。`--limit` 的额度只花在筛完剩下的那批上。
    """
    from funflix.base.db import session_scope
    from funflix.services.canon import apply_canon_decisions

    if apply and not yes and not typer.confirm("将按裁决重挂 media 并合并撞车的季，继续？"):
        raise typer.Abort()

    async def _do():
        async with session_scope() as session:
            return await apply_canon_decisions(session, dry_run=not apply, key=key, limit=limit)

    report = _run(_do)
    _table(
        [
            ["已裁决条数", report.decisions],
            ["已就位跳过", report.settled],
            ["只有类型无需归并", report.typed_only],
            ["本轮没排上", report.deferred],
            ["判为垃圾的键", report.junk_keys],
            ["删除 media", report.junk_media_deleted],
            ["断开资源关联", report.links_detached],
            ["新建 Work", report.works_created],
            ["复用 Work", report.works_existing],
            ["重挂 media", report.media_rehomed],
            ["覆盖季号", report.seasons_overridden],
            ["撞车的季", report.season_conflicts],
            ["合并删除 media", report.media_merged],
            ["迁移资源关联", report.links_moved],
            ["丢弃重复关联", report.links_dropped],
            ["换位腾挪", report.parked],
            ["重算 Work 计数", report.works_recounted],
        ],
        ["项", "数量"],
    )
    _samples_block(report.samples, "将要应用的裁决")
    if report.dry_run:
        _warn("dry-run：没有写库。确认报告无误后加 --apply 执行")
    else:
        _ok("裁决应用完成")


#: 修复命令和归一命令同一个口径：**默认 dry-run**。`scan` 虽然只写任务表、
#: 不碰 media，但默认空跑能让「规则改完先看一眼检出量」成为顺手的习惯 ——
#: 这一眼正是爆炸半径闸门之外的第二道人工防线。
_RepairApplyOption = Annotated[
    bool, typer.Option("--apply", help="真正写库。不传则只统计和抽样（dry-run）")
]
_RepairKeyOption = Annotated[
    str | None,
    typer.Option("--key", help="只处理这一个作品归一键（series_norm_key），用于单组演练"),
]


@repair_app.command("scan")
def repair_scan(
    apply: _RepairApplyOption = False,
    key: _RepairKeyOption = None,
    limit: Annotated[
        int | None, typer.Option("--limit", help="最多扫多少行 media，用于分轮磨完全表")
    ] = None,
) -> None:
    """按当前规则重扫 media，把需要修的行落成 `repair_task`。

    **只读 + 只写任务表** —— 一个 media 字段都不碰，所以可以每轮跑。规则没变时
    每一行都判为「不用修」，于是一个任务都不建、一个字都不写，这是它能挂在
    流水线上的前提。

    检出分三类：`retitle`（标题/类型/年份变了）、`rehome`（作品归属或季号变了，
    目标被占时就是**多合一**）、`delete`（垃圾行和零资源空壳）。真正改库是
    `repair apply` 的事 —— 分两步是故意的：检测便宜且可逆，应用不可逆。

    `--limit` 限的是**扫多少行**，不是建多少任务。一轮扫不完下一轮从头再扫，
    已有的 pending 任务靠部分唯一索引不会重复建。
    """
    from funflix.base.db import session_scope
    from funflix.services.repair import scan_media

    bar = tqdm(total=0, desc="扫描", unit="行", leave=False)

    def _on_progress(scanned: int) -> None:
        # 总数不预查：`select count(*)` 在 89 万行的表上要几秒，而这里只是
        # 个进度提示。直接把已扫数当成总数往前推。
        bar.total = max(scanned, bar.total or 0)
        bar.n = scanned
        bar.refresh()

    async def _do():
        async with session_scope() as session:
            return await scan_media(
                session, dry_run=not apply, key=key, limit=limit, on_progress=_on_progress
            )

    try:
        report = _run(_do)
    finally:
        bar.close()

    _table(
        [
            ["扫描 media", report.scanned],
            ["需要修复", report.planned],
            ["  改标题", report.retitle],
            ["  改归属", report.rehome],
            ["  删除", report.delete],
            ["其中会多合一", report.expect_merge],
            ["新建任务", report.created],
            ["刷新任务", report.refreshed],
            ["已有任务不变", report.unchanged],
            ["撤销旧任务", report.cancelled],
        ],
        ["项", "数量"],
    )
    _samples_block(report.samples, "检出样例")
    if report.dry_run:
        _warn("dry-run：连任务表都没写。确认检出量和样例无误后加 --apply")
    elif report.planned == 0:
        _ok("全库都符合当前规则，没有需要修的行")
    else:
        _ok(f"检出 {report.planned} 行，接下来用 repair apply 应用")


@repair_app.command("apply")
def repair_apply(
    apply: _RepairApplyOption = False,
    key: _RepairKeyOption = None,
    limit: Annotated[
        int | None, typer.Option("--limit", help="每一类最多领多少个任务，节流阀")
    ] = None,
    force: Annotated[
        bool, typer.Option("--force", help="跳过爆炸半径闸门（确认规则没写错再用）")
    ] = False,
    yes: Annotated[bool, typer.Option("--yes", "-y", help="跳过确认")] = False,
) -> None:
    """把 `repair_task` 里的 pending 任务落到 media / work 上。

    **不可逆。** 两部剧并成一部之后没有任何信息能把它们分回去。所以默认
    dry-run，并且在动手前检查爆炸半径：删除任务超过 media 总量 5%、或重挂
    超过 20% 就直接拒绝 —— 一次规则改动不该动到全库两成，真触发了更可能是
    规则写错了。确认无误才用 `--force` 放行。

    执行顺序是硬性的 `delete → retitle → rehome`：先把垃圾清掉，免得被并进
    真作品；改标题不动身份，最安全；重挂放最后，由 `assign_identities` 一步
    完成移动、撞车合并、换位腾挪。`resource` 行全程保留 —— 链接是真的，
    只是归属错了。

    `--limit` 是节流阀，一轮刷不完下一轮接着刷，pending 任务天然是断点。
    """
    from funflix.base.db import session_scope
    from funflix.services.repair import BlastRadiusExceeded, apply_repairs

    if apply and not yes and not typer.confirm("将**不可逆地**删改 media 并合并重复，继续？"):
        raise typer.Abort()

    bar = tqdm(total=0, desc="重挂", unit="行", leave=False)

    def _on_progress(done: int) -> None:
        bar.total = max(done, bar.total or 0)
        bar.n = done
        bar.refresh()

    async def _do():
        async with session_scope() as session:
            return await apply_repairs(
                session,
                dry_run=not apply,
                key=key,
                limit=limit,
                force=force,
                on_progress=_on_progress,
            )

    try:
        report = _run(_do)
    except BlastRadiusExceeded as exc:
        _fail(f"爆炸半径闸门拦住了：{exc}")
    finally:
        bar.close()

    _table(
        [
            ["领取任务 删除", report.delete],
            ["领取任务 改标题", report.retitle],
            ["领取任务 改归属", report.rehome],
            ["实际删除 media", report.deleted],
            ["断开资源关联", report.links_detached],
            ["实际改标题", report.retitled],
            ["实际重挂", report.rehomed],
            ["新建 Work", report.works_created],
            ["复用 Work", report.works_existing],
            ["多合一删除 media", report.merged],
            ["迁移资源关联", report.links_moved],
            ["丢弃重复关联", report.links_dropped],
            ["换位腾挪", report.parked],
            ["重算 Work 计数", report.works_recounted],
            ["跳过（已无需修）", report.skipped],
            ["失败", report.failed],
        ],
        ["项", "数量"],
    )
    _samples_block(report.samples, "将要应用的任务")
    if report.dry_run:
        _warn("dry-run：没有写库。确认报告无误后加 --apply 执行")
    elif report.failed:
        _warn(f"{report.failed} 个任务失败，错误记在 repair_task.error 上")
    else:
        _ok("修复应用完成")


@repair_app.command("requeue")
def repair_requeue(
    apply: _RepairApplyOption = False,
    limit: Annotated[int | None, typer.Option("--limit", help="这一轮最多打回多少份文档")] = None,
    yes: Annotated[bool, typer.Option("--yes", "-y", help="跳过确认")] = False,
) -> None:
    """把解析规则版本过期的文档打回 parse 队列（深层修复）。

    浅层修复只能从已清洗的 `media.title` 重算，所以修不了两类情况：旧规则
    **洗坏**、信息已经丢了的行，以及抽取器**切分逻辑**本身变了的情况（一条
    分享该拆成几个作品项变了，这在 media 层面看不出来）。这两类只能回到
    `raw_document.content` 重解析。

    靠 `raw_document.parse_rules_version` 做预筛 —— 213 万份文档不可能每次
    改规则都全量重跑。改了抽取逻辑要手动 bump `PARSE_RULES_VERSION`
    （刻意不用源码哈希：改个注释不该让 213 万份文档重排队）。

    打回之后**什么都不用做** —— 现有 parse 节点本来就是个队列，会按它自己的
    `--limit` 节奏消化。只收 `parse_status = done` 的文档：pending / failed
    的本来就在队列里，碰它只会把退避时间清掉。
    """
    from funflix.base.db import session_scope
    from funflix.services.repair import requeue_stale_documents

    if apply and not yes and not typer.confirm("将把过期文档打回 pending 重新解析，继续？"):
        raise typer.Abort()

    async def _do():
        async with session_scope() as session:
            return await requeue_stale_documents(session, dry_run=not apply, limit=limit)

    report = _run(_do)
    _table(
        [
            ["当前规则版本", report.version],
            ["版本过期文档", report.stale],
            ["本轮打回", report.requeued],
        ],
        ["项", "数量"],
    )
    if report.dry_run:
        _warn("dry-run：没有写库。确认数量无误后加 --apply 执行")
    elif report.stale > report.requeued:
        _ok(f"打回 {report.requeued} 份，还剩 {report.stale - report.requeued} 份下轮继续")
    else:
        _ok("过期文档已全部打回队列，等 parse 消化")
