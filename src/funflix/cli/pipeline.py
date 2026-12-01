"""核心流水线、查询与摄入命令（status/run/worker/collect/parse/verify/search/doc/ingest）。"""

from __future__ import annotations

import json
import os
import uuid
from pathlib import Path
from typing import Annotated, Any

import typer
from sqlalchemy import select
from tqdm import tqdm

from funflix.base.config import get_settings
from funflix.base.enums import CheckStatus, MediaType, ParseStatus, SourceType
from funflix.cli.common import (
    _dim,
    _fail,
    _heading,
    _ok,
    _run,
    _table,
    _warn,
    app,
)

# --- status ------------------------------------------------------------------


@app.command()
def status(
    verbose: Annotated[bool, typer.Option("--verbose", "-v", help="展开采集源明细")] = False,
) -> None:
    """查看流水线各环节的记录数。"""
    from sqlalchemy import select

    from funflix.base.db import session_scope
    from funflix.models import Source
    from funflix.services.stats import PipelineStats, collect_stats

    async def _fetch() -> tuple[PipelineStats, list[Source]]:
        async with session_scope() as session:
            stats = await collect_stats(session)
            # 明细只有 --verbose 才用得到，不值得塞进 collect_stats 的返回里
            sources = list(await session.scalars(select(Source).order_by(Source.id)))
            return stats, sources

    data, sources = _run(_fetch)
    _dim(f"数据库 {get_settings().database_url.split('://', 1)[0]}\n")

    def rows_of(counts: dict[str, int], highlight: set[str] | None = None) -> list[list[Any]]:
        """分档明细转成表格行，占比让「哪一档最堵」一眼可见。"""
        total = sum(counts.values()) or 1
        out = []
        for label, value in sorted(counts.items(), key=lambda kv: -kv[1]):
            mark = " ⚠" if highlight and label in highlight and value else ""
            out.append([label + mark, value, f"{value * 100 / total:.0f}%"])
        return out

    _heading("流水线总览")
    _table(
        [
            [
                "1 采集源 source",
                data.sources_total,
                f"启用 {data.sources_enabled} / 连续失败 {data.sources_failing}",
            ],
            ["2 原始文本 raw_document", data.raw_total, ""],
            [
                "3 抽取留档 extraction",
                data.extraction_total,
                (
                    f"tokens {data.extraction_input_tokens + data.extraction_output_tokens:,}"
                    if (data.extraction_input_tokens + data.extraction_output_tokens)
                    else ""
                ),
            ],
            ["4 作品 work", data.work_total, f"季 media {data.media_total}"],
            [
                "5 资源 resource",
                data.resource_total,
                f"未归属 {data.resource_orphan} / 作品↔资源 {data.media_resource_total}",
            ],
            ["6 校验历史 link_check", data.check_total, ""],
        ],
        ["环节", "总数", "备注"],
    )

    sections = [
        (
            "原始文本 · 解析状态",
            data.raw_by_status,
            {ParseStatus.FAILED.value, ParseStatus.PENDING.value},
        ),
        ("抽取留档 · 按抽取器", data.extraction_by_model, None),
        ("作品 · 按类型", data.work_by_type or data.media_by_type, None),
        (
            "资源 · 按校验状态",
            data.resource_by_check,
            {CheckStatus.INVALID.value, CheckStatus.ERROR.value},
        ),
        ("资源 · 按网盘", data.resource_by_provider, None),
    ]
    for title, counts, highlight in sections:
        typer.echo()
        _heading(title)
        if counts:
            _table(rows_of(counts, highlight), ["项", "数量", "占比"])
        else:
            _dim("  （无记录）")

    if verbose and sources:
        typer.echo()
        _heading("采集源明细")
        _table(
            [
                [
                    s.id,
                    f"{s.source_type.value}/{s.identifier[:20]}",
                    s.cursor_message_id or "-",
                    s.backfill_cursor_id or "-",
                    "已补完" if s.backfill_done else "补历史中",
                    s.total_collected,
                    s.total_backfilled,
                    "启用" if s.enabled else "停用",
                ]
                for s in sources
            ],
            ["ID", "源", "高水位", "低水位", "回溯", "追新", "回溯数", "状态"],
        )


# --- run ---------------------------------------------------------------------


