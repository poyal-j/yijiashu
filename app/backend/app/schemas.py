"""请求体 Pydantic 模型。响应由服务层按契约构造为 dict。"""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


class LoginRequest(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=128)


class ChangePasswordRequest(BaseModel):
    current_password: str = Field(min_length=1, max_length=128)
    new_password: str = Field(min_length=8, max_length=128)


class MemberCreateRequest(BaseModel):
    username: str = Field(min_length=2, max_length=64, pattern=r"^[A-Za-z0-9_.-]+$")
    display_name: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=8, max_length=128)


class MemberUpdateRequest(BaseModel):
    display_name: str | None = Field(default=None, min_length=1, max_length=64)
    active: bool | None = None
    password: str | None = Field(default=None, min_length=8, max_length=128)


class ScanSessionCreate(BaseModel):
    mode: Literal["continuous", "add", "p0"]
    target_level_code: str | None = Field(default=None, max_length=8)
    p0_batch_id: int | None = None
    device_id: str | None = Field(default=None, max_length=64)


class ScanEntryCreate(BaseModel):
    session_id: int
    client_uuid: str = Field(min_length=8, max_length=64)
    raw_barcode: str = Field(min_length=1, max_length=128)
    p0_sample_type: str | None = Field(default=None, max_length=48)


class CopyCreate(BaseModel):
    client_uuid: str = Field(min_length=8, max_length=64)
    shelf_level_code: str = Field(min_length=3, max_length=8)
    volume_label: str | None = Field(default=None, max_length=64)
    scan_session_id: int | None = None


