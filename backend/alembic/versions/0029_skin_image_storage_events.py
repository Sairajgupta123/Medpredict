"""Create append-only skin-image storage reconciliation audit events.

Revision ID: 0029_skin_image_storage_events
Revises: 0028_email_verification_used_at
Create Date: 2026-11-30
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "0029_skin_image_storage_events"
down_revision: Union[str, None] = "0028_email_verification_used_at"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "skin_image_storage_events",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("image_analysis_id", sa.Uuid(), nullable=False),
        sa.Column("operator_identity", sa.String(length=200), nullable=False),
        sa.Column("event_type", sa.String(length=24), nullable=False),
        sa.Column("previous_status", sa.String(length=24), nullable=False),
        sa.Column("resulting_status", sa.String(length=24), nullable=False),
        sa.Column("evidence_type", sa.String(length=40), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint(
            "event_type IN ('verified_present', 'verified_absent', 'manual_hold')",
            name="ck_skin_image_storage_event_type",
        ),
        sa.CheckConstraint(
            "previous_status IN ('unknown', 'pending_upload', 'stored', 'deletion_pending', 'deleted', 'failed')",
            name="ck_skin_image_storage_event_previous_status",
        ),
        sa.CheckConstraint(
            "resulting_status IN ('unknown', 'pending_upload', 'stored', 'deletion_pending', 'deleted', 'failed')",
            name="ck_skin_image_storage_event_resulting_status",
        ),
        sa.CheckConstraint(
            "length(trim(operator_identity)) >= 3",
            name="ck_skin_image_storage_event_operator",
        ),
        sa.CheckConstraint(
            "length(trim(reason)) >= 8",
            name="ck_skin_image_storage_event_reason",
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_skin_image_storage_events_image_analysis_id",
        "skin_image_storage_events",
        ["image_analysis_id"],
    )
    op.create_index(
        "ix_skin_image_storage_events_created_at",
        "skin_image_storage_events",
        ["created_at"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_skin_image_storage_events_created_at",
        table_name="skin_image_storage_events",
    )
    op.drop_index(
        "ix_skin_image_storage_events_image_analysis_id",
        table_name="skin_image_storage_events",
    )
    op.drop_table("skin_image_storage_events")
