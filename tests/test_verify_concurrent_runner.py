"""`concurrent_runner` 的 funworker 流水线：产出必须与顺序版 `check_resource` 一致。

生产者/消费者线程各自建专属 `AsyncEngine`——`:memory:` 库每条连接都是空的，
必须落到共享文件的 SQLite 库，多个独立引擎才能看到同一份数据（见
`tests/test_concurrent_runner.py` 同样的理由）。
"""

from __future__ import annotations

import asyncio
import queue
import threading
import time
import uuid
from contextlib import asynccontextmanager

import pytest
from sqlalchemy import select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from funflix.base import dbconflict
from funflix.base.config import Settings
from funflix.base.enums import CheckStatus, Provider
from funflix.models import Base, Resource, utcnow
from funflix.services.verify import concurrent_runner as cr
from funflix.services.verify.base import CheckOutcome, LinkRef
from funflix.services.verify.concurrent_runner import (
    _pipeline_counts,
    _pipeline_pending,
    _VerifyConsumer,
)


class FakeProbe:
    name = "fake"
    needs_auth = False

    def __init__(self, provider: Provider) -> None:
        self.provider = provider

    async def check(self, ref: LinkRef) -> CheckOutcome:
        if ref.share_id.startswith("boom"):
            raise RuntimeError("probe exploded")
        status = CheckStatus.INVALID if ref.share_id.startswith("invalid") else CheckStatus.VALID
        return CheckOutcome(status=status, title=f"title-{ref.share_id}")


def fake_get_probe(provider: Provider):
    return FakeProbe(provider)


def make_resource(n: int, **kwargs) -> Resource:
    now = utcnow()
    defaults = dict(
        provider=Provider.QUARK,
        share_id=f"share{n:06d}",
        url=f"https://pan.quark.cn/s/fake{n:06d}",
        check_status=CheckStatus.UNCHECKED,
        first_seen_at=now,
        last_seen_at=now,
    )
    return Resource(**{**defaults, **kwargs})


@asynccontextmanager
async def open_session(url: str):
    engine = create_async_engine(url)
    maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with maker() as session:
        yield session
    await engine.dispose()


@pytest.fixture
async def db_url(tmp_path) -> str:
    url = f"sqlite+aiosqlite:///{tmp_path}/verify_pipeline.db"
    engine = create_async_engine(url)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    await engine.dispose()
    return url


