"""v1.1: wishlist item -> edition conversion link fields

Revision ID: 5a7d3e9b1c24
Revises: 9b4e2c7d1f60
Create Date: 2026-12-23 16:25:00.000000
"""
from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from app.db import UTCDateTime


revision: str = "5a7d3e9b1c24"
down_revision: Union[str, Sequence[str], None] = "9b4e2c7d1f60"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("wishlist_items", schema=None) as batch_op:
        batch_op.add_column(sa.Column("converted_edition_id", sa.Integer(), nullable=True))
        batch_op.add_column(sa.Column("converted_at", UTCDateTime(), nullable=True))
        batch_op.add_column(sa.Column("converted_by", sa.Integer(), nullable=True))
    op.create_index(
        "ix_wishlist_items_converted_edition_id", "wishlist_items", ["converted_edition_id"], unique=False
    )
    # SQLite 需要重建表才能加外键；这里以普通列 + 索引实现，业务层保证一致性。


def downgrade() -> None:
    op.drop_index("ix_wishlist_items_converted_edition_id", table_name="wishlist_items")
    with op.batch_alter_table("wishlist_items", schema=None) as batch_op:
        batch_op.drop_column("converted_by")
        batch_op.drop_column("converted_at")
        batch_op.drop_column("converted_edition_id")