@app.command()
def run(
    extractor: Annotated[
        str | None, typer.Option(help="强制抽取器：rule / sheet / llm；留空按源类型自动选择")
    ] = None,
    limit: Annotated[
        int | None, typer.Option(help="最多解析多少条，默认不设上限、处理到清空为止")
    ] = None,
    concurrency: Annotated[
        int, typer.Option(help="解析阶段并发处理数，每个并发任务用独立数据库连接")
    ] = 20,
    skip_collect: Annotated[bool, typer.Option("--skip-collect", help="只解析，不采集")] = False,
) -> None:
    """一条龙：采集全部启用的源，再解析待处理文本。"""
    if not skip_collect:
        _heading("[1/2] 采集")
        collect(None)
        typer.echo()
    _heading("[2/2] 解析" if not skip_collect else "解析")
    parse(extractor=extractor, limit=limit, concurrency=concurrency, doc_id=None, force=False)


# --- worker ------------------------------------------------------------------


@app.command()
def worker(
    once: Annotated[bool, typer.Option("--once", help="只跑一轮就退出，不常驻")] = False,
    interval: Annotated[int | None, typer.Option(help="轮询间隔秒数，覆盖配置")] = None,
    lease: Annotated[int | None, typer.Option(help="任务租约秒数，覆盖配置")] = None,
    parse_batch: Annotated[
        int | None, typer.Option(help="解析阶段每批领取多少条（不是总量上限，跑到队列清空）")
    ] = None,
    verify_batch: Annotated[
        int | None, typer.Option(help="校验阶段每批领取多少条（不是总量上限，跑到队列清空）")
    ] = None,
    collect_batch: Annotated[
        int | None, typer.Option(help="采集阶段每批领取多少个源（不是总量上限，跑到队列清空）")
    ] = None,
    write_batch: Annotated[
        int | None, typer.Option(help="攒够多少条处理完的任务再提交一次，覆盖配置")
    ] = None,
    extractor: Annotated[str | None, typer.Option(help="强制抽取器，留空按源类型自动选")] = None,
    progress_interval: Annotated[
        int | None, typer.Option(help="心跳进度日志间隔秒数，<=0 关闭，覆盖配置")
    ] = None,
) -> None:
    """常驻后台 worker：周期性地采集、解析、校验。

    与 `run` 的区别是它带**租约**：多个 worker 可以同时跑同一个库，
    同一条任务不会被两个进程重复处理；进程崩了，租约过期后任务自动回到队列。
    `run` 没有这层保护，只适合手动跑一次。
    """

    from funflix.worker import Worker, progress_heartbeat

    settings = get_settings().model_copy(
        update={
            k: v
            for k, v in {
                "worker_poll_seconds": interval,
                "worker_lease_seconds": lease,
                "worker_parse_batch": parse_batch,
                "worker_verify_batch": verify_batch,
                "worker_collect_batch": collect_batch,
                "worker_write_batch": write_batch,
                "worker_extractor": extractor,
                "worker_progress_seconds": progress_interval,
            }.items()
            if v is not None
        }
    )
    instance = Worker(settings)

    if once:

        async def _one() -> Any:
            await instance.startup_check()
            async with progress_heartbeat(
                settings.worker_progress_seconds,
                on_tick=lambda line: _dim(f"进度：{line}"),
            ):
                return await instance.run_once()

        report = _run(_one)
        _table(
            [
                ["采集", report.collect.claimed, report.collect.succeeded, report.collect.failed],
                ["解析", report.parse.claimed, report.parse.succeeded, report.parse.failed],
                ["校验", report.verify.claimed, report.verify.succeeded, report.verify.failed],
            ],
            ["队列", "领取", "成功", "失败"],
        )
        reclaimed = report.collect.reclaimed + report.parse.reclaimed + report.verify.reclaimed
        if reclaimed:
            _warn(f"重捞了 {reclaimed} 条上次未收尾的任务")
        if report.idle:
            typer.echo("三条队列都没有到点的任务")
        else:
            _ok("一轮完成")
        return

    _dim(
        f"轮询 {settings.worker_poll_seconds}s，租约 {settings.worker_lease_seconds}s，"
        f"每批 采集{settings.worker_collect_batch}/"
        f"解析{settings.worker_parse_batch}/校验{settings.worker_verify_batch}"
        "（各阶段循环拉取直到清空），"
        f"每 {settings.worker_write_batch} 条提交一次"
    )
    _heading("worker 运行中，Ctrl-C 停止")
    try:
        _run(instance.run_forever)
    except KeyboardInterrupt:
        # asyncio.run 会把 KeyboardInterrupt 透上来，这里只是让它安静退出
        typer.echo()
        _ok("worker 已停止")