class TestRunVerifyPipeline:
    @pytest.mark.asyncio
    async def test_matches_sequential_check_resource_for_independent_resources(
        self, db_url, monkeypatch
    ) -> None:
        monkeypatch.setattr(cr, "get_probe", fake_get_probe)
        async with open_session(db_url) as session:
            session.add_all([make_resource(n) for n in range(1, 4)])
            await session.commit()

        reports = cr.run_verify_pipeline(
            settings=Settings(database_url=db_url), concurrency=1, rate=0.0
        )

        assert len(reports) == 3
        assert all(r.status is CheckStatus.VALID for r in reports)
        async with open_session(db_url) as session:
            rows = list(await session.scalars(select(Resource)))
            assert {r.check_status for r in rows} == {CheckStatus.VALID}
            assert all(r.last_checked_at is not None for r in rows)

    @pytest.mark.asyncio
    async def test_concurrency_and_multiple_flushes_update_each_resource_once(
        self, db_url, monkeypatch
    ) -> None:
        monkeypatch.setattr(cr, "get_probe", fake_get_probe)
        resources = [make_resource(n) for n in range(1, 7)]
        async with open_session(db_url) as session:
            session.add_all(resources)
            await session.commit()
        resource_ids = {r.id for r in resources}

        reports = cr.run_verify_pipeline(
            settings=Settings(database_url=db_url),
            concurrency=3,
            batch_size=2,
            write_batch=2,
            rate=0.0,
        )

        assert len(reports) == 6
        assert {r.resource_id for r in reports} == resource_ids
        async with open_session(db_url) as session:
            rows = list(await session.scalars(select(Resource)))
            assert all(r.check_attempts == 1 for r in rows), "重复校验了同一条资源"

    @pytest.mark.asyncio
    async def test_probe_exception_becomes_error_outcome_not_crash(
        self, db_url, monkeypatch
    ) -> None:
        """处理单元线程里探针抛异常不能让流水线崩掉——兜底成 ERROR 结论传给消费者。"""
        monkeypatch.setattr(cr, "get_probe", fake_get_probe)
        resource = make_resource(1, share_id="boom001")
        async with open_session(db_url) as session:
            session.add(resource)
            await session.commit()
        resource_id = resource.id

        reports = cr.run_verify_pipeline(
            settings=Settings(database_url=db_url), concurrency=1, rate=0.0
        )

        assert len(reports) == 1
        assert reports[0].status is CheckStatus.ERROR
        async with open_session(db_url) as session:
            resource = await session.get(Resource, resource_id)
            assert resource.check_status is CheckStatus.ERROR
            assert resource.next_check_at is not None, "ERROR 要退避重试，不是永久停手"

    @pytest.mark.asyncio
    async def test_progress_callback_reports_enqueued_and_done_counts(
        self, db_url, monkeypatch
    ) -> None:
        """`on_progress(total_enqueued, total_done)` 轮询驱动，不绑死在落库批大小上。"""
        monkeypatch.setattr(cr, "get_probe", fake_get_probe)
        async with open_session(db_url) as session:
            session.add_all([make_resource(n) for n in range(1, 6)])
            await session.commit()

        calls: list[tuple[int, int]] = []
        reports = cr.run_verify_pipeline(
            settings=Settings(database_url=db_url),
            concurrency=1,
            write_batch=100,
            rate=0.0,
            on_progress=lambda total, done: calls.append((total, done)),
        )

        assert len(reports) == 5
        assert calls, "轮询进度回调至少要触发一次"
        total, done = calls[-1]
        assert total == done == 5

    @pytest.mark.asyncio
    async def test_limit_caps_how_many_resources_are_processed(self, db_url, monkeypatch) -> None:
        monkeypatch.setattr(cr, "get_probe", fake_get_probe)
        async with open_session(db_url) as session:
            session.add_all([make_resource(n) for n in range(1, 6)])
            await session.commit()

        reports = cr.run_verify_pipeline(
            settings=Settings(database_url=db_url), concurrency=2, rate=0.0, limit=2
        )

        assert len(reports) == 2

    @pytest.mark.asyncio
    async def test_empty_queue_returns_no_reports(self, db_url, monkeypatch) -> None:
        monkeypatch.setattr(cr, "get_probe", fake_get_probe)
        reports = cr.run_verify_pipeline(
            settings=Settings(database_url=db_url), concurrency=2, rate=0.0
        )
        assert reports == []

    @pytest.mark.asyncio
    async def test_recheck_all_false_skips_already_valid_resources(
        self, db_url, monkeypatch
    ) -> None:
        monkeypatch.setattr(cr, "get_probe", fake_get_probe)
        pending_resource = make_resource(2)
        now = utcnow()
        async with open_session(db_url) as session:
            session.add(
                make_resource(
                    1,
                    check_status=CheckStatus.VALID,
                    last_checked_at=now,
                    next_check_at=now + __import__("datetime").timedelta(days=7),
                )
            )
            session.add(pending_resource)
            await session.commit()

        reports = cr.run_verify_pipeline(
            settings=Settings(database_url=db_url), concurrency=1, rate=0.0
        )

        assert len(reports) == 1
        assert reports[0].resource_id == pending_resource.id


