"""针对架构与逻辑优化项的回归测试：
- 异步 check_resource 自适应限速反馈与网盘熔断器
- backoff 抖动与现代 UA 池
- stats 去重扫描与 work/provider 统计
- search 联合筛选（valid_only + provider）、别名/原名检索、排序
- CLI 分包后的命令树与 CliRunner 冒烟测试
"""

from __future__ import annotations

import uuid
from datetime import timedelta

import pytest
from sqlalchemy import insert
from typer.testing import CliRunner

from funflix.base.backoff import BASE_BACKOFF, MAX_BACKOFF, backoff
from funflix.base.enums import CheckStatus, MediaType, Provider
from funflix.base.http import UA_POOL, json_headers, random_ua
from funflix.cli import app
from funflix.models import Media, Resource, Work, media_resource, utcnow
from funflix.services.search import SearchQuery, count_works, search_works
from funflix.services.stats import collect_provider_stats, collect_stats
from funflix.services.verify.base import CheckOutcome, LinkRef
from funflix.services.verify.runner import RateLimiter, check_resource


class _CountingProbe:
    name = "counting-probe"
    provider = Provider.QUARK
    needs_auth = False

    def __init__(self, outcome: CheckOutcome) -> None:
        self._outcome = outcome
        self.calls = 0

    async def check(self, ref: LinkRef) -> CheckOutcome:
        self.calls += 1
        return self._outcome


async def _make_resource(session, share_id: str, provider: Provider = Provider.QUARK) -> Resource:
    now = utcnow()
    resource = Resource(
        provider=provider,
        share_id=share_id,
        url=f"https://pan.quark.cn/s/{share_id}",
        check_status=CheckStatus.UNCHECKED,
        first_seen_at=now,
        last_seen_at=now,
    )
    session.add(resource)
    await session.flush()
    return resource


class TestHttpAndBackoff:
    def test_ua_pool_is_modern_and_used_in_headers(self) -> None:
        assert len(UA_POOL) >= 3
        assert random_ua() in UA_POOL
        headers = json_headers("https://pan.quark.cn/")
        assert headers["User-Agent"] in UA_POOL
        assert headers["Referer"] == "https://pan.quark.cn/"

    def test_backoff_jitter_stays_within_additive_bounds(self) -> None:
        base = backoff(2)
        assert base == timedelta(minutes=4)
        for _ in range(30):
            val = backoff(2, jitter=0.2)
            assert base <= val <= min(base * 1.2, MAX_BACKOFF)
        assert backoff(0, jitter=0.2) >= BASE_BACKOFF


@pytest.mark.asyncio
class TestAsyncLimiterFeedbackAndCircuitBreaker:
    async def test_check_resource_feeds_back_rate_limit_and_conclusive(self, session) -> None:
        limiter = RateLimiter(rate_per_second=1000.0, overrides={}, jitter=0.0)
        base = limiter.intervals.interval_for(Provider.QUARK)

        r1 = await _make_resource(session, "rl1")
        await check_resource(
            session, r1, _CountingProbe(CheckOutcome(CheckStatus.RATE_LIMITED)), limiter=limiter
        )
        slowed = limiter.intervals.interval_for(Provider.QUARK)
        assert slowed > base

        r2 = await _make_resource(session, "ok1")
        await check_resource(
            session, r2, _CountingProbe(CheckOutcome(CheckStatus.VALID)), limiter=limiter
        )
        assert limiter.intervals.interval_for(Provider.QUARK) < slowed

    async def test_circuit_breaker_short_circuits_probe_calls(self, session) -> None:
        limiter = RateLimiter(rate_per_second=1000.0, overrides={}, jitter=0.0)
        limiter.intervals._circuit_threshold = 2
        limiter.intervals._circuit_cooldown = 60.0
        probe = _CountingProbe(CheckOutcome(CheckStatus.RATE_LIMITED))

        for i in range(4):
            res = await _make_resource(session, f"cb{i}")
            report = await check_resource(session, res, probe, limiter=limiter)
            assert report.status is CheckStatus.RATE_LIMITED

        # 前 2 次真正打探针并触发熔断，后 2 次被熔断器直接短路
        assert probe.calls == 2
        assert limiter.intervals.is_circuit_open(Provider.QUARK)

    async def test_blocking_limiter_respects_circuit_breaker(self) -> None:
        from funflix.services.verify.runner import BlockingRateLimiter

        limiter = BlockingRateLimiter(rate_per_second=1000.0, overrides={}, jitter=0.0)
        limiter.intervals._circuit_threshold = 2
        limiter.intervals._circuit_cooldown = 30.0

        assert limiter.try_acquire(Provider.QUARK) is True
        limiter.intervals.on_rate_limited(Provider.QUARK)
        limiter.intervals.on_rate_limited(Provider.QUARK)

        assert limiter.intervals.is_circuit_open(Provider.QUARK)
        assert limiter.wait_time(Provider.QUARK) > 10.0
        assert limiter.try_acquire(Provider.QUARK) is False
        snap = limiter.intervals.status_snapshot([Provider.QUARK])
        assert snap["quark"]["factor"] > 1.0
        assert snap["quark"]["circuit_remaining"] > 10.0