@app.command("collect")
def collect(
    source_id: Annotated[uuid.UUID | None, typer.Argument(help="留空则采集全部启用的源")] = None,
    batch_size: Annotated[int, typer.Option(help="内部每批拉取多少个源")] = 500,
    write_batch: Annotated[int, typer.Option(help="消费者每攒够几条落库结果批量提交一次")] = 100,
    flush_interval: Annotated[
        float, typer.Option(help="消费者最多攒这么多秒也强制提交一次，避免看起来卡住")
    ] = 10.0,
    concurrency: Annotated[
        int,
        typer.Option(help="处理单元并发线程数（并发抓 HTTP，不碰数据库），默认取 max(8, CPU 核数)"),
    ] = max(8, os.cpu_count() or 1),
    queue_maxsize: Annotated[
        int, typer.Option(help="待抓取任务队列的容量上限，塞满就阻塞生产者，避免抓太猛被限流")
    ] = 2000,
    limit: Annotated[
        int,
        typer.Option(
            help="这一次 collect 累计最多规划这么多个任务就收工（跟 --queue-maxsize"
            " 限的瞬时积压不是一回事），扫不到的源留给下次 collect。0 表示不限，一次扫完"
        ),
    ] = 2000,
) -> None:
    """采集：把源里的新内容写成原始文本。

    批量模式用 `services/collect/concurrent_runner.py` 的 funworker 流水线
    执行：一个生产者线程按 `--batch-size` 翻页读启用的源。Telegram 源的补
    历史因为消息 ID 单调递增、每页条数固定，不必等真的抓到内容就能靠整数
    运算把后续每一页的游标提前算出来，拆成多个可并发抓取的翻页任务；其余
    情况（Telegram 追新、腾讯文档）当一个不透明的整源任务，内部翻页原样在
    处理单元线程里跑完。所有任务不分源、不分类型，全部丢进同一条队列，由
    `--concurrency` 个处理单元线程并发抓取，一个消费者线程每攒够
    `--write-batch` 条或每 `--flush-interval` 秒批量落库、回写水位一次——
    消费者永远只有一个线程，逐条提交会让落库耗时线性堆在这一个线程上，抵消
    掉抓取侧的并发收益。水位在规划阶段就乐观提交，不等对应任务真的被消费——
    中途异常顶多丢掉几个还没来得及抓的页面，content_hash 唯一约束保证不会
    重复入库，每周的水位重置也会把整个源重新刷一遍，可接受。

    进度条不再按"处理了百分之几"算——一个源可能被拆成几十个并发任务，
    "整体百分比"这个概念本身就不成立了，改成展示队列的入队数、以及消费者
    真正提交成功的条数，跟着任务被拆分、并发消化、批量落库的真实节奏走。
    """
    from funflix.services.collect.concurrent_runner import run_collect_pipeline

    bar = tqdm(total=0, desc="采集", unit="任务", leave=False)
    bar.set_postfix_str(f"{concurrency} 线程")

    def _on_progress(total: int, done: int) -> None:
        # total 随生产者规划出更多任务动态增长，done 不会超过它——min() 只是
        # 防个万一（比如两次回调之间 total 还没来得及反映最新一次入队）。
        bar.total = total
        bar.n = min(done, total)
        bar.refresh()

    try:
        result = run_collect_pipeline(
            source_id=source_id,
            batch_size=batch_size,
            write_batch=write_batch,
            flush_interval=flush_interval,
            concurrency=concurrency,
            queue_maxsize=queue_maxsize,
            limit=limit or None,
            on_progress=_on_progress,
        )
    finally:
        bar.close()

    if not result.reports and not result.backfill_pages.pages:
        typer.echo("没有启用的采集源")
        return

    for identifier, report in result.reports:
        if not report.ok:
            typer.secho(f"[{identifier}] 采集失败: {report.error}", fg=typer.colors.RED)
            continue
        _ok(
            f"[{identifier}] 拉取 {report.fetched} → 新增 {report.created} / "
            f"重复 {report.duplicated} / 空 {report.skipped_empty}"
            f"，水位 {report.cursor_before or '-'} → {report.cursor_after or '-'}"
            + ("（未取完）" if report.truncated else "")
        )

    pages = result.backfill_pages
    if pages.pages:
        # 并发翻页任务分散在多个源里，没有一个自然的时间点能拼出"某个源
        # 的补历史完整报告"，只按全局汇总展示，跟按源展示的整源任务报告
        # 分开。
        _ok(
            f"补历史（并发翻页 {pages.pages} 页）→ 新增 {pages.created} / "
            f"重复 {pages.duplicated} / 空 {pages.skipped}"
        )


# --- parse -------------------------------------------------------------------