class TestProviderQueues:
    """生产者按网盘拆队列、严格轮转往外吐。

    拆队列是为了不让慢网盘占住处理单元线程：限流以前在处理单元线程里阻塞着做，
    阿里云盘（1 次/秒）会把线程一个个占去睡觉，夸克（5 次/秒，队列里的大头）
    只能排在后面干等——实测 300 条跑了 5 分 05 秒，整体退化成 1 条/秒。

    严格轮转是为了压住**单个网盘的持续频次**：生产端要是按"谁的令牌先就绪就吐
    谁"，快网盘会在慢网盘的冷却窗口里连吐一串（`夸克×8 → 阿里 → 夸克×8`），
    夸克那头就是实打实 5 次/秒的持续量。线上把阿里从 8% 打到 33% 限流的正是
    这种持续量。
    """

    def _producer(self, db_url: str, *, batch_size: int, limiter) -> cr._VerifyProducer:
        return cr._VerifyProducer(
            queue.Queue(),
            settings=Settings(database_url=db_url),
            limit=None,
            batch_size=batch_size,
            recheck_all=False,
            rate_limiter=limiter,
        )

    @staticmethod
    def _in_thread(producer: cr._VerifyProducer, body):
        """在独立线程里跑生产者的 `on_start`/`produce`/`on_stop`。

        生产者自己建事件循环、用 `run_until_complete` 同步查库，不能在测试本身的
        事件循环里调（`asyncio_mode=auto`，测试函数是跑在循环里的）。生产环境里
        它也正是独占一个线程，所以这么测跟实际跑法一致。
        """

        def run():
            producer.on_start()
            try:
                return body()
            finally:
                producer.on_stop()

        return asyncio.to_thread(run)

    @pytest.mark.asyncio
    async def test_rotation_order_is_deterministic(self, db_url) -> None:
        """轮转顺序必须是定好的，不能跟着 `PYTHONHASHSEED` 每个进程变。

        `CHECKABLE_PROVIDERS` 是 `frozenset`，直接 `list()` 出来的顺序每次运行都
        不一样。这条流水线一轮跑 80 分钟，序列不可复现就等于出了问题查不动 ——
        这个测试本身就是这么被抓出来的：同一条命令跑五遍，三遍红两遍绿。
        """
        from funflix.base.enums import CHECKABLE_PROVIDERS
        from funflix.services.verify.runner import BlockingRateLimiter

        producer = self._producer(
            db_url, batch_size=10, limiter=BlockingRateLimiter(rate_per_second=0.0)
        )
        await self._in_thread(producer, lambda: None)

        assert producer._order == sorted(CHECKABLE_PROVIDERS, key=lambda p: p.value)

    @pytest.mark.asyncio
    async def test_providers_come_out_strictly_alternating(self, db_url) -> None:
        """两家都有活时，吐出来的必须是一条一条交替，不是一家连吐一串。"""
        from funflix.services.verify.runner import BlockingRateLimiter

        async with open_session(db_url) as session:
            session.add_all(
                [
                    make_resource(n, provider=Provider.ALIPAN, share_id=f"ali{n:03d}")
                    for n in range(1, 4)
                ]
            )
            session.add_all([make_resource(n) for n in range(4, 7)])
            await session.commit()

        # 两家都不限速：序列只由轮转决定，不受令牌节奏干扰
        limiter = BlockingRateLimiter(rate_per_second=0.0)
        producer = self._producer(db_url, batch_size=10, limiter=limiter)
        got = await self._in_thread(producer, lambda: [producer.produce() for _ in range(6)])

        seq = [item["provider"] for item in got]
        # 定序后 `_order` 是 alipan/ctfile/pan123/quark/uc，阿里在夸克前面，所以阿里先出
        assert seq == [Provider.ALIPAN, Provider.QUARK] * 3, f"不是严格交替：{seq}"

    @pytest.mark.asyncio
    async def test_a_fast_provider_does_not_jump_the_queue(self, db_url) -> None:
        """轮到的网盘还在冷却时，后面的网盘不许插队 —— 宁可等它。

        这正是 33% 限流的来源：谁就绪吐谁的话，夸克会在阿里每一秒的冷却窗口里
        连吐一串，对夸克就是 5 次/秒的持续量。
        """
        from funflix.services.verify.runner import BlockingRateLimiter

        async with open_session(db_url) as session:
            session.add_all(
                [
                    make_resource(n, provider=Provider.ALIPAN, share_id=f"ali{n:03d}")
                    for n in range(1, 3)
                ]
            )
            session.add_all([make_resource(n) for n in range(3, 6)])
            await session.commit()

        # 夸克不限速，阿里 10 次/秒（0.1 秒一条，够测出"等了"又不拖慢测试）
        limiter = BlockingRateLimiter(rate_per_second=0.0, overrides={Provider.ALIPAN: 10.0})
        # 先把阿里这一轮的令牌替它用掉，模拟"轮到阿里、可阿里正在冷却"
        assert limiter.try_acquire(Provider.ALIPAN) is True

        producer = self._producer(db_url, batch_size=10, limiter=limiter)
        started = time.monotonic()
        got = await self._in_thread(producer, lambda: [producer.produce() for _ in range(2)])
        elapsed = time.monotonic() - started

        seq = [item["provider"] for item in got]
        # 第一条仍然是阿里：生产者等满了它的冷却，没让夸克顶上来
        assert seq == [Provider.ALIPAN, Provider.QUARK], f"夸克插队了：{seq}"
        assert elapsed >= 0.1, f"没等阿里的冷却就吐了，只用了 {elapsed:.3f}s"

    @pytest.mark.asyncio
    async def test_exhausted_provider_drops_out_of_the_rotation(self, db_url) -> None:
        """一家的活干完了就从轮转里摘掉，剩下的继续交替（A B A B → A A A）。"""
        from funflix.services.verify.runner import BlockingRateLimiter

        async with open_session(db_url) as session:
            session.add_all(
                [
                    make_resource(n, provider=Provider.ALIPAN, share_id=f"ali{n:03d}")
                    for n in range(1, 4)
                ]
            )
            # 夸克只有一条
            session.add(make_resource(9))
            await session.commit()

        limiter = BlockingRateLimiter(rate_per_second=0.0)
        producer = self._producer(db_url, batch_size=10, limiter=limiter)
        got = await self._in_thread(producer, lambda: [producer.produce() for _ in range(4)])

        seq = [item["provider"] for item in got]
        assert seq == [
            Provider.ALIPAN,
            Provider.QUARK,
            Provider.ALIPAN,
            Provider.ALIPAN,
        ], f"夸克耗尽后没有退化成阿里独跑：{seq}"

    @pytest.mark.asyncio
    async def test_rotation_waits_instead_of_spinning_on_one_provider(self, db_url) -> None:
        """只剩一家时，轮转退化成"按它自己的节奏"，而不是空转或超速。"""
        from funflix.services.verify.runner import BlockingRateLimiter

        async with open_session(db_url) as session:
            session.add_all(
                [
                    make_resource(n, provider=Provider.ALIPAN, share_id=f"ali{n:03d}")
                    for n in range(1, 4)
                ]
            )
            await session.commit()

        limiter = BlockingRateLimiter(rate_per_second=0.0, overrides={Provider.ALIPAN: 20.0})
        producer = self._producer(db_url, batch_size=10, limiter=limiter)
        started = time.monotonic()
        got = await self._in_thread(producer, lambda: [producer.produce() for _ in range(3)])
        elapsed = time.monotonic() - started

        assert [item["provider"] for item in got] == [Provider.ALIPAN] * 3
        # 20 次/秒 = 0.05 秒一条，三条之间有两个间隔
        assert elapsed >= 0.1, f"独跑时没按自己的节奏限流，只用了 {elapsed:.3f}s"

    @pytest.mark.asyncio
    async def test_each_provider_pages_on_its_own_cursor(self, db_url) -> None:
        """翻页游标也得按网盘各自一条，否则一页全是慢网盘时快网盘的缓冲区一直是空的。"""
        import datetime as dt

        from funflix.services.verify.runner import BlockingRateLimiter

        old = utcnow() - dt.timedelta(days=30)
        async with open_session(db_url) as session:
            # 阿里这两条排在全局顺序（last_checked_at, id）的最前面
            session.add_all(
                [
                    make_resource(
                        n,
                        provider=Provider.ALIPAN,
                        share_id=f"ali{n:03d}",
                        check_status=CheckStatus.INVALID,
                        last_checked_at=old,
                        next_check_at=old,
                    )
                    for n in (1, 2)
                ]
            )
            session.add(make_resource(3))
            await session.commit()

        # batch_size=1：共享一条游标的话，第一页只会是最早的那条阿里，
        # 夸克的缓冲区此刻必然是空的。
        producer = self._producer(
            db_url, batch_size=1, limiter=BlockingRateLimiter(rate_per_second=0.0)
        )

        def body() -> dict[Provider, uuid.UUID]:
            # 吐到没得吐为止。`produce` 一吐出东西就返回，所以要跑够轮数才能让
            # 轮转把每个网盘都轮到。
            for _ in range(20):
                try:
                    producer.produce()
                except StopIteration:
                    break
            return dict(producer._last_id)

        cursors = await self._in_thread(producer, body)

        # 两个网盘各自的游标都往前走了：各翻各的页。共享一条游标时，
        # 第一页（batch_size=1）只会是最早的那条阿里，夸克要等阿里翻完才轮得到。
        zero = uuid.UUID(int=0)
        assert cursors[Provider.ALIPAN] != zero
        assert cursors[Provider.QUARK] != zero

    @pytest.mark.asyncio
    async def test_mixed_providers_all_get_verified(self, db_url, monkeypatch) -> None:
        """端到端：轮转不能把任何一个网盘落下，也不能重复吐。"""
        monkeypatch.setattr(cr, "get_probe", fake_get_probe)
        async with open_session(db_url) as session:
            session.add(make_resource(1, provider=Provider.ALIPAN, share_id="ali001"))
            session.add(make_resource(2, provider=Provider.UC, share_id="uc001"))
            session.add_all([make_resource(n) for n in range(3, 6)])
            # 不可校验的网盘照旧不进队列
            session.add(make_resource(9, provider=Provider.BAIDU, share_id="baidu1"))
            await session.commit()

        reports = cr.run_verify_pipeline(
            settings=Settings(database_url=db_url), concurrency=2, rate=0.0
        )

        assert len(reports) == 5
        async with open_session(db_url) as session:
            rows = list(await session.scalars(select(Resource)))
            by_provider = {r.provider: r for r in rows}
            assert by_provider[Provider.BAIDU].check_attempts == 0
            assert all(r.check_attempts == 1 for r in rows if r.provider is not Provider.BAIDU), (
                "重复校验了同一条资源"
            )

    @pytest.mark.asyncio
    async def test_limit_counts_rows_across_all_providers(self, db_url, monkeypatch) -> None:
        """`--limit` 是「总共吐出几条」，不是「每个网盘各几条」。"""
        monkeypatch.setattr(cr, "get_probe", fake_get_probe)
        async with open_session(db_url) as session:
            session.add(make_resource(1, provider=Provider.ALIPAN, share_id="ali001"))
            session.add(make_resource(2, provider=Provider.UC, share_id="uc001"))
            session.add_all([make_resource(n) for n in range(3, 8)])
            await session.commit()

        reports = cr.run_verify_pipeline(
            settings=Settings(database_url=db_url), concurrency=2, rate=0.0, limit=3
        )

        assert len(reports) == 3


