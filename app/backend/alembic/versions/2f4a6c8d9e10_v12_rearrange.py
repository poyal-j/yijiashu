"""v1.2: 书架拍照整理任务（rearrange_tasks / photos / slots / missing）

Revision ID: 2f4a6c8d9e10
Revises: 5a7d3e9b1c24
Create Date: 2026-12-24 16:00:00.000000
"""
from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from app.db import UTCDateTime


revision: str = "2f4a6c8d9e10"
down_revision: Union[str, Sequence[str], None] = "5a7d3e9b1c24"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "rearrange_tasks",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("status", sa.String(length=20), nullable=False, server_default="draft"),
        sa.Column("scope_type", sa.String(length=16), nullable=False, server_default="all"),
        sa.Column("scope_json", sa.JSON(), nullable=False),
        sa.Column("scope_label", sa.String(length=500), nullable=False, server_default=""),
        sa.Column("expected_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("expected_json", sa.JSON(), nullable=False),
        sa.Column("created_by", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("created_at", UTCDateTime(), nullable=False),
        sa.Column("updated_at", UTCDateTime(), nullable=False),
        sa.Column("applied_by", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("applied_at", UTCDateTime(), nullable=True),
        sa.Column("undone_by", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("undone_at", UTCDateTime(), nullable=True),
        sa.Column("canceled_by", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("canceled_at", UTCDateTime(), nullable=True),
        sa.Column("before_copies_json", sa.JSON(), nullable=True),
        sa.Column("after_copies_json", sa.JSON(), nullable=True),
        sa.Column("before_photos_json", sa.JSON(), nullable=True),
        sa.Column("after_photos_json", sa.JSON(), nullable=True),
        sa.Column("summary_json", sa.JSON(), nullable=False),
        sa.Column("usage_json", sa.JSON(), nullable=False),
    )
    op.create_index("ix_rearrange_tasks_status", "rearrange_tasks", ["status"], unique=False)

    op.create_table(
        "rearrange_photos",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("task_id", sa.Integer(), sa.ForeignKey("rearrange_tasks.id", ondelete="CASCADE"), nullable=False),
        sa.Column("target_level_code", sa.String(length=8), nullable=False),
        sa.Column("sequence", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("original_path", sa.String(length=500), nullable=False, server_default=""),
        sa.Column("crop_path", sa.String(length=500), nullable=True),
        sa.Column("crop_json", sa.JSON(), nullable=True),
        sa.Column("width", sa.Integer(), nullable=True),
        sa.Column("height", sa.Integer(), nullable=True),
        sa.Column("status", sa.String(length=16), nullable=False, server_default="pending"),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("result_json", sa.JSON(), nullable=True),
        sa.Column("model", sa.String(length=128), nullable=True),
        sa.Column("prompt_version", sa.String(length=64), nullable=True),
        sa.Column("tokens_json", sa.JSON(), nullable=False),
        sa.Column("cost_cny", sa.Float(), nullable=False, server_default="0"),
        sa.Column("created_at", UTCDateTime(), nullable=False),
        sa.Column("updated_at", UTCDateTime(), nullable=False),
    )
    op.create_index("ix_rearrange_photos_task_id", "rearrange_photos", ["task_id"], unique=False)
    op.create_index("ix_rearrange_photos_task_level", "rearrange_photos", ["task_id", "target_level_code"], unique=False)

    op.create_table(
        "rearrange_slots",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("task_id", sa.Integer(), sa.ForeignKey("rearrange_tasks.id", ondelete="CASCADE"), nullable=False),
        sa.Column("target_level_code", sa.String(length=8), nullable=False),
        sa.Column("photo_id", sa.Integer(), sa.ForeignKey("rearrange_photos.id", ondelete="SET NULL"), nullable=True),
        sa.Column("position", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("bbox_json", sa.JSON(), nullable=True),
        sa.Column("spine_text", sa.Text(), nullable=False, server_default=""),
        sa.Column("suggested_edition_id", sa.Integer(), nullable=True),
        sa.Column("edition_id", sa.Integer(), sa.ForeignKey("editions.id", ondelete="SET NULL"), nullable=True),
        sa.Column("copy_id", sa.Integer(), sa.ForeignKey("copies.id", ondelete="SET NULL"), nullable=True),
        sa.Column("confidence", sa.String(length=16), nullable=True),
        sa.Column("is_thin", sa.Boolean(), nullable=False, server_default=sa.text("0")),
        sa.Column("unknown_reason", sa.String(length=500), nullable=False, server_default=""),
        sa.Column("source", sa.String(length=16), nullable=False, server_default="ai"),
        sa.Column("note", sa.String(length=500), nullable=False, server_default=""),
        sa.Column("created_at", UTCDateTime(), nullable=False),
        sa.Column("updated_at", UTCDateTime(), nullable=False),
    )
    op.create_index("ix_rearrange_slots_task_id", "rearrange_slots", ["task_id"], unique=False)
    op.create_index("ix_rearrange_slots_task_level_pos", "rearrange_slots", ["task_id", "target_level_code", "position"], unique=False)

    op.create_table(
        "rearrange_missing",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("task_id", sa.Integer(), sa.ForeignKey("rearrange_tasks.id", ondelete="CASCADE"), nullable=False),
        sa.Column("copy_id", sa.Integer(), sa.ForeignKey("copies.id", ondelete="CASCADE"), nullable=False),
        sa.Column("resolution", sa.String(length=32), nullable=False),
        sa.Column("resolved_by", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("resolved_at", UTCDateTime(), nullable=False),
        sa.UniqueConstraint("task_id", "copy_id", name="uq_rearrange_missing_task_copy"),
    )
    op.create_index("ix_rearrange_missing_task_id", "rearrange_missing", ["task_id"], unique=False)
    op.create_index("ix_rearrange_missing_copy_id", "rearrange_missing", ["copy_id"], unique=False)


def downgrade() -> None:
    op.drop_index("ix_rearrange_missing_copy_id", table_name="rearrange_missing")
    op.drop_index("ix_rearrange_missing_task_id", table_name="rearrange_missing")
    op.drop_table("rearrange_missing")
    op.drop_index("ix_rearrange_slots_task_level_pos", table_name="rearrange_slots")
    op.drop_index("ix_rearrange_slots_task_id", table_name="rearrange_slots")
    op.drop_table("rearrange_slots")
    op.drop_index("ix_rearrange_photos_task_level", table_name="rearrange_photos")
    op.drop_index("ix_rearrange_photos_task_id", table_name="rearrange_photos")
    op.drop_table("rearrange_photos")
    op.drop_index("ix_rearrange_tasks_status", table_name="rearrange_tasks")
    op.drop_table("rearrange_tasks")