@app.command()
def parse(
    extractor: Annotated[
        str | None,
        typer.Option(help="抽取器：rule / sheet / llm。留空则按来源类型自动选"),
    ] = None,
    limit: Annotated[
        int | None, typer.Option(help="最多解析多少条，默认不设上限、处理到清空为止")
    ] = None,
    batch_size: Annotated[int, typer.Option(help="内部每批拉取多少条")] = 500,
    write_batch: Annotated[
        int, typer.Option(help="每批内部按此粒度批量预读去重键、处理完再提交一次")
    ] = 20,
    concurrency: Annotated[
        int,
        typer.Option(
            help="处理单元并发线程数（并发跑 extract()，不碰数据库），默认取 max(8, CPU 核数)"
        ),
    ] = max(8, os.cpu_count() or 1),
    doc_id: Annotated[uuid.UUID | None, typer.Option(help="只解析指定文档")] = None,
    force: Annotated[bool, typer.Option(help="忽略缓存，强制重新抽取")] = False,
    shard: Annotated[
        str | None,
        typer.Option(help="分片并行，写成 i/N（如 0/8）：只处理 id 末位落在第 i 片的文档"),
    ] = None,
    max_seconds: Annotated[
        float | None,
        typer.Option(help="墙上时间预算（秒），到点就不再领新文档、收尾退出；默认不设"),
    ] = None,
) -> None:
    """抽取：把原始文本解析成作品与资源。

    不指定抽取器时按来源类型自动选：表格源用 sheet，自由文本用 rule。
    用错抽取器不会报错，只会静默地大批归属失败，所以默认按源类型分开。

    默认不设总量上限——待处理的文档会一直处理到清空为止。批量模式用
    `services/extract/concurrent_runner.py` 的 funworker 流水线执行：一个生产者
    线程按 `--batch-size` 翻页读文档，`--concurrency` 个处理单元线程并发跑
    `extract()`（通常是耗时的网络/LLM 调用），一个消费者线程每攒够
    `--write-batch` 条就批量预读去重键、落库、提交一次。两条文档若抽出同一部
    作品会撞库唯一约束，静默回滚重试、不计入失败次数，属预期行为。

    库在远端时（本机到阿里云 RDS 实测往返 131ms）瓶颈是网络往返而不是 CPU，
    调大 `--concurrency` 不会提速——落库全程只有一个消费者线程。这时用
    `--shard i/N` 开 N 个进程并行推同一个队列，各片按 id 末位取模互斥，
    不重不漏。切漏了的后果只是那些文档留在 pending，补跑一遍不带
    `--shard` 的即可收干净。

    在有时长上限的环境里（比如 CI 的 job）用 `--max-seconds` 而不是
    `--limit`：同样的条数耗时能差 35%（文档难易不一样，实测数据在
    `services/extract/concurrent_runner.py::_ParseProducer.produce`），
    按条数填就只能往保守的那头填，把窗口空着。
    """
    from funflix.base.db import session_scope
    from funflix.models import RawDocument
    from funflix.services.extract.concurrent_runner import (
        count_pending,
        parse_shard,
        run_parse_pipeline,
    )
    from funflix.services.extract.registry import (
        default_extractor_for,
        get_extractor,
        supported_extractors,
    )
    from funflix.services.extract.runner import parse_document

    shard_spec: tuple[int, int] | None = None
    if shard is not None:
        try:
            shard_spec = parse_shard(shard)
        except ValueError as exc:
            _fail(str(exc))

    if extractor is not None:
        try:
            get_extractor(extractor)
        except ValueError as exc:
            _fail(str(exc))
        except Exception as exc:
            # LLM 抽取器在构造时就要读凭证，缺配置在这里先报错，
            # 不然要等流水线的生产者线程里才炸、且会被误当成"没有数据"重试到天荒地老。
            _fail(f"抽取器 {extractor!r} 初始化失败：{exc}\n可选抽取器：{supported_extractors()}")

    if doc_id is not None:

        async def _do_single() -> list[Any]:
            async with session_scope() as session:
                doc = await session.get(RawDocument, doc_id)
                if doc is None:
                    _fail(f"文档 #{doc_id} 不存在")
                kind = extractor or default_extractor_for(doc.source_type)
                impl = get_extractor(kind)
                report = await parse_document(session, doc, impl, force=force)
                await session.commit()
                return [report]

        reports = _run(_do_single)
    else:

        async def _count() -> int:
            async with session_scope() as session:
                return await count_pending(session, limit=limit, shard=shard_spec)

        total = _run(_count)
        if not total:
            typer.echo("没有待解析的文档")
            return

        # 分母不用启动前查出来的待处理数固定住——批量模式跑起来可能持续好一阵，
        # 期间会有新文档变成待处理（比如 collect 还在并发写入）。改成跟着
        # 生产者实际入队的条数动态长，分子是消费者已处理（成功或失败）的条数，
        # 两者都是流水线的真实累计计数，不是启动前的一次性快照。
        desc = "解析" if shard_spec is None else f"解析[{shard_spec[0]}/{shard_spec[1]}]"
        bar = tqdm(total=0, desc=desc, unit="条", leave=False, disable=total <= 1)
        bar.set_postfix_str(f"{concurrency} 线程")

        def _on_progress(total: int, done: int) -> None:
            bar.total = total
            bar.n = min(done, total)
            bar.refresh()

        try:
            reports = run_parse_pipeline(
                extractor_name=extractor,
                limit=limit,
                batch_size=batch_size,
                write_batch=write_batch,
                concurrency=concurrency,
                force=force,
                shard=shard_spec,
                max_seconds=max_seconds,
                on_progress=_on_progress,
            )
        finally:
            bar.close()

    if not reports:
        typer.echo("没有待解析的文档")
        return

    good = [r for r in reports if r.ok]
    failed = [r for r in reports if not r.ok]
    _dim(f"抽取器 {extractor or '自动（按来源类型选择）'}")
    typer.secho(
        f"解析 {len(reports)} 条：成功 {len(good)}  失败 {len(failed)}  "
        f"目录帖 {sum(1 for r in good if r.is_catalog)}  "
        f"缓存命中 {sum(1 for r in good if r.from_cache)}\n"
        f"  作品 新建 {sum(r.media_created for r in good)} / "
        f"复用 {sum(r.media_reused for r in good)}\n"
        f"  资源 新建 {sum(r.resources_created for r in good)} / "
        f"更新 {sum(r.resources_updated for r in good)}  "
        f"未归属 {sum(r.unattributed_links for r in good)}",
        fg=typer.colors.GREEN if not failed else typer.colors.YELLOW,
    )
    for r in failed[:5]:
        typer.secho(f"  #{r.document_id} 失败: {r.error}", fg=typer.colors.RED)