class TestMaxSeconds:
    """墙上时间预算：到点停止产出，但已经吐出去的要正常探完、正常落库。

    有这个闸门是因为 `--limit` 控不住时长：吞吐由最慢那个网盘的限速决定，
    「多少条」能跑多久取决于待校验队列里各网盘的占比（线上 77% 是阿里云盘，
    1 次/秒），事先算不准。GitHub Action 的 `timeout-minutes` 一到就是整轮
    cancelled，连已经探完的结论都看不出跑没跑完。
    """

    @pytest.mark.asyncio
    async def test_budget_expires_without_losing_finished_work(self, db_url, monkeypatch) -> None:
        monkeypatch.setattr(cr, "get_probe", fake_get_probe)
        async with open_session(db_url) as session:
            session.add_all([make_resource(n) for n in range(1, 11)])
            await session.commit()

        # 1 次/秒 × 10 条 = 跑满要 10 秒，预算只给 2 秒
        reports = cr.run_verify_pipeline(
            settings=Settings(database_url=db_url), concurrency=2, rate=1.0, max_seconds=2.0
        )

        assert 1 <= len(reports) < 10, "预算没起作用（跑完了）或一条都没来得及探"
        async with open_session(db_url) as session:
            rows = list(await session.scalars(select(Resource)))
        # 吐出去的全部落了库，剩下的一条没动——下一轮接着往下走
        attempted = [r for r in rows if r.check_attempts]
        assert len(attempted) == len(reports)
        assert all(r.check_attempts == 1 for r in attempted)

    @pytest.mark.asyncio
    async def test_zero_budget_stops_before_touching_the_database(self, db_url) -> None:
        """预算算成 0 或负数时立刻收工，不是当成「不限」。"""
        from funflix.services.verify.runner import BlockingRateLimiter

        async with open_session(db_url) as session:
            session.add(make_resource(1))
            await session.commit()

        producer = cr._VerifyProducer(
            queue.Queue(),
            settings=Settings(database_url=db_url),
            limit=None,
            batch_size=10,
            recheck_all=False,
            rate_limiter=BlockingRateLimiter(rate_per_second=0.0),
            max_seconds=0.0,
        )

        def body() -> None:
            with pytest.raises(StopIteration):
                producer.produce()

        await TestProviderQueues._in_thread(producer, body)


