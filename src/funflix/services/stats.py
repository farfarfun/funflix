"""流水线统计聚合。

CLI 的 `funflix status` 与 API 的 `GET /api/v1/stats` 共用这里的一次聚合，
两边不各写一套 —— 否则加一个维度要改两处，迟早对不上。

分组结果的键统一收敛成字符串（枚举取 `.value`），而不是保留枚举成员：
JSON 序列化需要字符串键，CLI 打印也只用得到字面值。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from funflix.base.enums import CheckStatus
from funflix.models import (
    Extraction,
    LinkCheck,
    Media,
    RawDocument,
    Resource,
    Source,
    Work,
    media_resource,
)


@dataclass(slots=True)
class PipelineStats:
    """流水线各环节的记录数。字段顺序即数据流顺序。"""

    sources_total: int = 0
    sources_enabled: int = 0
    sources_failing: int = 0

    raw_total: int = 0
    raw_by_status: dict[str, int] = field(default_factory=dict)

    extraction_total: int = 0
    extraction_by_model: dict[str, int] = field(default_factory=dict)
    extraction_input_tokens: int = 0
    extraction_output_tokens: int = 0

    #: 作品数（Work 层，一部剧一条；与列表检索页口径一致）
    work_total: int = 0
    work_by_type: dict[str, int] = field(default_factory=dict)

    #: 季数（Media 层，一部剧的一季一条）
    media_total: int = 0
    media_by_type: dict[str, int] = field(default_factory=dict)

    resource_total: int = 0
    resource_by_check: dict[str, int] = field(default_factory=dict)
    resource_by_provider: dict[str, int] = field(default_factory=dict)
    #: 按网盘细分校验状态：{provider: {total/valid/unchecked/invalid/other: 数量}}
    resource_by_provider_check: dict[str, dict[str, int]] = field(default_factory=dict)
    #: 在关联表里没有任何作品指向它的资源数
    resource_orphan: int = 0
    media_resource_total: int = 0

    check_total: int = 0


def _label(key: Any) -> str:
    """枚举成员取字面值，其余原样转字符串。"""
    return str(getattr(key, "value", key))


#: resource_by_provider_check 把 8 种 check_status 折叠成 4 个展示桶，
#: 未列出的（need_password/rate_limited/unsupported/error）一律落 "other"。
_CHECK_BUCKET = {
    CheckStatus.VALID: "valid",
    CheckStatus.UNCHECKED: "unchecked",
    CheckStatus.CHECKING: "unchecked",
    CheckStatus.INVALID: "invalid",
}


async def collect_provider_stats(session: AsyncSession) -> dict[str, dict[str, int]]:
    """仅聚合各网盘的校验状态分布（单次查询），供网盘管理页轻量化读取。"""
    provider_check_rows = await session.execute(
        select(Resource.provider, Resource.check_status, func.count())
        .select_from(Resource)
        .group_by(Resource.provider, Resource.check_status)
    )
    resource_by_provider_check: dict[str, dict[str, int]] = {}
    for provider, check_status, cnt in provider_check_rows.all():
        p = _label(provider)
        bucket = _CHECK_BUCKET.get(check_status, "other")
        row = resource_by_provider_check.setdefault(
            p, {"total": 0, "valid": 0, "unchecked": 0, "invalid": 0, "other": 0}
        )
        row[bucket] += cnt
        row["total"] += cnt
    return resource_by_provider_check


async def collect_stats(session: AsyncSession) -> PipelineStats:
    """把整条流水线的计数聚合成一个对象。

    总数**从分组结果求和得来**，不再为每张表单独跑一次 `COUNT(*)`。
    分组列（parse_status / model / media_type / check_status / provider）
    全部是 NOT NULL，所以求和与 `COUNT(*)` 逐字相等 —— 这一点是前提，
    哪天某个分组列变成可空，就得把对应的总数改回独立 COUNT，
    否则 NULL 那一组不进分组结果，总数会少算。

    `resource_by_check`、`resource_by_provider` 和 `resource_by_provider_check`
    全部由同一次 `GROUP BY provider, check_status` 一次扫描汇总得出，
    避免对数百万行 `resource` 表做多次全表扫描。
    """

    async def count(model: Any, *conditions: Any) -> int:
        """对 `model` 执行一次 `COUNT(*)`，`conditions` 作为 WHERE 子句附加。"""
        stmt = select(func.count()).select_from(model)
        if conditions:
            stmt = stmt.where(*conditions)
        return await session.scalar(stmt) or 0

    async def group(model: Any, column: Any) -> dict[str, int]:
        """按 `column` 对 `model` 分组计数，返回 {字段字面值: 数量}。"""
        rows = await session.execute(
            select(column, func.count()).select_from(model).group_by(column)
        )
        return {_label(key): value for key, value in rows.all()}

    # 采集源的三个计数合成一次扫描
    source_row = (
        await session.execute(
            select(
                func.count(),
                func.sum(case((Source.enabled, 1), else_=0)),
                func.sum(case((Source.consecutive_failures > 0, 1), else_=0)),
            ).select_from(Source)
        )
    ).one()

    raw_by_status = await group(RawDocument, RawDocument.parse_status)
    # 抽取按模型分组时顺带汇总 token 消耗，零额外查询开销
    extraction_rows = await session.execute(
        select(
            Extraction.model,
            func.count(),
            func.coalesce(func.sum(Extraction.input_tokens), 0),
            func.coalesce(func.sum(Extraction.output_tokens), 0),
        )
        .select_from(Extraction)
        .group_by(Extraction.model)
    )
    extraction_by_model: dict[str, int] = {}
    extraction_input_tokens = 0
    extraction_output_tokens = 0
    for model_name, cnt, in_tok, out_tok in extraction_rows.all():
        extraction_by_model[_label(model_name)] = int(cnt)
        extraction_input_tokens += int(in_tok or 0)
        extraction_output_tokens += int(out_tok or 0)
    work_by_type = await group(Work, Work.media_type)
    media_by_type = await group(Media, Media.media_type)

    provider_check_rows = await session.execute(
        select(Resource.provider, Resource.check_status, func.count())
        .select_from(Resource)
        .group_by(Resource.provider, Resource.check_status)
    )
    resource_by_check: dict[str, int] = {}
    resource_by_provider: dict[str, int] = {}
    resource_by_provider_check: dict[str, dict[str, int]] = {}
    for provider, check_status, cnt in provider_check_rows.all():
        p = _label(provider)
        c = _label(check_status)
        bucket = _CHECK_BUCKET.get(check_status, "other")
        row = resource_by_provider_check.setdefault(
            p, {"total": 0, "valid": 0, "unchecked": 0, "invalid": 0, "other": 0}
        )
        row[bucket] += cnt
        row["total"] += cnt
        resource_by_provider[p] = resource_by_provider.get(p, 0) + cnt
        resource_by_check[c] = resource_by_check.get(c, 0) + cnt

    return PipelineStats(
        sources_total=source_row[0] or 0,
        sources_enabled=int(source_row[1] or 0),
        sources_failing=int(source_row[2] or 0),
        raw_total=sum(raw_by_status.values()),
        raw_by_status=raw_by_status,
        extraction_total=sum(extraction_by_model.values()),
        extraction_by_model=extraction_by_model,
        extraction_input_tokens=extraction_input_tokens,
        extraction_output_tokens=extraction_output_tokens,
        work_total=sum(work_by_type.values()),
        work_by_type=work_by_type,
        media_total=sum(media_by_type.values()),
        media_by_type=media_by_type,
        resource_total=sum(resource_by_check.values()),
        resource_by_check=resource_by_check,
        resource_by_provider=resource_by_provider,
        resource_by_provider_check=resource_by_provider_check,
        resource_orphan=await count(
            Resource,
            ~select(media_resource.c.resource_id)
            .where(media_resource.c.resource_id == Resource.id)
            .exists(),
        ),
        media_resource_total=await count(media_resource),
        check_total=await count(LinkCheck),
    )
