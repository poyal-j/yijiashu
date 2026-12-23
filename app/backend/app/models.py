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