class TestPipelinePending:
    def test_pending_sums_both_queue_backlogs(self) -> None:
        """理由同 `tests/test_concurrent_runner.py::TestPipelinePending`。"""

        class _FakeProducer:
            def stats(self) -> dict[str, int]:
                return {"output_qsize": 3}

        class _FakeConsumer:
            def stats(self) -> dict[str, int]:
                return {"input_qsize": 2}

        class _FakePipeline:
            producer = _FakeProducer()
            consumer = _FakeConsumer()

        assert _pipeline_pending(_FakePipeline()) == 5  # type: ignore[arg-type]

    def test_pending_zero_once_both_queues_drain(self) -> None:
        class _FakeProducer:
            def stats(self) -> dict[str, int]:
                return {"output_qsize": 0}

        class _FakeConsumer:
            def stats(self) -> dict[str, int]:
                return {"input_qsize": 0}

        class _FakePipeline:
            producer = _FakeProducer()
            consumer = _FakeConsumer()

        assert _pipeline_pending(_FakePipeline()) == 0  # type: ignore[arg-type]


class TestPipelineCounts:
    def test_done_tracks_consumer_consumed_not_pool_processed(self) -> None:
        """理由同 `tests/test_concurrent_runner.py::TestPipelineCounts`。"""

        class _FakeProducer:
            def stats(self) -> dict[str, int]:
                return {"produced": 150}

        class _FakePool:
            def stats(self) -> dict[str, int]:
                return {"processed": 140, "failed": 3}

        class _FakeConsumer:
            def stats(self) -> dict[str, int]:
                return {"consumed": 25, "failed": 0}

        class _FakePipeline:
            producer = _FakeProducer()
            pool = _FakePool()
            consumer = _FakeConsumer()

        total, done = _pipeline_counts(_FakePipeline())  # type: ignore[arg-type]

        assert total == 150
        assert done == 25