@pytest.mark.asyncio
class TestSearchAndStatsOptimizations:
    async def test_valid_only_and_provider_require_same_resource(self, session) -> None:
        now = utcnow()
        work = Work(
            title="跨盘剧",
            norm_key="跨盘剧",
            original_title="Cross Drive Drama",
            aliases=["跨网盘别名"],
            media_type=MediaType.TV,
            year=2025,
            resource_count=2,
            valid_resource_count=1,
        )
        session.add(work)
        await session.flush()

        media = Media(
            work_id=work.id,
            season=1,
            title="跨盘剧 第1季",
            norm_key="跨盘剧",
            media_type=MediaType.TV,
            year=2025,
            aliases=[],
        )
        # 夸克失效、百度有效
        r_quark_dead = Resource(
            provider=Provider.QUARK,
            share_id="deadq1",
            url="https://pan.quark.cn/s/deadq1",
            check_status=CheckStatus.INVALID,
            first_seen_at=now,
            last_seen_at=now,
        )
        r_baidu_ok = Resource(
            provider=Provider.BAIDU,
            share_id="okbd1",
            url="https://pan.baidu.com/s/1okbd1",
            check_status=CheckStatus.VALID,
            first_seen_at=now,
            last_seen_at=now,
        )
        session.add_all([media, r_quark_dead, r_baidu_ok])
        await session.flush()
        for res in (r_quark_dead, r_baidu_ok):
            await session.execute(
                insert(media_resource).values(media_id=media.id, resource_id=res.id, created_at=now)
            )
        await session.commit()

        # 夸克 + 只看有效 不应命中（夸克那条是失效的）
        q_quark_valid = SearchQuery(provider=Provider.QUARK, valid_only=True)
        assert await search_works(session, q_quark_valid) == []
        assert await count_works(session, q_quark_valid) == 0

        # 百度 + 只看有效 应命中
        q_baidu_valid = SearchQuery(provider=Provider.BAIDU, valid_only=True)
        assert [w.title for w in await search_works(session, q_baidu_valid)] == ["跨盘剧"]

        # 别名与原名搜索
        alias_hits = await search_works(session, SearchQuery(keyword="跨网盘别名"))
        assert [w.title for w in alias_hits] == ["跨盘剧"]
        orig_hits = await search_works(session, SearchQuery(keyword="Cross Drive"))
        assert [w.title for w in orig_hits] == ["跨盘剧"]

    async def test_sort_by_resources_and_valid(self, session) -> None:
        now = utcnow()
        specs = [
            ("少资源多有效", 2, 2),
            ("多资源零有效", 10, 0),
            ("中资源中有效", 5, 1),
        ]
        for title, total_cnt, valid_cnt in specs:
            w = Work(
                title=title,
                norm_key=title,
                media_type=MediaType.MOVIE,
                year=2024,
                aliases=[],
                resource_count=total_cnt,
                valid_resource_count=valid_cnt,
            )
            session.add(w)
            await session.flush()
            m = Media(
                work_id=w.id,
                season=0,
                title=title,
                norm_key=title,
                media_type=MediaType.MOVIE,
                year=2024,
                aliases=[],
            )
            r = Resource(
                provider=Provider.QUARK,
                share_id=uuid.uuid4().hex[:10],
                url="https://pan.quark.cn/s/" + uuid.uuid4().hex[:10],
                check_status=CheckStatus.VALID,
                first_seen_at=now,
                last_seen_at=now,
            )
            session.add_all([m, r])
            await session.flush()
            await session.execute(
                insert(media_resource).values(media_id=m.id, resource_id=r.id, created_at=now)
            )
        await session.commit()

        by_res = [w.title for w in await search_works(session, SearchQuery(sort="resources"))]
        assert by_res == ["多资源零有效", "中资源中有效", "少资源多有效"]

        by_valid = [w.title for w in await search_works(session, SearchQuery(sort="valid"))]
        assert by_valid == ["少资源多有效", "中资源中有效", "多资源零有效"]

    async def test_stats_work_and_provider_breakdown(self, session) -> None:
        now = utcnow()
        w = Work(
            title="大主宰",
            norm_key="大主宰",
            media_type=MediaType.ANIME,
            year=2023,
            aliases=[],
        )
        session.add(w)
        await session.flush()
        for season in (1, 2):
            session.add(
                Media(
                    work_id=w.id,
                    season=season,
                    title=f"大主宰 第{season}季",
                    norm_key="大主宰",
                    media_type=MediaType.ANIME,
                    year=2023,
                    aliases=[],
                )
            )
        session.add(
            Resource(
                provider=Provider.QUARK,
                share_id="st1",
                url="https://pan.quark.cn/s/st1",
                check_status=CheckStatus.VALID,
                first_seen_at=now,
                last_seen_at=now,
            )
        )
        await session.commit()

        stats = await collect_stats(session)
        assert stats.work_total == 1
        assert stats.work_by_type == {"anime": 1}
        assert stats.media_total == 2
        assert stats.resource_by_check == {"valid": 1}
        assert stats.resource_by_provider == {"quark": 1}

        pstats = await collect_provider_stats(session)
        assert pstats == {
            "quark": {"total": 1, "valid": 1, "unchecked": 0, "invalid": 0, "other": 0}
        }