@app.command()
def verify(
    limit: Annotated[
        int | None, typer.Option(help="最多校验多少条，默认不设上限、处理到清空为止")
    ] = None,
    batch_size: Annotated[int, typer.Option(help="内部每批拉取多少条")] = 500,
    write_batch: Annotated[int, typer.Option(help="消费者每攒够几条批量落库、提交一次")] = 20,
    concurrency: Annotated[
        int,
        typer.Option(help="处理单元并发线程数（并发探测，不碰数据库），默认取 max(8, CPU 核数)"),
    ] = max(8, os.cpu_count() or 1),
    resource_id: Annotated[uuid.UUID | None, typer.Option(help="只校验指定资源")] = None,
    rate: Annotated[
        float, typer.Option(help="每个网盘每秒最多几次请求（个别网盘另有更慢的下调值）")
    ] = 5.0,
    recheck_all: Annotated[
        bool, typer.Option("--recheck-all", help="忽略复查时间，重校验全部可校验资源")
    ] = False,
    max_seconds: Annotated[
        float | None,
        typer.Option(help="墙上时间预算（秒），到点就不再取新资源、收尾退出；默认不设"),
    ] = None,
) -> None:
    """校验：探测网盘链接现在还能不能用。

    默认不设总量上限——待校验的资源会一直处理到清空为止。批量模式用
    `services/verify/concurrent_runner.py` 的 funworker 流水线执行：一个生产者
    线程按 `--batch-size` 翻页读资源，`--concurrency` 个处理单元线程并发跑
    `probe.check()`，一个消费者线程每攒够 `--write-batch` 条就批量落库、
    提交一次。默认限速已提到 5/秒——打太快可能触发网盘风控，被限流的响应会
    误判成链接失效；这是接受该风险换取速度的选择，见 README。

    `--rate` 是全局值，扛不住它的网盘由 `services/verify/runner.py` 的
    `PROVIDER_RATE_LIMITS` 单独下调（目前只有阿里云盘，实测数据在那里）。

    跑在有硬超时的环境里（GitHub Action 的 `timeout-minutes`）要带
    `--max-seconds`，别用 `--limit` 控时长：吞吐由最慢那个网盘的限速决定，
    「多少条」能跑多久取决于待校验队列里各网盘的占比，事先算不准，算多了
    就是整轮被判超时取消。到点后已经探完的结论都已落库，下轮接着往下走。
    """
    from funflix.base.db import session_scope
    from funflix.models import Resource
    from funflix.services.verify.concurrent_runner import count_due, run_verify_pipeline
    from funflix.services.verify.registry import assert_registry_matches_enum, get_probe
    from funflix.services.verify.runner import RateLimiter, check_resource

    assert_registry_matches_enum()

    if resource_id is not None:

        async def _do_single() -> list[Any]:
            async with session_scope() as session:
                target = await session.get(Resource, resource_id)
                if target is None:
                    _fail(f"资源 #{resource_id} 不存在")
                probe = get_probe(target.provider)
                limiter = RateLimiter(rate_per_second=rate)
                try:
                    report = await check_resource(session, target, probe, limiter)
                finally:
                    if probe is not None:
                        aclose = getattr(probe, "aclose", None)
                        if aclose is not None:
                            await aclose()
                await session.commit()
                return [report]

        reports = _run(_do_single)
    else:

        async def _count() -> int:
            async with session_scope() as session:
                return await count_due(session, recheck_all=recheck_all, limit=limit)

        total = _run(_count)
        if not total:
            typer.echo("没有待校验的资源")
            return

        # 分母不用启动前查出来的待校验数固定住，理由同 parse：不设 --limit 时
        # 批量模式会跑到清空为止，期间水位会变化。改成跟着生产者实际入队的
        # 条数动态长，分子是消费者已处理（成功或失败）的条数。
        bar = tqdm(total=0, desc="校验", unit="条", leave=False, disable=total <= 1)
        bar.set_postfix_str(f"{concurrency} 线程")

        def _on_progress(total: int, done: int) -> None:
            bar.total = total
            bar.n = min(done, total)
            bar.refresh()

        try:
            reports = run_verify_pipeline(
                limit=limit,
                batch_size=batch_size,
                write_batch=write_batch,
                concurrency=concurrency,
                rate=rate,
                recheck_all=recheck_all,
                max_seconds=max_seconds,
                on_progress=_on_progress,
            )
        finally:
            bar.close()

    if not reports:
        typer.echo("没有待校验的资源")
        return

    from collections import Counter

    counts = Counter(r.status.value for r in reports)
    changed = sum(1 for r in reports if r.changed)
    _table(
        [[status, n] for status, n in counts.most_common()],
        ["结论", "条数"],
    )
    _ok(f"校验 {len(reports)} 条，状态变化 {changed} 条")
    errors = [r for r in reports if r.status in {CheckStatus.ERROR, CheckStatus.RATE_LIMITED}]
    if errors:
        _warn(f"有 {len(errors)} 条判不出结论（探针异常或被限流），已排退避重试，不会被误判为失效")
        for r in errors[:3]:
            _dim(f"  #{r.resource_id} {r.status.value}: {r.detail}")


