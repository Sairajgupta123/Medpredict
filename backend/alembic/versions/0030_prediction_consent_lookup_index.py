"""Index latest consent lookups used by image access and review queues.

Revision ID: 0030_prediction_consent_lookup_index
Revises: 0029_skin_image_storage_events
Create Date: 2026-12-01
"""
from typing import Sequence, Union

from alembic import op


revision: str = "0030_prediction_consent_lookup_index"
down_revision: Union[str, None] = "0029_skin_image_storage_events"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_index(
        "ix_prediction_consent_latest",
        "prediction_consent_events",
        ["prediction_id", "purpose", "captured_at", "id"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_prediction_consent_latest",
        table_name="prediction_consent_events",
    )
