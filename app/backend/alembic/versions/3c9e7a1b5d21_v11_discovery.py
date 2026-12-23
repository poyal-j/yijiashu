"""v1.1: discovery — research reports, recommendations, feedback, wishlist, key candidates

Revision ID: 3c9e7a1b5d21
Revises: 8f2c1a4b7d90
Create Date: 2026-12-23 14:40:00.000000
"""
from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from app.db import UTCDateTime


revision: str = "3c9e7a1b5d21"
down_revision: Union[str, Sequence[str], None] = "8f2c1a4b7d90"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "research_reports",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("period", sa.String(length=7), nullable=False),
        sa.Column("trigger", sa.String(length=16), nullable=False),
        sa.Column("is_official", sa.Boolean(), server_default=sa.text("0"), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("summary", sa.Text(), nullable=True),
        sa.Column("model", sa.String(length=64), nullable=True),
        sa.Column("prompt_version", sa.String(length=32), nullable=True),
        sa.Column("window_start", UTCDateTime(), nullable=True),
        sa.Column("window_end", UTCDateTime(), nullable=True),
        sa.Column("counts_json", sa.JSON(), nullable=False),
        sa.Column("cost_estimate", sa.Float(), server_default=sa.text("0"), nullable=False),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("created_by", sa.Integer(), nullable=True),
        sa.Column("created_at", UTCDateTime(), nullable=False),
        sa.Column("started_at", UTCDateTime(), nullable=True),
        sa.Column("finished_at", UTCDateTime(), nullable=True),
        sa.ForeignKeyConstraint(["created_by"], ["users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_research_reports_period", "research_reports", ["period"], unique=False)
    op.create_index("ix_research_reports_status", "research_reports", ["status"], unique=False)
    op.create_index("ix_research_reports_period_trigger", "research_reports", ["period", "trigger"], unique=False)
    op.create_index(
        "uq_research_reports_official_period",
        "research_reports",
        ["period"],
        unique=True,
        sqlite_where=sa.text("is_official = 1"),
    )

    op.create_table(
        "recommendations",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("report_id", sa.Integer(), nullable=False),
        sa.Column("type", sa.String(length=24), nullable=False),
        sa.Column("fingerprint", sa.String(length=80), nullable=False),
        sa.Column("title", sa.String(length=300), nullable=False),
        sa.Column("authors_json", sa.JSON(), nullable=False),
        sa.Column("publisher", sa.String(length=200), nullable=True),
        sa.Column("publish_date", sa.String(length=32), nullable=True),
        sa.Column("edition", sa.String(length=100), nullable=True),
        sa.Column("isbn13", sa.String(length=13), nullable=True),
        sa.Column("source_urls_json", sa.JSON(), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("related_edition_ids_json", sa.JSON(), nullable=False),
        sa.Column("priority", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("created_at", UTCDateTime(), nullable=False),
        sa.ForeignKeyConstraint(["report_id"], ["research_reports.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("report_id", "fingerprint", name="uq_recommendations_report_fingerprint"),
    )
    op.create_index("ix_recommendations_report_id", "recommendations", ["report_id"], unique=False)
    op.create_index("ix_recommendations_type", "recommendations", ["type"], unique=False)
    op.create_index("ix_recommendations_fingerprint", "recommendations", ["fingerprint"], unique=False)
    op.create_index("ix_recommendations_isbn13", "recommendations", ["isbn13"], unique=False)
    op.create_index("ix_recommendations_status", "recommendations", ["status"], unique=False)

    op.create_table(
        "recommendation_feedback",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("recommendation_id", sa.Integer(), nullable=False),
        sa.Column("decision", sa.String(length=16), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=True),
        sa.Column("created_at", UTCDateTime(), nullable=False),
        sa.Column("updated_at", UTCDateTime(), nullable=False),
        sa.ForeignKeyConstraint(["recommendation_id"], ["recommendations.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("recommendation_id"),
    )

    op.create_table(
        "wishlist_items",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("source", sa.String(length=16), nullable=False),
        sa.Column("recommendation_id", sa.Integer(), nullable=True),
        sa.Column("title", sa.String(length=300), nullable=False),
        sa.Column("authors_json", sa.JSON(), nullable=False),
        sa.Column("publisher", sa.String(length=200), nullable=True),
        sa.Column("isbn13", sa.String(length=13), nullable=True),
        sa.Column("source_url", sa.String(length=500), nullable=True),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("purchased_at", UTCDateTime(), nullable=True),
        sa.Column("purchased_by", sa.Integer(), nullable=True),
        sa.Column("created_by", sa.Integer(), nullable=True),
        sa.Column("created_at", UTCDateTime(), nullable=False),
        sa.Column("updated_at", UTCDateTime(), nullable=False),
        sa.ForeignKeyConstraint(["recommendation_id"], ["recommendations.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["purchased_by"], ["users.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["created_by"], ["users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_wishlist_items_recommendation_id", "wishlist_items", ["recommendation_id"], unique=False)
    op.create_index("ix_wishlist_items_status", "wishlist_items", ["status"], unique=False)
    op.create_index("ix_wishlist_status_created", "wishlist_items", ["status", "created_at"], unique=False)

    op.create_table(
        "key_candidates",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("report_id", sa.Integer(), nullable=False),
        sa.Column("edition_id", sa.Integer(), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("source_urls_json", sa.JSON(), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("decided_by", sa.Integer(), nullable=True),
        sa.Column("decided_at", UTCDateTime(), nullable=True),
        sa.Column("created_at", UTCDateTime(), nullable=False),
        sa.ForeignKeyConstraint(["report_id"], ["research_reports.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["edition_id"], ["editions.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["decided_by"], ["users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("report_id", "edition_id", name="uq_key_candidates_report_edition"),
    )
    op.create_index("ix_key_candidates_report_id", "key_candidates", ["report_id"], unique=False)
    op.create_index("ix_key_candidates_edition_id", "key_candidates", ["edition_id"], unique=False)
    op.create_index("ix_key_candidates_status", "key_candidates", ["status"], unique=False)


def downgrade() -> None:
    op.drop_index("ix_key_candidates_status", table_name="key_candidates")
    op.drop_index("ix_key_candidates_edition_id", table_name="key_candidates")
    op.drop_index("ix_key_candidates_report_id", table_name="key_candidates")
    op.drop_table("key_candidates")

    op.drop_index("ix_wishlist_status_created", table_name="wishlist_items")
    op.drop_index("ix_wishlist_items_status", table_name="wishlist_items")
    op.drop_index("ix_wishlist_items_recommendation_id", table_name="wishlist_items")
    op.drop_table("wishlist_items")

    op.drop_table("recommendation_feedback")

    op.drop_index("ix_recommendations_status", table_name="recommendations")
    op.drop_index("ix_recommendations_isbn13", table_name="recommendations")
    op.drop_index("ix_recommendations_fingerprint", table_name="recommendations")
    op.drop_index("ix_recommendations_type", table_name="recommendations")
    op.drop_index("ix_recommendations_report_id", table_name="recommendations")
    op.drop_table("recommendations")

    op.drop_index("uq_research_reports_official_period", table_name="research_reports")
    op.drop_index("ix_research_reports_period_trigger", table_name="research_reports")
    op.drop_index("ix_research_reports_status", table_name="research_reports")
    op.drop_index("ix_research_reports_period", table_name="research_reports")
    op.drop_table("research_reports")