@app.command()
def probes() -> None:
    """列出可用的网盘校验探针。"""
    from funflix.services.verify.registry import supported_providers

    for provider in supported_providers():
        from funflix.services.verify.registry import get_probe

        probe = get_probe(provider)
        auth = "需登录" if probe and probe.needs_auth else "匿名"
        typer.echo(f"  {provider.value:<8} {probe.name if probe else '-':<16} {auth}")
    _dim("其余网盘入库但不校验（check_status=unsupported）")


@app.command()
def extractors() -> None:
    """列出可用的抽取器。"""
    from funflix.services.extract.registry import supported_extractors

    notes = {
        "rule": "规则抽取，免费离线，自由文本的降级路径",
        "sheet": "表格行抽取，按列直接映射，零猜测零 token",
        "llm": "大模型抽取，质量最高，凭证走 funsecret",
    }
    for name in supported_extractors():
        typer.echo(f"  {name:<8} {notes.get(name, '')}")


# --- 查询 --------------------------------------------------------------------


#: 每季最多列出多少条资源链接。热门剧会被很多频道反复分享（`大主宰` 第 2 季
#: 有 793 条），全列出来是几百屏翻不完的噪声，而使用者要的是「一条能用的链接」。
#: 真实总数看季行上的 `resource_count`。
DEFAULT_SEASON_LINKS = 5

#: 季号为 0 时的展示名，见 `models/media.py` 的 `NO_SEASON`。
_NO_SEASON_LABEL = "正片"


