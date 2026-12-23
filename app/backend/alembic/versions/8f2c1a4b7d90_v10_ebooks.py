"""v1.0: ebooks table

Revision ID: 8f2c1a4b7d90
Revises: d7aa22950c27
Create Date: 2026-12-17 17:00:00.000000
"""
from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from app.db import UTCDateTime


revision: str = "8f2c1a4b7d90"
down_revision: Union[str, Sequence[str], None] = "d7aa22950c27"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """创建 ebooks 表。

    幂等：V1.0 在开发/运行环境中可能已由 SQLAlchemy create_all 建出 ebooks 表，
    但 alembic_version 仍停留在 initial（d7aa22950c27）。直接 create_table 会失败；
    这里检测到表已存在时跳过建表，并补建缺失索引，保证 V1.1 迁移可在现有库上安全执行。
    """
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    table_exists = "ebooks" in inspector.get_table_names()
    if not table_exists:
        op.create_table(
            "ebooks",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("edition_id", sa.Integer(), nullable=False),
            sa.Column("filename", sa.String(length=255), nullable=False),
            sa.Column("stored_name", sa.String(length=255), nullable=False),
            sa.Column("format", sa.String(length=8), nullable=False),
            sa.Column("mime", sa.String(length=64), nullable=False),
            sa.Column("size_bytes", sa.Integer(), nullable=False),
            sa.Column("sha256", sa.String(length=64), nullable=False),
            sa.Column("uploaded_by", sa.Integer(), nullable=True),
            sa.Column("created_at", UTCDateTime(), nullable=False),
            sa.ForeignKeyConstraint(["edition_id"], ["editions.id"], ondelete="CASCADE"),
            sa.ForeignKeyConstraint(["uploaded_by"], ["users.id"], ondelete="SET NULL"),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("edition_id", "sha256", name="uq_ebooks_edition_sha"),
            sa.UniqueConstraint("stored_name"),
        )
    existing = {idx["name"] for idx in sa.inspect(bind).get_indexes("ebooks")}
    index_specs = [
        ("ix_ebooks_edition", ["edition_id"]),
        ("ix_ebooks_edition_id", ["edition_id"]),
        ("ix_ebooks_sha256", ["sha256"]),
    ]
    for name, columns in index_specs:
        if name not in existing:
            op.create_index(name, "ebooks", columns, unique=False)


def downgrade() -> None:
    with op.batch_alter_table("ebooks", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_ebooks_sha256"))
        batch_op.drop_index(batch_op.f("ix_ebooks_edition_id"))
        batch_op.drop_index(batch_op.f("ix_ebooks_edition"))
    op.drop_table("ebooks")
