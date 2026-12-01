"""作品外部元数据富化（TMDB 海报 / 简介 / 原名 / 年份回填）。

优先处理有效资源数最多、尚未富化的热门影视作品，提升前端卡片与详情页的视觉呈现。
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any, Protocol

import httpx
from farlog import getLogger
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from funflix.base.config import Settings, get_settings
from funflix.base.enums import MediaType
from funflix.models import Work
from funflix.models.media import UNKNOWN_YEAR
from funflix.services.search import VIDEO_MEDIA_TYPES
from funflix.services.text.normalize import norm_key

logger = getLogger("funflix")


@dataclass(slots=True)
class MetadataMatch:
    """外部元数据搜索命中的规范化结果。"""

    tmdb_id: int
    poster_url: str | None = None
    overview: str | None = None
    original_title: str | None = None
    year: int | None = None
    media_type: MediaType | None = None


@dataclass(slots=True)
class EnrichReport:
    """单次元数据富化统计。"""

    scanned: int = 0
    matched: int = 0
    updated: int = 0
    missed: int = 0
    errors: int = 0


class MetadataProvider(Protocol):
    """外部元数据提供方协议，便于单测注入 stub。"""

    async def lookup(self, work: Work) -> MetadataMatch | None: ...

    async def aclose(self) -> None: ...


def _extract_year(date_str: Any) -> int | None:
    if not isinstance(date_str, str) or len(date_str) < 4:
        return None
    head = date_str[:4]
    if head.isdigit():
        year = int(head)
        if 1888 <= year <= 2100:
            return year
    return None


def _score_candidate(work: Work, item: dict[str, Any]) -> tuple[int, float]:
    """给 TMDB 候选条目打分：精确标题与年份匹配优先，其次看是否有海报与热度。"""
    target_key = norm_key(work.title) or work.norm_key
    cand_titles = [
        item.get("title"),
        item.get("name"),
        item.get("original_title"),
        item.get("original_name"),
    ]
    cand_keys = {norm_key(t) for t in cand_titles if isinstance(t, str) and t.strip()}

    score = 0
    if target_key and target_key in cand_keys:
        score += 100
    elif work.original_title and norm_key(work.original_title) in cand_keys:
        score += 90
    elif target_key and any(target_key in ck or ck in target_key for ck in cand_keys if ck):
        score += 40

    cand_year = _extract_year(item.get("release_date") or item.get("first_air_date"))
    if work.year != UNKNOWN_YEAR and cand_year is not None:
        diff = abs(work.year - cand_year)
        if diff == 0:
            score += 50
        elif diff == 1:
            score += 20
        elif diff >= 4:
            score -= 30

    if item.get("poster_path"):
        score += 15
    if item.get("overview"):
        score += 5

    popularity = float(item.get("popularity") or 0.0)
    return score, popularity


class TmdbClient:
    """轻量 TMDB v3/v4 HTTP 客户端。"""

    def __init__(
        self,
        api_key: str,
        *,
        api_base: str = "https://api.themoviedb.org/3",
        image_base: str = "https://image.tmdb.org/t/p/w500",
        language: str = "zh-CN",
        timeout: float = 15.0,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._api_key = api_key.strip()
        self._api_base = api_base.rstrip("/")
        self._image_base = image_base.rstrip("/")
        self._language = language
        self._owns_client = client is None
        headers: dict[str, str] = {"Accept": "application/json"}
        # v4 Read Access Token 是 JWT（含两段点号），走 Authorization Bearer；v3 key 走 query param
        self._use_bearer = self._api_key.count(".") >= 2
        if self._use_bearer:
            headers["Authorization"] = f"Bearer {self._api_key}"
        self._client = client or httpx.AsyncClient(timeout=timeout, headers=headers)

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    def _endpoint_for(self, media_type: MediaType) -> tuple[str, MediaType | None]:
        if media_type is MediaType.MOVIE:
            return "/search/movie", MediaType.MOVIE
        if media_type in (MediaType.TV, MediaType.ANIME, MediaType.VARIETY, MediaType.DOCUMENTARY):
            return "/search/tv", None
        return "/search/multi", None

    async def lookup(self, work: Work) -> MetadataMatch | None:
        endpoint, forced_type = self._endpoint_for(work.media_type)
        params: dict[str, Any] = {
            "query": work.title,
            "language": self._language,
            "include_adult": "false",
        }
        if not self._use_bearer:
            params["api_key"] = self._api_key
        if work.year != UNKNOWN_YEAR:
            if endpoint == "/search/movie":
                params["year"] = work.year
            elif endpoint == "/search/tv":
                params["first_air_date_year"] = work.year

        resp = await self._client.get(f"{self._api_base}{endpoint}", params=params)
        resp.raise_for_status()
        payload = resp.json()
        raw_results = payload.get("results") or []
        candidates = [
            item
            for item in raw_results
            if isinstance(item, dict)
            and item.get("id")
            and item.get("media_type") not in ("person",)
        ]
        if not candidates:
            return None

        best = max(candidates, key=lambda item: _score_candidate(work, item))
        best_score, _ = _score_candidate(work, best)
        if best_score < 40:
            return None

        poster_path = best.get("poster_path")
        poster_url = (
            f"{self._image_base}/{poster_path.lstrip('/')}"
            if isinstance(poster_path, str) and poster_path.strip()
            else None
        )
        overview = best.get("overview")
        overview_clean = (
            overview.strip() if isinstance(overview, str) and overview.strip() else None
        )
        orig = best.get("original_title") or best.get("original_name")
        orig_clean = orig.strip() if isinstance(orig, str) and orig.strip() else None
        year = _extract_year(best.get("release_date") or best.get("first_air_date"))

        inferred_type = forced_type
        if inferred_type is None:
            mt = best.get("media_type")
            if mt == "movie":
                inferred_type = MediaType.MOVIE
            elif mt == "tv":
                inferred_type = MediaType.TV

        return MetadataMatch(
            tmdb_id=int(best["id"]),
            poster_url=poster_url,
            overview=overview_clean,
            original_title=orig_clean,
            year=year,
            media_type=inferred_type,
        )


async def enrich_works(
    session: AsyncSession,
    *,
    provider: MetadataProvider | None = None,
    settings: Settings | None = None,
    limit: int = 50,
    valid_only: bool = True,
    rate_per_second: float = 3.0,
) -> EnrichReport:
    """按热度优先为尚未富化的影视作品补齐 TMDB 海报与简介。"""
    cfg = settings or get_settings()
    owns_provider = provider is None
    if provider is None:
        if not cfg.tmdb_api_key:
            raise ValueError(
                "未配置 TMDB API Key（FUNFLIX_TMDB_API_KEY 或 funsecret funflix/tmdb/api_key）"
            )
        provider = TmdbClient(
            cfg.tmdb_api_key,
            api_base=cfg.tmdb_api_base,
            image_base=cfg.tmdb_image_base,
            language=cfg.tmdb_language,
        )

    stmt = (
        select(Work)
        .where(
            Work.tmdb_id.is_(None),
            Work.poster_url.is_(None),
            Work.media_type.in_(sorted(VIDEO_MEDIA_TYPES)),
            Work.valid_resource_count > 0 if valid_only else Work.resource_count > 0,
        )
        .order_by(Work.valid_resource_count.desc(), Work.resource_count.desc(), Work.id.desc())
        .limit(max(1, limit))
    )
    works = list(await session.scalars(stmt))
    report = EnrichReport(scanned=len(works))
    delay = (1.0 / rate_per_second) if rate_per_second > 0 else 0.0

    try:
        for idx, work in enumerate(works):
            if idx > 0 and delay > 0:
                await asyncio.sleep(delay)
            try:
                match = await provider.lookup(work)
            except Exception as exc:
                logger.warning("富化作品失败 id=%s title=%r err=%s", work.id, work.title, exc)
                report.errors += 1
                continue

            if match is None:
                report.missed += 1
                continue

            report.matched += 1
            changed = False
            if work.tmdb_id is None:
                work.tmdb_id = match.tmdb_id
                changed = True
            if not work.poster_url and match.poster_url:
                work.poster_url = match.poster_url
                changed = True
            if not work.overview and match.overview:
                work.overview = match.overview
                changed = True
            if (
                not work.original_title
                and match.original_title
                and match.original_title != work.title
            ):
                work.original_title = match.original_title
                changed = True
            if work.year == UNKNOWN_YEAR and match.year is not None:
                work.year = match.year
                changed = True
            if work.media_type is MediaType.UNKNOWN and match.media_type is not None:
                work.media_type = match.media_type
                changed = True

            if changed:
                report.updated += 1

        if report.updated > 0:
            await session.flush()
    finally:
        if owns_provider:
            await provider.aclose()

    return report
