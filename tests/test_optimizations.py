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