class AuthorInput(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    role: str | None = Field(default=None, max_length=16)


class TocInput(BaseModel):
    level: int = Field(default=1, ge=1, le=4)
    title: str = Field(min_length=1, max_length=120)


class EditionDeleteRequest(BaseModel):
    """彻底删除确认：必须输入固定确认词「删除」，防止误触。"""

    confirm: str = Field(min_length=1, max_length=16)


class VolumeCreateRequest(BaseModel):
    """新增分册（同一 ISBN 的独立书目；同套分组）。"""

    volume_label: str = Field(min_length=1, max_length=64)
    volume_index: int | None = Field(default=None, ge=1, le=99)
    volume_total: int | None = Field(default=None, ge=1, le=99)
    shelf_level_code: str = Field(min_length=3, max_length=8)


class CopySplitRequest(BaseModel):
    """把现有复本拆为独立分册；source_volume_* 显式传 null 可清空源书目字段。"""

    volume_label: str = Field(min_length=1, max_length=64)
    volume_index: int | None = Field(default=None, ge=1, le=99)
    volume_total: int | None = Field(default=None, ge=1, le=99)
    source_volume_label: str | None = Field(default=None, max_length=64)
    source_volume_index: int | None = Field(default=None, ge=1, le=99)
    source_volume_total: int | None = Field(default=None, ge=1, le=99)


class EditionPatch(BaseModel):
    model_config = ConfigDict(extra="ignore")

    version: int | None = None
    title: str | None = Field(default=None, max_length=500)
    subtitle: str | None = Field(default=None, max_length=500)
    original_title: str | None = Field(default=None, max_length=500)
    edition_statement: str | None = Field(default=None, max_length=120)
    authors: list[AuthorInput] | None = None
    publisher: str | None = Field(default=None, max_length=200)
    publish_date: str | None = Field(default=None, max_length=32)
    binding: str | None = Field(default=None, max_length=64)
    # pages / price 在 AI 输出与人工输入中可能是数字或字符串；统一按字符串保存与返回。
    pages: str | int | None = Field(default=None)
    price: str | int | float | None = Field(default=None)
    language: str | None = Field(default=None, max_length=32)
    set_name: str | None = Field(default=None, max_length=200)
    volume_label: str | None = Field(default=None, max_length=64)
    volume_index: int | None = None
    volume_total: int | None = None
    description: str | None = Field(default=None, max_length=20000)
    author_bio: str | None = Field(default=None, max_length=12000)
    toc: list[TocInput] | None = None
    category_l1: str | None = Field(default=None, max_length=64)
    category_l2: str | None = Field(default=None, max_length=64)
    tags: list[str] | None = None

    @field_validator("pages", "price", mode="before")
    @classmethod
    def _scalar_to_text(cls, v):
        if isinstance(v, bool):
            return str(v)
        if isinstance(v, (int, float)):
            return str(v)
        return v

    @field_validator("tags")
    @classmethod
    def _clean_tags(cls, v: list[str] | None) -> list[str] | None:
        if v is None:
            return None
        out = []
        for x in v:
            s = str(x).strip().lstrip("#＃").strip()
            if s and s not in out and len(s) <= 20:
                out.append(s)
        return out[:8]


class ManualEditionCreate(BaseModel):
    """无 ISBN 图书手动入库：用户填写书目信息并直接追加到指定架层。"""

    model_config = ConfigDict(extra="ignore")

    title: str = Field(min_length=1, max_length=500)
    subtitle: str | None = Field(default=None, max_length=500)
    original_title: str | None = Field(default=None, max_length=500)
    edition_statement: str | None = Field(default=None, max_length=120)
    authors: list[AuthorInput] = Field(default_factory=list)
    publisher: str | None = Field(default=None, max_length=200)
    publish_date: str | None = Field(default=None, max_length=32)
    binding: str | None = Field(default=None, max_length=64)
    pages: str | int | None = None
    price: str | int | float | None = None
    language: str | None = Field(default="zh-CN", max_length=32)
    description: str | None = Field(default=None, max_length=20000)
    author_bio: str | None = Field(default=None, max_length=12000)
    toc: list[TocInput] = Field(default_factory=list)
    category_l1: str | None = Field(default=None, max_length=64)
    category_l2: str | None = Field(default=None, max_length=64)
    tags: list[str] = Field(default_factory=list)
    # 留空/None = 暂不入架（保存为“未收藏”书目，不创建在架实体册）
    shelf_level_code: str | None = Field(default=None, max_length=8)
    client_uuid: str | None = Field(default=None, min_length=8, max_length=64)

    @field_validator("title")
    @classmethod
    def _clean_title(cls, v: str) -> str:
        s = (v or "").strip()
        if not s:
            raise ValueError("书名不能为空")
        return s

    @field_validator("shelf_level_code")
    @classmethod
    def _clean_level(cls, v: str | None) -> str | None:
        s = (v or "").strip().upper()
        return s or None

    @field_validator("pages", "price", mode="before")
    @classmethod
    def _manual_scalar_to_text(cls, v):
        if isinstance(v, bool):
            return str(v)
        if isinstance(v, (int, float)):
            return str(v)
        return v

    @field_validator("tags")
    @classmethod
    def _manual_clean_tags(cls, v: list[str]) -> list[str]:
        out = []
        for x in v or []:
            s = str(x).strip().lstrip("#＃").strip()
            if s and s not in out and len(s) <= 20:
                out.append(s)
        return out[:8]


class KeyToggleRequest(BaseModel):
    key_flag: bool


class P0BatchCreate(BaseModel):
    name: str = Field(min_length=1, max_length=200)


class P0SampleCreate(BaseModel):
    isbn: str = Field(min_length=1, max_length=64)
    sample_type: str = Field(min_length=1, max_length=48)
    raw_barcode: str | None = Field(default=None, max_length=128)


class P0SamplePatch(BaseModel):
    correct_version: bool | None = None
    intervention_required: bool | None = None
    verification_note: str | None = Field(default=None, max_length=2000)
    expected_title: str | None = Field(default=None, max_length=500)
    expected_author: str | None = Field(default=None, max_length=300)
    expected_publisher: str | None = Field(default=None, max_length=200)
    expected_edition: str | None = Field(default=None, max_length=120)
    expected_publish_date: str | None = Field(default=None, max_length=32)
    cover_obtained: bool | None = None
    toc_obtained: bool | None = None
    sources_ok: bool | None = None


class AISettingsPatch(BaseModel):
    monthly_budget_cny: float | None = Field(default=None, ge=0, le=100000)
    first_build_budget_cny: float | None = Field(default=None, ge=0, le=100000)
    lookup_mode: Literal["search_api", "web_tools"] | None = None
    # V1.1 月度调研自动生成设置（北京时间）
    research_enabled: bool | None = None
    research_day: int | None = Field(default=None, ge=1, le=28)
    research_hour: int | None = Field(default=None, ge=0, le=23)
    research_focuses: list[str] | None = Field(default=None, max_length=12)
    # 自动月报失败重试：含首次共 max_attempts 次；连续失败达到上限后发邮件通知
    research_max_attempts: int | None = Field(default=None, ge=1, le=5)
    research_retry_delay_minutes: int | None = Field(default=None, ge=1, le=1440)
    # 图书管理工具独立 DeepSeek API Key：
    # - 省略或 null：不修改当前配置；
    # - 非空字符串：保存为界面配置（优先级高于专用环境变量）；
    # - 空字符串：清除界面配置，回退到 YIJIASHU_DEEPSEEK_API_KEY（如也未设置则为未配置）。
    api_key: str | None = Field(default=None, max_length=512, description="图书工具独立 DeepSeek API Key（仅服务端保存，接口只返回脱敏）")


# ===========================================================================
# V1.1 发现 / 月度调研 / 想买清单 / 重点候选
# ===========================================================================


class ResearchReportGenerateRequest(BaseModel):
    """手动生成月报。confirm=true 表示已知晓会产生 AI 费用（使用月度预算）。"""

    confirm: bool = False


class RecommendationFeedbackRequest(BaseModel):
    decision: Literal["want", "ignore"]


class WishlistCreateRequest(BaseModel):
    title: str = Field(min_length=1, max_length=300)
    authors: list[str] = Field(default_factory=list, max_length=12)
    publisher: str | None = Field(default=None, max_length=200)
    isbn13: str | None = Field(default=None, max_length=32)
    source_url: str | None = Field(default=None, max_length=500)
    note: str | None = Field(default=None, max_length=1000)


class WishlistUpdateRequest(BaseModel):
    status: Literal["wanted", "purchased"] | None = None
    note: str | None = Field(default=None, max_length=1000)


class WishlistConvertRequest(BaseModel):
    """已购想买条目转馆藏：可选目标架层；留空=暂不入架（未收藏）。"""

    shelf_level_code: str | None = Field(default=None, max_length=8)


class KeyCandidateDecisionRequest(BaseModel):
    decision: Literal["key", "dismiss"]