class TestCliSmoke:
    def test_cli_runner_smoke(self) -> None:
        runner = CliRunner()
        res_ver = runner.invoke(app, ["--version"])
        assert res_ver.exit_code == 0
        assert res_ver.stdout.strip()

        res_probes = runner.invoke(app, ["probes"])
        assert res_probes.exit_code == 0
        assert "quark" in res_probes.stdout

        res_ext = runner.invoke(app, ["extractors"])
        assert res_ext.exit_code == 0
        assert "rule" in res_ext.stdout

    def test_collect_merge_state_drops_none_keys(self) -> None:
        from funflix.services.collect.runner import _merge_state

        merged = _merge_state({"a": "1", "b": "2"}, {"b": None, "c": "3"})
        assert merged == {"a": "1", "c": "3"}


@pytest.mark.asyncio
class TestMultiRoundHardening:
    async def test_repair_never_deletes_live_media_with_stale_zero_counter(self, session) -> None:
        from funflix.models.repair import RepairKind, RepairState, RepairSymptom, RepairTask
        from funflix.services.repair.apply import apply_repairs
        from funflix.services.repair.scan import scan_media

        now = utcnow()
        work = Work(
            title="有效测试剧",
            norm_key="有效测试剧",
            media_type=MediaType.TV,
            year=2025,
            aliases=[],
            resource_count=0,
        )
        session.add(work)
        await session.flush()
        media = Media(
            work_id=work.id,
            season=1,
            title="有效测试剧",
            norm_key="有效测试剧",
            media_type=MediaType.TV,
            year=2025,
            aliases=[],
            resource_count=0,  # 故意制造滞后的 0 计数
        )
        res = await _make_resource(session, "live_stale_cnt")
        session.add(media)
        await session.flush()
        await session.execute(
            insert(media_resource).values(media_id=media.id, resource_id=res.id, created_at=now)
        )
        await session.commit()

        # scan 不应把实际有资源的 media 判成 EMPTY_SHELL
        scan_report = await scan_media(session, dry_run=False)
        assert scan_report.delete == 0

        # 纵深防御：即使队列里存在历史遗留的 EMPTY_SHELL 任务，apply 也会跳过不删
        session.add(
            RepairTask(
                kind=RepairKind.DELETE,
                symptom=RepairSymptom.EMPTY_SHELL,
                media_id=media.id,
                payload={},
                status=RepairState.PENDING,
                detected_at=now,
            )
        )
        await session.commit()
        apply_report = await apply_repairs(session, dry_run=False, force=True)
        assert apply_report.deleted == 0
        assert apply_report.skipped == 1
        assert await session.get(Media, media.id) is not None

    async def test_repair_retitle_propagates_media_type_and_year_to_work(self, session) -> None:
        from funflix.models.repair import RepairKind, RepairState, RepairSymptom, RepairTask
        from funflix.services.repair.apply import apply_repairs

        now = utcnow()
        work = Work(
            title="修仙小说",
            norm_key="修仙小说",
            media_type=MediaType.UNKNOWN,
            year=0,
            aliases=[],
        )
        session.add(work)
        await session.flush()
        media = Media(
            work_id=work.id,
            season=0,
            title="修仙小说 作者:某人",
            norm_key="修仙小说",
            media_type=MediaType.UNKNOWN,
            year=0,
            aliases=[],
        )
        session.add(media)
        await session.flush()
        session.add(
            RepairTask(
                kind=RepairKind.RETITLE,
                symptom=RepairSymptom.TITLE_DRIFT,
                media_id=media.id,
                payload={"title": "修仙小说", "media_type": MediaType.BOOK.value, "year": 2024},
                status=RepairState.PENDING,
                detected_at=now,
            )
        )
        await session.commit()

        report = await apply_repairs(session, dry_run=False, force=True)
        assert report.retitled == 1
        await session.refresh(work)
        assert work.media_type is MediaType.BOOK
        assert work.year == 2024

    async def test_claim_resources_reclaims_crashed_checking_with_null_next_check(
        self, session
    ) -> None:
        from funflix.worker.claim import claim_resources

        past = utcnow() - timedelta(hours=1)
        res = Resource(
            provider=Provider.QUARK,
            share_id="stuck_checking",
            url="https://pan.quark.cn/s/stuck_checking",
            check_status=CheckStatus.CHECKING,
            next_check_at=None,
            lease_until=past,
            first_seen_at=past,
            last_seen_at=past,
        )
        session.add(res)
        await session.commit()

        claimed = await claim_resources(session, limit=10)
        assert [r.id for r in claimed.rows] == [res.id]
        assert claimed.reclaimed == 1

    async def test_bencode_negative_length_does_not_infinite_loop(self) -> None:
        from funflix.services.collect.web import _torrent_magnet

        assert _torrent_magnet(b"d-3:xyze", "malicious") is None
        assert _torrent_magnet(b"d-1:ae", "malicious") is None

    async def test_size_overflow_rss_url_and_table_guards(self) -> None:
        from funflix.services.collect.rss import RSSCollector
        from funflix.services.maintenance import PRESERVED_TABLES
        from funflix.services.sync.tables import JOB_TABLES
        from funflix.services.text.normalize import extract_size_bytes

        assert extract_size_bytes("999999999999999999999999999999TB") is None
        assert extract_size_bytes("7.5GB") == int(7.5 * 1024**3)
        assert RSSCollector.normalize_identifier("http://[::1/feed.xml") is None
        long_feed = "https://example.com/feed/" + "a" * 200 + ".xml"
        norm = RSSCollector.normalize_identifier(long_feed)
        assert norm is not None and len(norm) <= 128 and norm.startswith("sha256:")
        assert "title_canon" in JOB_TABLES["parse"]
        assert "invite_code" in PRESERVED_TABLES
        assert "admin_job" in PRESERVED_TABLES


