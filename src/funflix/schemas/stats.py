"""流水线统计出参。字段与 `services.stats.PipelineStats` 一一对应。"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field


class PipelineStatsOut(BaseModel):
    """整条流水线各环节的记录数快照，字段与 `services.stats.PipelineStats` 一一对应。

    `*_by_*` 都是分组计数（键是枚举值字符串），供 `funflix status` 与运维页展示。
    """

    model_config = ConfigDict(from_attributes=True)

    sources_total: int
    sources_enabled: int
    sources_failing: int = Field(description="连续失败次数 > 0 的采集源")

    raw_total: int
    raw_by_status: dict[str, int]

    extraction_total: int
    extraction_by_model: dict[str, int]
    extraction_input_tokens: int = 0
    extraction_output_tokens: int = 0

    work_total: int = 0
    work_by_type: dict[str, int] = Field(default_factory=dict)

    media_total: int
    media_by_type: dict[str, int]

    resource_total: int
    resource_by_check: dict[str, int]
    resource_by_provider: dict[str, int]
    resource_by_provider_check: dict[str, dict[str, int]]
    resource_orphan: int = Field(description="没有关联到任何作品的资源")
    media_resource_total: int

    check_total: int


class DailyTrendPointOut(BaseModel):
    """单日流水线趋势数据点。"""

    model_config = ConfigDict(from_attributes=True)

    date: str
    raw_created: int = 0
    resources_created: int = 0
    checks_total: int = 0
    checks_valid: int = 0