class TestVerifyConsumerFlushInterval:
    def test_flushes_on_time_even_when_under_write_batch(self, monkeypatch) -> None:
        """理由同 `tests/test_concurrent_runner.py::TestParseConsumerFlushInterval`。"""
        q: queue.Queue = queue.Queue()
        consumer = _VerifyConsumer(
            q,
            settings=Settings(database_url="sqlite+aiosqlite:///:memory:"),
            write_batch=1000,
            flush_interval=0.01,
        )
        consumer.get_timeout = 0.01

        flushed: list[list[dict]] = []
        monkeypatch.setattr(consumer, "consume_batch", flushed.append)

        thread = threading.Thread(target=consumer._loop)
        thread.start()
        try:
            q.put({"resource_id": 1})
            time.sleep(0.05)
            assert flushed == [[{"resource_id": 1}]], "过了 flush_interval 应该已经落库一次"

            q.put({"resource_id": 2})
            time.sleep(0.05)
        finally:
            consumer.request_stop()
            thread.join(timeout=2)

        assert flushed == [[{"resource_id": 1}], [{"resource_id": 2}]]


class TestFlushRetry:
    """落库撞上并发写入冲突时重试，而不是把这批探测结果丢掉。

    `resource` 同时被别的节点写（parse 在重建资源、`relink-checks` 在批量回填
    历史结论），加锁顺序不一致就会死锁。实测线上一轮 323 条里有 40 条栽在这上面。

    重试的通用语义（重试几次、哪些状态码才重试）在 `test_dbconflict.py` 里测，
    这里只盯住「落库这条路真的接上了那个重试器」。
    """

    @staticmethod
    def _conflict(sqlstate: str) -> DBAPIError:
        orig = Exception("deadlock detected")
        orig.sqlstate = sqlstate  # type: ignore[attr-defined]
        return DBAPIError("UPDATE resource ...", {}, orig)

    def _consumer(self) -> _VerifyConsumer:
        return _VerifyConsumer(
            queue.Queue(),
            settings=Settings(database_url="sqlite+aiosqlite:///:memory:"),
            write_batch=20,
        )

    @pytest.mark.asyncio
    async def test_deadlock_is_retried(self, monkeypatch) -> None:
        consumer = self._consumer()
        monkeypatch.setattr(dbconflict, "WRITE_CONFLICT_BACKOFF", 0.0)
        attempts: list[int] = []

        async def flaky(items):
            attempts.append(len(items))
            if len(attempts) == 1:
                raise self._conflict("40P01")

        monkeypatch.setattr(consumer, "_flush_once", flaky)
        await consumer._flush_batch([{"resource_id": 1}])

        assert attempts == [1, 1], "死锁应该重试一次就过"

    @pytest.mark.asyncio
    async def test_other_database_errors_are_not_retried(self, monkeypatch) -> None:
        """只重试瞬时冲突。约束违反之类的重试一万次也是同样的结果，白等。"""
        consumer = self._consumer()
        attempts: list[int] = []

        async def broken(items):
            attempts.append(1)
            raise self._conflict("23505")  # unique_violation

        monkeypatch.setattr(consumer, "_flush_once", broken)
        with pytest.raises(DBAPIError):
            await consumer._flush_batch([{"resource_id": 1}])

        assert attempts == [1]