async def _search_work_rows(
    keyword: str,
    *,
    limit: int = 20,
    media_type: MediaType | None = None,
    year: int | None = None,
    valid_only: bool = False,
    links: int = DEFAULT_SEASON_LINKS,
) -> tuple[str, list[Any], dict[uuid.UUID, list[Any]], int]:
    """搜作品，连带每季的前几条资源。

    返回 `(后端名, 作品列表, 季 id → 资源列表, 匹配总数)`。资源单独放在字典里而不是挂
    在季对象上：数量是截断的，赋给关系属性会被 ORM 当成「这就是全部关联」，
    flush 时把没列进来的关联行删掉 —— 截断展示会变成截断数据
    （`funflix-api` 那边用 `set_committed_value` 绕开同一个坑）。
    """
    from sqlalchemy import case

    from funflix.base.db import session_scope
    from funflix.models import Resource, media_resource
    from funflix.services.search import SearchQuery, count_works, get_backend, search_works

    async with session_scope() as session:
        backend = get_backend(session)
        query = SearchQuery(
            keyword=keyword,
            media_type=media_type,
            year=year,
            valid_only=valid_only,
            limit=limit,
            with_seasons=True,
        )
        rows = await search_works(session, query)
        total = await count_works(session, query)

        resources: dict[uuid.UUID, list[Any]] = {}
        if links > 0:
            # 逐季带 LIMIT 查，而不是一条 IN 查完再在内存里切 —— 后者会把
            # 那 793 条全读回来才扔掉。季数不多（一页 20 部作品也就几十季），
            # 多几十次带索引的小查询比搬一遍关联表便宜。
            for work in rows:
                for season in work.seasons:
                    if season.resource_count == 0:
                        continue
                    stmt = (
                        select(Resource)
                        .join(media_resource, media_resource.c.resource_id == Resource.id)
                        .where(media_resource.c.media_id == season.id)
                    )
                    if valid_only:
                        stmt = stmt.where(Resource.check_status == CheckStatus.VALID)
                    # 可用的排前面，其余按入库倒序
                    stmt = stmt.order_by(
                        case((Resource.check_status == CheckStatus.VALID, 0), else_=1),
                        Resource.id.desc(),
                    ).limit(links)
                    resources[season.id] = list(await session.scalars(stmt))
        return backend.name, rows, resources, total


def _print_work_detail(
    work: Any,
    resources: dict[uuid.UUID, list[Any]],
    *,
    valid_only: bool = False,
) -> None:
    """打印一部作品及其季列表。

    季下面的资源条数是截断的（见 `DEFAULT_SEASON_LINKS`），所以同时把季行上
    的 `resource_count` 打出来 —— 那才是真实总数。
    """
    year = f" ({work.year})" if work.year else ""
    counts = f"{work.season_count} 季 / {work.resource_count} 资源"
    if work.valid_resource_count:
        counts += f"（{work.valid_resource_count} 可用）"
    _heading(f"#{work.id} {work.title}{year}  [{work.media_type.value}]  {counts}")
    if work.aliases:
        _dim("  别名: " + "、".join(work.aliases))
    if not work.seasons:
        _dim("    （无季）")
        return

    for season in work.seasons:
        label = _NO_SEASON_LABEL if season.season == 0 else f"第{season.season}季"
        total = season.valid_resource_count if valid_only else season.resource_count
        typer.echo(f"  {label}  {season.title}  （{total} 资源）")
        rows = resources.get(season.id, [])
        for r in rows:
            passcode = f"  提取码 {r.passcode}" if r.passcode else ""
            typer.echo(f"    [{r.provider.value:<7}] {r.check_status.value:<11} {r.url}{passcode}")
        if total > len(rows):
            _dim(f"    …… 另有 {total - len(rows)} 条未列出")


@app.command()
def search(
    keyword: Annotated[str, typer.Argument(help="剧名关键词")],
    limit: Annotated[int, typer.Option(help="最多返回多少部作品")] = 20,
    media_type: Annotated[
        MediaType | None, typer.Option(help="按类型筛选；传 book/comic/other 才看得到非影视")
    ] = None,
    year: Annotated[int | None, typer.Option(help="按年份筛选")] = None,
    valid_only: Annotated[bool, typer.Option("--valid-only", help="只看校验通过的资源")] = False,
    links: Annotated[
        int, typer.Option(help="每季最多列出多少条链接；0 = 只看季列表")
    ] = DEFAULT_SEASON_LINKS,
) -> None:
    """按剧名搜索作品，按季列出资源。

    一部剧一条，季是子层 —— 搜「大主宰」给的是一条「大主宰（4 季）」，
    不是 448 条同名行。

    PostgreSQL 上走 pg_trgm 模糊匹配并按相似度排序，其余方言回落到 LIKE。
    默认只返回影视类型，小说/漫画要显式 `--media-type book`。
    """
    backend_name, rows, resources, total = _run(
        lambda: _search_work_rows(
            keyword,
            limit=limit,
            media_type=media_type,
            year=year,
            valid_only=valid_only,
            links=links,
        )
    )
    _dim(f"搜索后端 {backend_name}")
    if not rows:
        typer.echo(f"没有匹配 {keyword!r} 的作品")
        return

    for work in rows:
        _print_work_detail(work, resources, valid_only=valid_only)
    if total > len(rows):
        _dim(f"\n共 {total} 部作品，已显示前 {len(rows)} 部（--limit 调整）")


