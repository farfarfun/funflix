"""面向展示层的作品/标签聚合查询。

把原本散落在 `funflix-api` 路由里的多表窗口函数查询与关联拼装下沉到核心库，
让 HTTP 层保持薄适配（鉴权、入参校验、序列化），同时 CLI/测试也能直接复用。
"""

from __future__ import annotations

import uuid

from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload
from sqlalchemy.orm.attributes import set_committed_value

from funflix.base.enums import CheckStatus
from funflix.models import Media, Resource, Tag, Work, media_resource, media_tag

#: 作品详情页每季默认返回的最大资源条数。
DEFAULT_MAX_SEASON_RESOURCES = 50


async def fetch_popular_tags(session: AsyncSession, *, limit: int = 100) -> list[Tag]:
    """按关联季数降序返回热门标签。"""
    return list(
        await session.scalars(
            select(Tag)
            .where(Tag.media_count > 0)
            .order_by(Tag.media_count.desc(), Tag.name)
            .limit(max(1, limit))
        )
    )


async def fetch_work_detail(
    session: AsyncSession,
    work_id: uuid.UUID,
    *,
    max_season_resources: int = DEFAULT_MAX_SEASON_RESOURCES,
) -> tuple[Work, list[Tag]] | None:
    """加载作品、各季及每季 Top-N 资源（有效优先）与跨季并集标签。

    使用单条窗口函数 SQL 一次性拉回所有季的 Top-N 资源，避免多季作品的 N+1 往返；
    回填 `season.resources` 时使用 `set_committed_value`，避免截断展示被 ORM 当成删除关联。
    """
    work = await session.scalar(
        select(Work).where(Work.id == work_id).options(selectinload(Work.seasons))
    )
    if work is None:
        return None

    season_ids = [s.id for s in work.seasons]
    resources_by_season: dict[uuid.UUID, list[Resource]] = {sid: [] for sid in season_ids}
    if season_ids:
        ranked = (
            select(
                media_resource.c.media_id.label("media_id"),
                Resource.id.label("resource_id"),
                func.row_number()
                .over(
                    partition_by=media_resource.c.media_id,
                    order_by=(
                        case((Resource.check_status == CheckStatus.VALID, 0), else_=1),
                        Resource.id.desc(),
                    ),
                )
                .label("rn"),
            )
            .select_from(media_resource)
            .join(Resource, Resource.id == media_resource.c.resource_id)
            .where(media_resource.c.media_id.in_(season_ids))
            .subquery()
        )
        rows = (
            await session.execute(
                select(ranked.c.media_id, Resource)
                .join(Resource, Resource.id == ranked.c.resource_id)
                .where(ranked.c.rn <= max_season_resources)
                .order_by(ranked.c.media_id, ranked.c.rn)
            )
        ).all()
        for media_id, resource in rows:
            resources_by_season[media_id].append(resource)

    for season in work.seasons:
        set_committed_value(season, "resources", resources_by_season[season.id])

    tags: list[Tag] = []
    if season_ids:
        tags = list(
            await session.scalars(
                select(Tag)
                .join(media_tag, media_tag.c.tag_id == Tag.id)
                .where(media_tag.c.media_id.in_(season_ids))
                .distinct()
                .order_by(Tag.kind, Tag.name)
            )
        )
    return work, tags


async def fetch_related_works(
    session: AsyncSession,
    work_id: uuid.UUID,
    *,
    limit: int = 20,
) -> list[Work] | None:
    """推荐相关非空作品：优先按重合标签数排序，不足时按同类型热门作品补齐。

    作品不存在时返回 None。
    """
    work = await session.get(Work, work_id)
    if work is None:
        return None

    tag_ids = list(
        await session.scalars(
            select(media_tag.c.tag_id)
            .join(Media, Media.id == media_tag.c.media_id)
            .where(Media.work_id == work_id)
            .distinct()
        )
    )

    max_related = max(1, limit)
    picked: list[Work] = []
    seen_ids: set[uuid.UUID] = {work_id}

    if tag_ids:
        overlap = func.count(func.distinct(media_tag.c.tag_id))
        by_tags = list(
            await session.scalars(
                select(Work)
                .join(Media, Media.work_id == Work.id)
                .join(media_tag, media_tag.c.media_id == Media.id)
                .where(
                    Work.id != work_id,
                    Work.media_type == work.media_type,
                    Work.resource_count > 0,
                    media_tag.c.tag_id.in_(tag_ids),
                )
                .group_by(Work.id)
                .order_by(overlap.desc(), Work.valid_resource_count.desc(), Work.id.desc())
                .limit(max_related)
            )
        )
        for item in by_tags:
            picked.append(item)
            seen_ids.add(item.id)

    if len(picked) < max_related:
        remaining = max_related - len(picked)
        fallback = list(
            await session.scalars(
                select(Work)
                .where(
                    Work.id.notin_(seen_ids),
                    Work.media_type == work.media_type,
                    Work.resource_count > 0,
                )
                .order_by(
                    Work.valid_resource_count.desc(),
                    Work.resource_count.desc(),
                    Work.id.desc(),
                )
                .limit(remaining)
            )
        )
        picked.extend(fallback)

    return picked
