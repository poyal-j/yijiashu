"""SQLAlchemy 2.0 数据模型。

首期聚焦：账号/书架/书目/实体册/扫码/异步查询/P0 验证/AI 用量/审计/设置。
与产品设计方案 8.3 的建议模型一致，并按首期需要补充 P0 与审计字段。
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .constants import (
    COPY_UNCOLLECTED,
    DEFAULT_EBOOK_STATUS,
    INFO_QUERYING,
    JOB_QUEUED,
    P0_SAMPLE_TYPE_MAP,
)
from .db import Base, UTCDateTime, utcnow


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    username: Mapped[str] = mapped_column(String(64), unique=True, nullable=False, index=True)
    display_name: Mapped[str] = mapped_column(String(64), nullable=False)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default=text("1"))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False, default=utcnow, onupdate=utcnow)

    sessions: Mapped[list["AuthSession"]] = relationship(back_populates="user", cascade="all, delete-orphan")


class AuthSession(Base):
    __tablename__ = "auth_sessions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    token_hash: Mapped[str] = mapped_column(String(128), unique=True, nullable=False, index=True)
    expires_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False, default=utcnow)
    ip: Mapped[str | None] = mapped_column(String(64), nullable=True)
    user_agent: Mapped[str | None] = mapped_column(String(255), nullable=True)

    user: Mapped[User] = relationship(back_populates="sessions")


class Shelf(Base):
    __tablename__ = "shelves"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    code: Mapped[str] = mapped_column(String(8), unique=True, nullable=False)
    name: Mapped[str] = mapped_column(String(64), nullable=False)
    sort_order: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False, default=utcnow)

    levels: Mapped[list["ShelfLevel"]] = relationship(
        back_populates="shelf", order_by="ShelfLevel.level_no", cascade="all, delete-orphan"
    )


class ShelfLevel(Base):
    __tablename__ = "shelf_levels"
    __table_args__ = (UniqueConstraint("shelf_id", "level_no", name="uq_shelf_levels_shelf_level"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    shelf_id: Mapped[int] = mapped_column(ForeignKey("shelves.id", ondelete="CASCADE"), nullable=False, index=True)
    level_no: Mapped[int] = mapped_column(Integer, nullable=False)
    code: Mapped[str] = mapped_column(String(8), unique=True, nullable=False, index=True)
    photo_path: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False, default=utcnow)

    shelf: Mapped[Shelf] = relationship(back_populates="levels")


class Category(Base):
    __tablename__ = "categories"
    __table_args__ = (UniqueConstraint("parent_id", "name", name="uq_categories_parent_name"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    parent_id: Mapped[int | None] = mapped_column(
        ForeignKey("categories.id", ondelete="CASCADE"), nullable=True, index=True
    )
    name: Mapped[str] = mapped_column(String(64), nullable=False)
    sort_order: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False, default=utcnow)

    parent: Mapped["Category | None"] = relationship(remote_side="Category.id", back_populates="children")
    children: Mapped[list["Category"]] = relationship(back_populates="parent", order_by="Category.sort_order")


class Tag(Base):
    __tablename__ = "tags"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(64), unique=True, nullable=False, index=True)
    confirmed: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default=text("1"))
    source: Mapped[str] = mapped_column(String(16), nullable=False, default="seed", server_default="seed")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False, default=utcnow)


class BookSet(Base):
    __tablename__ = "sets"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(200), nullable=False, index=True)
    total_volumes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False, default=utcnow)


class Contributor(Base):
    __tablename__ = "contributors"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    normalized_name: Mapped[str] = mapped_column(String(120), nullable=False, index=True)
    followed: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False, default=utcnow)


class EditionContributor(Base):
    __tablename__ = "edition_contributors"
    __table_args__ = (UniqueConstraint("edition_id", "contributor_id", "role", name="uq_edition_contributor_role"),)

    edition_id: Mapped[int] = mapped_column(ForeignKey("editions.id", ondelete="CASCADE"), primary_key=True)
    contributor_id: Mapped[int] = mapped_column(ForeignKey("contributors.id", ondelete="CASCADE"), primary_key=True)
    role: Mapped[str] = mapped_column(String(32), nullable=False, default="作者", server_default="作者", primary_key=True)
    sort_order: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    edition: Mapped["Edition"] = relationship(back_populates="contributor_links")
    contributor: Mapped[Contributor] = relationship()


class EditionTag(Base):
    __tablename__ = "edition_tags"

    edition_id: Mapped[int] = mapped_column(ForeignKey("editions.id", ondelete="CASCADE"), primary_key=True)
    tag_id: Mapped[int] = mapped_column(ForeignKey("tags.id", ondelete="CASCADE"), primary_key=True)

    tag: Mapped[Tag] = relationship()


class Edition(Base):
    __tablename__ = "editions"
    __table_args__ = (
        Index("ix_editions_isbn13", "isbn13"),
        Index("ix_editions_info_status", "info_status"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    # ISBN 不设全局唯一：同 ISBN 可有分册/不同版本；原始值永久保留，AI 不可修改
    isbn13: Mapped[str | None] = mapped_column(String(13), nullable=True)
    isbn10: Mapped[str | None] = mapped_column(String(10), nullable=True)
    raw_isbn: Mapped[str | None] = mapped_column(String(64), nullable=True)

    title: Mapped[str | None] = mapped_column(String(500), nullable=True)
    subtitle: Mapped[str | None] = mapped_column(String(500), nullable=True)
    original_title: Mapped[str | None] = mapped_column(String(500), nullable=True)
    edition_statement: Mapped[str | None] = mapped_column(String(120), nullable=True)
    publisher: Mapped[str | None] = mapped_column(String(200), nullable=True)
    publish_date: Mapped[str | None] = mapped_column(String(32), nullable=True)
    binding: Mapped[str | None] = mapped_column(String(64), nullable=True)
    pages: Mapped[str | None] = mapped_column(String(32), nullable=True)
    price: Mapped[str | None] = mapped_column(String(32), nullable=True)
    language: Mapped[str | None] = mapped_column(String(32), nullable=True, default="zh-CN")

    set_id: Mapped[int | None] = mapped_column(ForeignKey("sets.id", ondelete="SET NULL"), nullable=True)
    volume_label: Mapped[str | None] = mapped_column(String(64), nullable=True)
    volume_index: Mapped[int | None] = mapped_column(Integer, nullable=True)
    volume_total: Mapped[int | None] = mapped_column(Integer, nullable=True)

    cover_path: Mapped[str | None] = mapped_column(String(255), nullable=True)
    cover_source_url: Mapped[str | None] = mapped_column(String(1000), nullable=True)

    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    author_bio: Mapped[str | None] = mapped_column(Text, nullable=True)
    toc_json: Mapped[list[dict] | None] = mapped_column(JSON, nullable=True)
    ai_summary: Mapped[str | None] = mapped_column(Text, nullable=True)

    category_id: Mapped[int | None] = mapped_column(ForeignKey("categories.id", ondelete="SET NULL"), nullable=True)

    info_status: Mapped[str] = mapped_column(String(24), nullable=False, default=INFO_QUERYING)
    ebook_status: Mapped[str] = mapped_column(String(24), nullable=False, default=DEFAULT_EBOOK_STATUS)
    key_flag: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("0"))
    key_source: Mapped[str | None] = mapped_column(String(24), nullable=True)

    missing_fields_json: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)
    conflicts_json: Mapped[list[dict]] = mapped_column(JSON, nullable=False, default=list)
    candidates_json: Mapped[list[dict]] = mapped_column(JSON, nullable=False, default=list)
    sources_json: Mapped[list[dict]] = mapped_column(JSON, nullable=False, default=list)
    search_evidence_json: Mapped[list[dict]] = mapped_column(JSON, nullable=False, default=list)
    manual_fields_json: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)
    classification_json: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)

    auto_filled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("0"))
    last_fetched_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False, default=utcnow, onupdate=utcnow)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    deleted_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)

    category: Mapped[Category | None] = relationship()
    book_set: Mapped[BookSet | None] = relationship()
    contributor_links: Mapped[list[EditionContributor]] = relationship(
        back_populates="edition", cascade="all, delete-orphan", order_by="EditionContributor.sort_order"
    )
    tag_links: Mapped[list[EditionTag]] = relationship(cascade="all, delete-orphan")
    copies: Mapped[list["Copy"]] = relationship(
        back_populates="edition", cascade="all, delete-orphan", order_by="Copy.id"
    )
    ebooks: Mapped[list["EbookFile"]] = relationship(
        back_populates="edition", cascade="all, delete-orphan", order_by="EbookFile.id"
    )
    lookup_results: Mapped[list["LookupResult"]] = relationship(
        back_populates="edition", cascade="all, delete-orphan", order_by="LookupResult.id"
    )
    p0_samples: Mapped[list["P0Sample"]] = relationship(back_populates="edition")


class Copy(Base):
    __tablename__ = "copies"
    __table_args__ = (
        Index("ix_copies_status_level_order", "status", "shelf_level_code", "shelf_order"),
        Index(
            "uq_copies_on_shelf_order",
            "shelf_level_code",
            "shelf_order",
            unique=True,
            sqlite_where=text("status = 'on_shelf'"),
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    edition_id: Mapped[int] = mapped_column(ForeignKey("editions.id", ondelete="CASCADE"), nullable=False, index=True)
    volume_label: Mapped[str | None] = mapped_column(String(64), nullable=True)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default=COPY_UNCOLLECTED, index=True)
    shelf_level_code: Mapped[str | None] = mapped_column(
        ForeignKey("shelf_levels.code", ondelete="RESTRICT"), nullable=True
    )
    shelf_order: Mapped[int | None] = mapped_column(Integer, nullable=True)
    last_location_code: Mapped[str | None] = mapped_column(String(8), nullable=True)
    sold_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    sold_note: Mapped[str | None] = mapped_column(String(500), nullable=True)
    acquired_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False, default=utcnow)
    created_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    client_uuid: Mapped[str | None] = mapped_column(String(64), unique=True, nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False, default=utcnow, onupdate=utcnow)

    edition: Mapped[Edition] = relationship(back_populates="copies")


class EbookFile(Base):
    """电子书文件（PDF/EPUB）：只经登录鉴权接口读取，不直接暴露静态目录。"""

    __tablename__ = "ebooks"
    __table_args__ = (
        UniqueConstraint("edition_id", "sha256", name="uq_ebooks_edition_sha"),
        Index("ix_ebooks_edition", "edition_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    edition_id: Mapped[int] = mapped_column(
        ForeignKey("editions.id", ondelete="CASCADE"), nullable=False, index=True
    )
    filename: Mapped[str] = mapped_column(String(255), nullable=False)
    stored_name: Mapped[str] = mapped_column(String(255), unique=True, nullable=False)
    format: Mapped[str] = mapped_column(String(8), nullable=False)  # pdf / epub
    mime: Mapped[str] = mapped_column(String(64), nullable=False)
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    uploaded_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False, default=utcnow)

    edition: Mapped[Edition] = relationship(back_populates="ebooks")


class ScanSession(Base):
    __tablename__ = "scan_sessions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    mode: Mapped[str] = mapped_column(String(24), nullable=False)
    target_level_code: Mapped[str | None] = mapped_column(
        ForeignKey("shelf_levels.code", ondelete="RESTRICT"), nullable=True
    )
    p0_batch_id: Mapped[int | None] = mapped_column(ForeignKey("p0_batches.id", ondelete="SET NULL"), nullable=True)
    created_by: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=False)
    started_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False, default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    device_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    user_agent: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False, default=utcnow)

    entries: Mapped[list["ScanEntry"]] = relationship(back_populates="session", order_by="ScanEntry.id")


class ScanEntry(Base):
    __tablename__ = "scan_entries"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    session_id: Mapped[int] = mapped_column(ForeignKey("scan_sessions.id", ondelete="CASCADE"), nullable=False, index=True)
    client_uuid: Mapped[str] = mapped_column(String(64), unique=True, nullable=False, index=True)
    raw_barcode: Mapped[str] = mapped_column(String(128), nullable=False)
    isbn13: Mapped[str | None] = mapped_column(String(13), nullable=True)
    edition_id: Mapped[int | None] = mapped_column(ForeignKey("editions.id", ondelete="SET NULL"), nullable=True)
    copy_id: Mapped[int | None] = mapped_column(ForeignKey("copies.id", ondelete="SET NULL"), nullable=True)
    p0_sample_id: Mapped[int | None] = mapped_column(ForeignKey("p0_samples.id", ondelete="SET NULL"), nullable=True)
    job_id: Mapped[int | None] = mapped_column(ForeignKey("jobs.id", ondelete="SET NULL"), nullable=True)
    created_edition: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("0"))
    result: Mapped[str] = mapped_column(String(24), nullable=False)
    scanned_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False, default=utcnow)
    error: Mapped[str | None] = mapped_column(String(500), nullable=True)
    response_json: Mapped[dict | None] = mapped_column(JSON, nullable=True)

    session: Mapped[ScanSession] = relationship(back_populates="entries")


class Job(Base):
    __tablename__ = "jobs"
    __table_args__ = (Index("ix_jobs_status_run_after", "status", "run_after"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    type: Mapped[str] = mapped_column(String(32), nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default=JOB_QUEUED, index=True)
    target_type: Mapped[str | None] = mapped_column(String(32), nullable=True)
    target_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    payload_json: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    max_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=3)
    run_after: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False, default=utcnow)
    started_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    result_json: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    created_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False, default=utcnow, onupdate=utcnow)


class LookupResult(Base):
    __tablename__ = "lookup_results"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    edition_id: Mapped[int] = mapped_column(ForeignKey("editions.id", ondelete="CASCADE"), nullable=False, index=True)
    job_id: Mapped[int | None] = mapped_column(ForeignKey("jobs.id", ondelete="SET NULL"), nullable=True, index=True)
    isbn13: Mapped[str | None] = mapped_column(String(13), nullable=True, index=True)
    provider: Mapped[str] = mapped_column(String(32), nullable=False, default="deepseek")
    model: Mapped[str | None] = mapped_column(String(64), nullable=True)
    mode: Mapped[str] = mapped_column(String(32), nullable=False, default="search_api")
    prompt_version: Mapped[str | None] = mapped_column(String(32), nullable=True)
    status: Mapped[str] = mapped_column(String(24), nullable=False)
    search_queries_json: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)
    sources_json: Mapped[list[dict]] = mapped_column(JSON, nullable=False, default=list)
    raw_ai_json: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    normalized_json: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    validation_json: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    cost_estimate: Mapped[float | None] = mapped_column(Float, nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False, default=utcnow)

    edition: Mapped[Edition] = relationship(back_populates="lookup_results")


class AiUsage(Base):
    __tablename__ = "ai_usage"
    __table_args__ = (Index("ix_ai_usage_bucket_created", "budget_bucket", "created_at"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    job_id: Mapped[int | None] = mapped_column(ForeignKey("jobs.id", ondelete="SET NULL"), nullable=True, index=True)
    edition_id: Mapped[int | None] = mapped_column(ForeignKey("editions.id", ondelete="SET NULL"), nullable=True)
    provider: Mapped[str] = mapped_column(String(32), nullable=False, default="deepseek")
    model: Mapped[str | None] = mapped_column(String(64), nullable=True)
    purpose: Mapped[str] = mapped_column(String(32), nullable=False)
    budget_bucket: Mapped[str] = mapped_column(String(24), nullable=False, default="first_build")
    input_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    output_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    cached_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    reasoning_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    search_requests: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    cost_estimate: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    currency: Mapped[str] = mapped_column(String(8), nullable=False, default="CNY")
    price_snapshot_json: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False, default=utcnow)


class P0Batch(Base):
    __tablename__ = "p0_batches"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="active")
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False, default=utcnow)
    completed_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)

    samples: Mapped[list["P0Sample"]] = relationship(
        back_populates="batch", cascade="all, delete-orphan", order_by="P0Sample.id"
    )


class P0Sample(Base):
    __tablename__ = "p0_samples"
    __table_args__ = (
        UniqueConstraint("batch_id", "isbn13", name="uq_p0_batch_isbn"),
        Index("ix_p0_samples_batch_type", "batch_id", "sample_type"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    batch_id: Mapped[int] = mapped_column(ForeignKey("p0_batches.id", ondelete="CASCADE"), nullable=False, index=True)
    sample_type: Mapped[str] = mapped_column(String(48), nullable=False)
    isbn13: Mapped[str] = mapped_column(String(13), nullable=False, index=True)
    raw_barcode: Mapped[str | None] = mapped_column(String(128), nullable=True)
    edition_id: Mapped[int | None] = mapped_column(ForeignKey("editions.id", ondelete="SET NULL"), nullable=True, index=True)
    job_id: Mapped[int | None] = mapped_column(ForeignKey("jobs.id", ondelete="SET NULL"), nullable=True)

    expected_title: Mapped[str | None] = mapped_column(String(500), nullable=True)
    expected_author: Mapped[str | None] = mapped_column(String(300), nullable=True)
    expected_publisher: Mapped[str | None] = mapped_column(String(200), nullable=True)
    expected_edition: Mapped[str | None] = mapped_column(String(120), nullable=True)
    expected_publish_date: Mapped[str | None] = mapped_column(String(32), nullable=True)

    # 查询完成时的快照（用于 P0 指标与审计）
    auto_filled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("0"))
    auto_completed: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("0"))
    info_status_snapshot: Mapped[str | None] = mapped_column(String(24), nullable=True)
    intervention_required: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default=text("1"))
    intervention_override: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    cover_obtained: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("0"))
    toc_obtained: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("0"))
    sources_ok: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("0"))
    core_sources_ok: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("0"))
    evidence_ok: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("0"))
    source_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    cost_estimate: Mapped[float | None] = mapped_column(Float, nullable=True)
    duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)

    correct_version: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    verification_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    verified_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    verified_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)

    created_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False, default=utcnow, onupdate=utcnow)

    batch: Mapped[P0Batch] = relationship(back_populates="samples")
    edition: Mapped[Edition | None] = relationship(back_populates="p0_samples")
    job: Mapped[Job | None] = relationship()
    verifier: Mapped[User | None] = relationship(foreign_keys=[verified_by])


class AuditLog(Base):
    __tablename__ = "audit_logs"
    __table_args__ = (Index("ix_audit_entity", "entity_type", "entity_id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    actor_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    action: Mapped[str] = mapped_column(String(64), nullable=False)
    entity_type: Mapped[str] = mapped_column(String(32), nullable=False)
    entity_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    before_json: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    after_json: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    request_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False, default=utcnow)


class Setting(Base):
    __tablename__ = "settings"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value_json: Mapped[Any] = mapped_column(JSON, nullable=False, default=dict)
    updated_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False, default=utcnow, onupdate=utcnow)


# ===========================================================================
# V1.1 发现 / 月度调研 / 想买清单 / 重点候选
# ===========================================================================


class ResearchReport(Base):
    """一次月度调研报告（自动 official 每月仅一条；手动运行单独成条）。"""

    __tablename__ = "research_reports"
    __table_args__ = (
        Index("ix_research_reports_period_trigger", "period", "trigger"),
        Index("uq_research_reports_official_period", "period", unique=True, sqlite_where=text("is_official = 1")),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    period: Mapped[str] = mapped_column(String(7), nullable=False, index=True)  # YYYY-MM（北京时间）
    trigger: Mapped[str] = mapped_column(String(16), nullable=False, default="manual")  # manual / auto
    is_official: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("0"))
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="running", index=True)
    summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    model: Mapped[str | None] = mapped_column(String(64), nullable=True)
    prompt_version: Mapped[str | None] = mapped_column(String(32), nullable=True)
    window_start: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    window_end: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    counts_json: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    cost_estimate: Mapped[float] = mapped_column(Float, nullable=False, default=0.0, server_default=text("0"))
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    # V1.1 自动月报失败重试与邮件通知（手动报告固定 attempt_count=1 / max_attempts=1，不自动重试）
    attempt_count: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default=text("1"))
    max_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=3, server_default=text("3"))
    next_retry_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    failure_notified_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    notify_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False, default=utcnow)
    started_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)


class Recommendation(Base):
    """月报中的一条候选推荐；来源 URL 必须非空，不自动改变馆藏或重点标记。"""

    __tablename__ = "recommendations"
    __table_args__ = (
        UniqueConstraint("report_id", "fingerprint", name="uq_recommendations_report_fingerprint"),
        Index("ix_recommendations_fingerprint", "fingerprint"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    report_id: Mapped[int] = mapped_column(ForeignKey("research_reports.id", ondelete="CASCADE"), nullable=False, index=True)
    type: Mapped[str] = mapped_column(String(24), nullable=False, index=True)
    fingerprint: Mapped[str] = mapped_column(String(80), nullable=False)
    title: Mapped[str] = mapped_column(String(300), nullable=False)
    authors_json: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    publisher: Mapped[str | None] = mapped_column(String(200), nullable=True)
    publish_date: Mapped[str | None] = mapped_column(String(32), nullable=True)
    edition: Mapped[str | None] = mapped_column(String(100), nullable=True)
    isbn13: Mapped[str | None] = mapped_column(String(13), nullable=True, index=True)
    source_urls_json: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    reason: Mapped[str] = mapped_column(Text, nullable=False, default="")
    related_edition_ids_json: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    priority: Mapped[int] = mapped_column(Integer, nullable=False, default=2)  # 1 高 / 2 中 / 3 普通
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="active", index=True)  # active / wanted / ignored
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False, default=utcnow)


class RecommendationFeedback(Base):
    """用户对推荐的动作（想买 / 忽略）；每个推荐仅一条，可改判。"""

    __tablename__ = "recommendation_feedback"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    recommendation_id: Mapped[int] = mapped_column(
        ForeignKey("recommendations.id", ondelete="CASCADE"), nullable=False, unique=True
    )
    decision: Mapped[str] = mapped_column(String(16), nullable=False)  # want / ignore
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False, default=utcnow, onupdate=utcnow)


class WishlistItem(Base):
    """想买清单：来自月报推荐或手动添加；已购买后可保留作为记录。"""

    __tablename__ = "wishlist_items"
    __table_args__ = (Index("ix_wishlist_status_created", "status", "created_at"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    source: Mapped[str] = mapped_column(String(16), nullable=False, default="manual")  # monthly / manual
    recommendation_id: Mapped[int | None] = mapped_column(
        ForeignKey("recommendations.id", ondelete="SET NULL"), nullable=True, index=True
    )
    title: Mapped[str] = mapped_column(String(300), nullable=False)
    authors_json: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    publisher: Mapped[str | None] = mapped_column(String(200), nullable=True)
    isbn13: Mapped[str | None] = mapped_column(String(13), nullable=True)
    source_url: Mapped[str | None] = mapped_column(String(500), nullable=True)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="wanted", index=True)  # wanted / purchased
    purchased_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    purchased_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    # V1.1 已购转馆藏：转换后关联书目（不自动删除清单项）；为空表示尚未转换
    converted_edition_id: Mapped[int | None] = mapped_column(
        ForeignKey("editions.id", ondelete="SET NULL"), nullable=True, index=True
    )
    converted_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    converted_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False, default=utcnow, onupdate=utcnow)


class RearrangeTask(Base):
    """V1.2 书架拍照整理任务（识别—校对—应用）。

    任务创建即锁定书库写操作；expected_json 存创建时范围内在架复本快照；
    apply 时存 before_copies_json / after_copies_json 供撤销校验与恢复。
    """

    __tablename__ = "rearrange_tasks"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="draft", index=True)
    scope_type: Mapped[str] = mapped_column(String(16), nullable=False, default="all")  # all/shelves/levels
    scope_json: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    scope_label: Mapped[str] = mapped_column(String(500), nullable=False, default="")
    expected_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    expected_json: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    created_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False, default=utcnow, onupdate=utcnow)
    applied_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    applied_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    undone_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    undone_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    canceled_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    canceled_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    before_copies_json: Mapped[list | None] = mapped_column(JSON, nullable=True)
    after_copies_json: Mapped[list | None] = mapped_column(JSON, nullable=True)
    before_photos_json: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    after_photos_json: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    summary_json: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    usage_json: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)

    photos: Mapped[list["RearrangePhoto"]] = relationship(
        back_populates="task", cascade="all, delete-orphan", order_by="RearrangePhoto.target_level_code, RearrangePhoto.sequence, RearrangePhoto.id"
    )
    slots: Mapped[list["RearrangeSlot"]] = relationship(
        back_populates="task", cascade="all, delete-orphan", order_by="RearrangeSlot.target_level_code, RearrangeSlot.position, RearrangeSlot.id"
    )
    missing: Mapped[list["RearrangeMissing"]] = relationship(
        back_populates="task", cascade="all, delete-orphan", order_by="RearrangeMissing.id"
    )


class RearrangePhoto(Base):
    """整理任务的目标层照片（原图/裁剪图；同层 1–3 张按 sequence 左→右）。"""

    __tablename__ = "rearrange_photos"
    __table_args__ = (Index("ix_rearrange_photos_task_level", "task_id", "target_level_code"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    task_id: Mapped[int] = mapped_column(ForeignKey("rearrange_tasks.id", ondelete="CASCADE"), nullable=False, index=True)
    target_level_code: Mapped[str] = mapped_column(String(8), nullable=False)
    sequence: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    original_path: Mapped[str] = mapped_column(String(500), nullable=False, default="")
    crop_path: Mapped[str | None] = mapped_column(String(500), nullable=True)
    crop_json: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    width: Mapped[int | None] = mapped_column(Integer, nullable=True)
    height: Mapped[int | None] = mapped_column(Integer, nullable=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")  # pending/recognized/failed
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    result_json: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    model: Mapped[str | None] = mapped_column(String(128), nullable=True)
    prompt_version: Mapped[str | None] = mapped_column(String(64), nullable=True)
    tokens_json: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    cost_cny: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False, default=utcnow, onupdate=utcnow)

    task: Mapped[RearrangeTask] = relationship(back_populates="photos")


class RearrangeSlot(Base):
    """校对槽位：目标层从左到右的一个位置（AI 匹配/待确认占位/人工指定）。"""

    __tablename__ = "rearrange_slots"
    __table_args__ = (Index("ix_rearrange_slots_task_level_pos", "task_id", "target_level_code", "position"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    task_id: Mapped[int] = mapped_column(ForeignKey("rearrange_tasks.id", ondelete="CASCADE"), nullable=False, index=True)
    target_level_code: Mapped[str] = mapped_column(String(8), nullable=False)
    photo_id: Mapped[int | None] = mapped_column(ForeignKey("rearrange_photos.id", ondelete="SET NULL"), nullable=True)
    position: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    bbox_json: Mapped[list | None] = mapped_column(JSON, nullable=True)
    spine_text: Mapped[str] = mapped_column(Text, nullable=False, default="")
    suggested_edition_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    edition_id: Mapped[int | None] = mapped_column(ForeignKey("editions.id", ondelete="SET NULL"), nullable=True)
    copy_id: Mapped[int | None] = mapped_column(ForeignKey("copies.id", ondelete="SET NULL"), nullable=True)
    confidence: Mapped[str | None] = mapped_column(String(16), nullable=True)
    is_thin: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("0"))
    unknown_reason: Mapped[str] = mapped_column(String(500), nullable=False, default="")
    source: Mapped[str] = mapped_column(String(16), nullable=False, default="ai")  # ai/manual
    note: Mapped[str] = mapped_column(String(500), nullable=False, default="")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False, default=utcnow, onupdate=utcnow)

    task: Mapped[RearrangeTask] = relationship(back_populates="slots")


class RearrangeMissing(Base):
    """缺失复本的处理决定：暂不上架 / 已卖出（分配槽位不落此表）。"""

    __tablename__ = "rearrange_missing"
    __table_args__ = (UniqueConstraint("task_id", "copy_id", name="uq_rearrange_missing_task_copy"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    task_id: Mapped[int] = mapped_column(ForeignKey("rearrange_tasks.id", ondelete="CASCADE"), nullable=False, index=True)
    copy_id: Mapped[int] = mapped_column(ForeignKey("copies.id", ondelete="CASCADE"), nullable=False, index=True)
    resolution: Mapped[str] = mapped_column(String(32), nullable=False)  # pending_location / sold
    resolved_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    resolved_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False, default=utcnow)

    task: Mapped[RearrangeTask] = relationship(back_populates="missing")


class KeyCandidate(Base):
    """AI 推荐的重点候选：仅候选，不自动改变 edition.key_flag；由人决定是否设为重点。"""

    __tablename__ = "key_candidates"
    __table_args__ = (
        UniqueConstraint("report_id", "edition_id", name="uq_key_candidates_report_edition"),
        Index("ix_key_candidates_status", "status"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    report_id: Mapped[int] = mapped_column(ForeignKey("research_reports.id", ondelete="CASCADE"), nullable=False, index=True)
    edition_id: Mapped[int] = mapped_column(ForeignKey("editions.id", ondelete="CASCADE"), nullable=False, index=True)
    reason: Mapped[str] = mapped_column(Text, nullable=False, default="")
    source_urls_json: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")  # pending / keyed / dismissed
    decided_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    decided_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False, default=utcnow)