@app.command("doc")
def show_doc(doc_id: uuid.UUID) -> None:
    """查看一条原始文本及其解析状态。"""
    from funflix.base.db import session_scope
    from funflix.models import RawDocument

    async def _do():
        async with session_scope() as session:
            doc = await session.get(RawDocument, doc_id)
            if doc is None:
                _fail(f"文档 #{doc_id} 不存在")
            return doc

    doc = _run(_do)
    _heading(f"#{doc.id}  {doc.source_type.value}/{doc.source_name or '-'}")
    for label, value in [
        ("来源链接", doc.source_url or "-"),
        ("源侧消息", doc.source_msg_id or "-"),
        ("发布时间", doc.published_at or "-"),
        ("采集时间", doc.collected_at),
        ("解析状态", doc.parse_status.value),
        ("重试次数", doc.parse_attempts),
        ("最后错误", doc.parse_error or "-"),
        ("指纹", doc.content_hash[:16] + "…"),
    ]:
        typer.echo(f"  {label:<10} {value}")
    _dim("\n--- 原文 ---")
    typer.echo(doc.content)


# --- ingest ------------------------------------------------------------------


@app.command("ingest")
def ingest(
    path: Annotated[Path, typer.Argument(help="待导入文件：.txt 单条 / .jsonl 每行一条")],
    source_type: SourceType = SourceType.MANUAL,
    source_name: Annotated[str | None, typer.Option(help="来源名称")] = None,
    separator: Annotated[
        str | None, typer.Option(help="txt 的条目分隔符；不传则整个文件作为一条")
    ] = None,
) -> None:
    """从文件导入原始文本。"""
    from funflix.base.db import session_scope
    from funflix.schemas.raw import RawDocumentCreate
    from funflix.services.ingest import ingest_many

    if not path.exists():
        _fail(f"文件不存在: {path}")

    text = path.read_text(encoding="utf-8")
    payloads: list[RawDocumentCreate] = []

    if path.suffix == ".jsonl":
        for lineno, line in enumerate(text.splitlines(), 1):
            line = line.strip()
            if not line:
                continue
            try:
                payloads.append(RawDocumentCreate.model_validate(json.loads(line)))
            except Exception as exc:
                _warn(f"第 {lineno} 行解析失败，已跳过: {exc}")
    else:
        chunks = text.split(separator) if separator else [text]
        payloads = [
            RawDocumentCreate(content=c, source_type=source_type, source_name=source_name)
            for c in (chunk.strip() for chunk in chunks)
            if c
        ]

    if not payloads:
        _fail("没有可导入的内容")

    async def _do() -> tuple[int, int]:
        async with session_scope() as session:
            outcomes = await ingest_many(session, payloads)
            await session.commit()
            dup = sum(1 for o in outcomes if o.duplicated)
            return len(outcomes) - dup, dup

    created, duplicated = _run(_do)
    _ok(f"导入完成：新增 {created} 条，重复跳过 {duplicated} 条")


# --- enrich ------------------------------------------------------------------


@app.command("enrich")
def enrich(
    limit: Annotated[int, typer.Option("--limit", min=1, help="本轮最多富化多少部热门作品")] = 50,
    include_unverified: Annotated[
        bool, typer.Option("--all", help="包含尚无有效资源的作品（默认仅富化有可用资源的）")
    ] = False,
    rate: Annotated[float, typer.Option("--rate", min=0.1, help="每秒请求上限")] = 3.0,
) -> None:
    """用 TMDB 为热门影视作品补齐海报、简介、原名与年份。"""
    from funflix.base.db import session_scope
    from funflix.services.enrich import enrich_works

    async def _do():
        async with session_scope() as session:
            report = await enrich_works(
                session,
                limit=limit,
                valid_only=not include_unverified,
                rate_per_second=rate,
            )
            await session.commit()
            return report

    try:
        report = _run(_do)
    except ValueError as exc:
        _fail(str(exc))

    _table(
        [
            ["扫描作品", report.scanned],
            ["匹配命中", report.matched],
            ["已更新", report.updated],
            ["未命中", report.missed],
            ["异常", report.errors],
        ],
        ["项", "数量"],
    )
    _ok("作品元数据富化完成")