class TestCountDue:
    @pytest.mark.asyncio
    async def test_counts_only_due_resources(self, session) -> None:
        now = utcnow()
        session.add(make_resource(1))
        session.add(
            make_resource(
                2,
                check_status=CheckStatus.VALID,
                last_checked_at=now,
                next_check_at=now + __import__("datetime").timedelta(days=7),
            )
        )
        session.add(make_resource(3, provider=Provider.BAIDU, share_id="baidu1"))
        await session.commit()

        assert await cr.count_due(session, recheck_all=False, limit=None) == 1

    @pytest.mark.asyncio
    async def test_recheck_all_ignores_next_check_at(self, session) -> None:
        now = utcnow()
        session.add(
            make_resource(
                1,
                check_status=CheckStatus.VALID,
                last_checked_at=now,
                next_check_at=now + __import__("datetime").timedelta(days=7),
            )
        )
        await session.commit()

        assert await cr.count_due(session, recheck_all=True, limit=None) == 1

    @pytest.mark.asyncio
    async def test_limit_caps_the_count(self, session) -> None:
        session.add_all([make_resource(n) for n in range(1, 6)])
        await session.commit()

        assert await cr.count_due(session, recheck_all=False, limit=2) == 2


class RateLimitedProbe:
    """按 share_id 前缀返回指定结论，用来驱动限流反馈。"""

    name = "fake"
    needs_auth = False

    def __init__(self, provider: Provider) -> None:
        self.provider = provider

    async def check(self, ref: LinkRef) -> CheckOutcome:
        if ref.share_id.startswith("limited"):
            return CheckOutcome(status=CheckStatus.RATE_LIMITED, detail="TooManyRequests")
        if ref.share_id.startswith("err"):
            return CheckOutcome(status=CheckStatus.ERROR, detail="ConnectTimeout")
        return CheckOutcome(status=CheckStatus.VALID)


