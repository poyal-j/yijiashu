"""v1.1: research report retry & failure email notification fields

Revision ID: 9b4e2c7d1f60
Revises: 3c9e7a1b5d21
Create Date: 2026-12-23 16:05:00.000000
"""
from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from app.db import UTCDateTime


revision: str = "9b4e2c7d1f60"
down_revision: Union[str, Sequence[str], None] = "3c9e7a1b5d21"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("research_reports", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column("attempt_count", sa.Integer(), server_default=sa.text("1"), nullable=False)
        )
        batch_op.add_column(
            sa.Column("max_attempts", sa.Integer(), server_default=sa.text("3"), nullable=False)
        )
        batch_op.add_column(sa.Column("next_retry_at", UTCDateTime(), nullable=True))
        batch_op.add_column(sa.Column("failure_notified_at", UTCDateTime(), nullable=True))
        batch_op.add_column(sa.Column("notify_error", sa.Text(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("research_reports", schema=None) as batch_op:
        batch_op.drop_column("notify_error")
        batch_op.drop_column("failure_notified_at")
        batch_op.drop_column("next_retry_at")
        batch_op.drop_column("max_attempts")
        batch_op.drop_column("attempt_count")