@pytest.mark.asyncio
class TestPriorityOptimizations:
    async def test_work_aliases_text_auto_synced_on_insert_and_update(self, session) -> None:
        w = Work(
            title="三体",
            norm_key="三体",
            original_title="Three-Body",
            aliases=["三体动画", "3 Body Problem"],
            media_type=MediaType.TV,
            year=2023,
        )
        session.add(w)
        await session.flush()
        assert w.aliases_text == "三体动画 3 Body Problem"

        w.aliases = ["三体剧版", "The Three-Body Problem"]
        await session.flush()
        assert w.aliases_text == "三体剧版 The Three-Body Problem"

    async def test_reconcile_counters_repairs_drifted_media_and_work(self, session) -> None:
        from funflix.services.counters import reconcile_counters

        now = utcnow()
        work = Work(
            title="计数漂移剧",
            norm_key="计数漂移剧",
            media_type=MediaType.TV,
            year=2025,
            aliases=[],
            season_count=0,
            resource_count=0,
            valid_resource_count=0,
        )
        session.add(work)
        await session.flush()

        media = Media(
            work_id=work.id,
            season=1,
            title="计数漂移剧 第1季",
            norm_key="计数漂移剧",
            media_type=MediaType.TV,
            year=2025,
            aliases=[],
            resource_count=0,
            valid_resource_count=0,
        )
        r_valid = await _make_resource(session, "rec_v1")
        r_valid.check_status = CheckStatus.VALID
        r_invalid = await _make_resource(session, "rec_i1")
        r_invalid.check_status = CheckStatus.INVALID
        session.add(media)
        await session.flush()
        for r in (r_valid, r_invalid):
            await session.execute(
                insert(media_resource).values(media_id=media.id, resource_id=r.id, created_at=now)
            )
        await session.commit()

        report = await reconcile_counters(session)
        await session.commit()
        assert report.media_drifted == 1
        assert report.media_repaired == 1
        assert report.work_drifted == 1
        assert report.work_repaired == 1

        await session.refresh(media)
        await session.refresh(work)
        assert media.resource_count == 2
        assert media.valid_resource_count == 1
        assert work.season_count == 1
        assert work.resource_count == 2
        assert work.valid_resource_count == 1

    async def test_enrich_works_populates_poster_overview_and_respects_priority(
        self, session
    ) -> None:
        from funflix.services.enrich import MetadataMatch, enrich_works

        class _StubProvider:
            def __init__(self) -> None:
                self.seen: list[str] = []

            async def lookup(self, work: Work) -> MetadataMatch | None:
                self.seen.append(work.title)
                return MetadataMatch(
                    tmdb_id=12345,
                    poster_url="https://image.tmdb.org/t/p/w500/demo.jpg",
                    overview="一部科幻电影",
                    original_title="The Wandering Earth",
                    year=2019,
                    media_type=MediaType.MOVIE,
                )

            async def aclose(self) -> None:
                return None

        hot = Work(
            title="流浪地球",
            norm_key="流浪地球",
            media_type=MediaType.UNKNOWN,
            year=0,
            aliases=[],
            resource_count=10,
            valid_resource_count=5,
        )
        cold = Work(
            title="冷门片",
            norm_key="冷门片",
            media_type=MediaType.MOVIE,
            year=2024,
            aliases=[],
            resource_count=2,
            valid_resource_count=1,
        )
        session.add_all([hot, cold])
        await session.commit()

        stub = _StubProvider()
        report = await enrich_works(session, provider=stub, limit=1, rate_per_second=0)
        await session.commit()
        assert report.scanned == 1
        assert report.updated == 1
        assert stub.seen == ["流浪地球"]

        await session.refresh(hot)
        assert hot.tmdb_id == 12345
        assert hot.poster_url == "https://image.tmdb.org/t/p/w500/demo.jpg"
        assert hot.overview == "一部科幻电影"
        assert hot.original_title == "The Wandering Earth"
        assert hot.year == 2019
        assert hot.media_type is MediaType.MOVIE

    async def test_collect_daily_trends_zero_fills_days_and_counts_activity(self, session) -> None:
        from funflix.base.enums import SourceType
        from funflix.models import LinkCheck, RawDocument
        from funflix.services.stats import collect_daily_trends

        now = utcnow()
        session.add(
            RawDocument(
                content="测试采集文本",
                content_hash="hash_trend_1",
                source_type=SourceType.MANUAL,
                collected_at=now,
            )
        )
        await _make_resource(session, "trend_r1")
        session.add(
            LinkCheck(
                provider=Provider.QUARK,
                share_id="trend_r1",
                url="https://pan.quark.cn/s/trend_r1",
                checked_at=now,
                status=CheckStatus.VALID,
                http_code=200,
                probe="stub",
            )
        )
        await session.commit()

        points = await collect_daily_trends(session, days=7)
        assert len(points) == 7
        today = points[-1]
        assert today.raw_created == 1
        assert today.resources_created == 1
        assert today.checks_total == 1
        assert today.checks_valid == 1

    async def test_query_service_fetch_work_detail_and_related(self, session) -> None:
        from funflix.services.query import fetch_related_works, fetch_work_detail

        now = utcnow()
        w1 = Work(
            title="查询主剧",
            norm_key="查询主剧",
            media_type=MediaType.TV,
            year=2025,
            aliases=[],
            resource_count=1,
            valid_resource_count=1,
        )
        w2 = Work(
            title="查询相关剧",
            norm_key="查询相关剧",
            media_type=MediaType.TV,
            year=2025,
            aliases=[],
            resource_count=2,
            valid_resource_count=2,
        )
        session.add_all([w1, w2])
        await session.flush()
        m1 = Media(
            work_id=w1.id,
            season=1,
            title="查询主剧 第1季",
            norm_key="查询主剧",
            media_type=MediaType.TV,
            year=2025,
            aliases=[],
        )
        res = await _make_resource(session, "qry_r1")
        res.check_status = CheckStatus.VALID
        session.add(m1)
        await session.flush()
        await session.execute(
            insert(media_resource).values(media_id=m1.id, resource_id=res.id, created_at=now)
        )
        await session.commit()

        fetched = await fetch_work_detail(session, w1.id)
        assert fetched is not None
        work, tags = fetched
        assert work.id == w1.id
        assert len(work.seasons) == 1
        assert len(work.seasons[0].resources) == 1
        assert tags == []

        related = await fetch_related_works(session, w1.id, limit=5)
        assert related is not None
        assert [w.title for w in related] == ["查询相关剧"]