class TestRateLimitFeedback:
    """探测结论要回流到限流器，让它自己收敛到跑得通的速率。

    `PROVIDER_RATE_LIMITS` 里的常数定不准：阿里云盘 1.0 次/秒在 25 条样本上
    测出 8% 被限流，线上长跑（run 37706256433，80 分钟 3,657 次调用）是 33%，
    1,339 次白打。差别是持续量顶穿了小时级配额，而配额看不见也会变 ——
    所以速率只能按反馈走，见 `runner._IntervalTable`。
    """

    def _processor(self, **kw):
        from funflix.services.verify.runner import BlockingRateLimiter

        limiter = BlockingRateLimiter(rate_per_second=10.0, **kw)
        return cr._VerifyProcessor(rate_limiter=limiter), limiter

    def test_rate_limited_slows_that_provider_down(self) -> None:
        proc, limiter = self._processor()
        before = limiter._interval_for(Provider.QUARK)
        proc._feed_back(Provider.QUARK, CheckStatus.RATE_LIMITED)
        assert limiter._interval_for(Provider.QUARK) > before

    def test_conclusive_results_walk_it_back(self) -> None:
        proc, limiter = self._processor()
        for _ in range(5):
            proc._feed_back(Provider.QUARK, CheckStatus.RATE_LIMITED)
        slowed = limiter._interval_for(Provider.QUARK)
        for status in (CheckStatus.VALID, CheckStatus.INVALID, CheckStatus.NEED_PASSWORD):
            proc._feed_back(Provider.QUARK, status)
        assert limiter._interval_for(Provider.QUARK) < slowed

    def test_error_and_unsupported_do_not_vote(self) -> None:
        """连接超时两边都不能证明，没探针更是一次请求都没发。

        上一轮线上 263 条 error 全是 `ConnectTimeout`：当成限流会把网盘无谓地
        摁到底，当成成功又会在真被硬封时越打越快，所以两边都不投票。
        """
        proc, limiter = self._processor()
        before = limiter._interval_for(Provider.QUARK)
        for _ in range(20):
            proc._feed_back(Provider.QUARK, CheckStatus.ERROR)
            proc._feed_back(Provider.QUARK, CheckStatus.UNSUPPORTED)
        assert limiter._interval_for(Provider.QUARK) == pytest.approx(before)
        assert limiter.intervals.factors() == {}

    @pytest.mark.asyncio
    async def test_pipeline_shares_one_limiter_and_converges(self, db_url, monkeypatch) -> None:
        """整条流水线跑一遍：限流器必须只有一个实例，而且真被反馈推慢了。

        只有一个实例是硬要求 —— 生产者读它决定下一条吐谁、处理单元回写反馈，
        各线程各建一份的话反馈就只影响自己那一份，等于白做。
        """
        monkeypatch.setattr(cr, "get_probe", lambda p: RateLimitedProbe(p))
        captured: list = []
        real = cr.BlockingRateLimiter

        def capture(*args, **kwargs):
            limiter = real(*args, **kwargs)
            limiter.intervals._circuit_cooldown = 0.05
            captured.append(limiter)
            return limiter

        monkeypatch.setattr(cr, "BlockingRateLimiter", capture)

        async with open_session(db_url) as session:
            session.add_all([make_resource(n, share_id=f"limited{n:04d}") for n in range(1, 7)])
            await session.commit()

        reports = cr.run_verify_pipeline(
            settings=Settings(database_url=db_url), concurrency=2, rate=100.0
        )

        assert len(reports) == 6
        assert all(r.status is CheckStatus.RATE_LIMITED for r in reports)
        assert len(captured) == 1, "生产者和处理单元必须共用同一个限流器实例"
        factors = captured[0].intervals.factors()
        assert factors.get(Provider.QUARK, 1.0) > 1.0, "六条全被限流，速率却没放慢"

    @pytest.mark.asyncio
    async def test_a_clean_run_leaves_the_floor_alone(self, db_url, monkeypatch) -> None:
        """全程顺利不该让它比实测下限更快 —— 那张表是风控线，不是加速起点。"""
        monkeypatch.setattr(cr, "get_probe", lambda p: RateLimitedProbe(p))
        captured: list = []
        real = cr.BlockingRateLimiter

        def capture(*args, **kwargs):
            limiter = real(*args, **kwargs)
            limiter.intervals._circuit_cooldown = 0.05
            captured.append(limiter)
            return limiter

        monkeypatch.setattr(cr, "BlockingRateLimiter", capture)

        async with open_session(db_url) as session:
            session.add_all([make_resource(n) for n in range(1, 7)])
            await session.commit()

        reports = cr.run_verify_pipeline(
            settings=Settings(database_url=db_url), concurrency=2, rate=100.0
        )

        assert all(r.status is CheckStatus.VALID for r in reports)
        limiter = captured[0]
        assert limiter.intervals.factors() == {}
        assert limiter._interval_for(Provider.QUARK) == pytest.approx(
            limiter.intervals.base_interval_for(Provider.QUARK)
        )
