"""Append-only audit records for operator-reviewed skin-image storage reconciliation."""

from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import CheckConstraint, DateTime, String, Text, event, func

from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class SkinImageStorageEvent(Base):
    """Immutable operator record; deliberately survives image/user-history deletion.

    Image and operator identifiers are snapshots, not foreign keys: retention
    cleanup must not erase the audit trail or prevent account erasure.
    """

    __tablename__ = "skin_image_storage_events"
    __table_args__ = (
        CheckConstraint(
            "event_type IN ('verified_present', 'verified_absent', 'manual_hold')",
            name="ck_skin_image_storage_event_type",
        ),
        CheckConstraint(
            "previous_status IN ('unknown', 'pending_upload', 'stored', 'deletion_pending', 'deleted', 'failed')",
            name="ck_skin_image_storage_event_previous_status",
        ),
        CheckConstraint(
            "resulting_status IN ('unknown', 'pending_upload', 'stored', 'deletion_pending', 'deleted', 'failed')",
            name="ck_skin_image_storage_event_resulting_status",
        ),
        CheckConstraint(
            "length(trim(operator_identity)) >= 3",
            name="ck_skin_image_storage_event_operator",
        ),
        CheckConstraint(
            "length(trim(reason)) >= 8",
            name="ck_skin_image_storage_event_reason",
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    # Snapshot UUIDs intentionally have no FK so audit survives erasure.
    image_analysis_id: Mapped[UUID] = mapped_column(index=True, nullable=False)
    operator_identity: Mapped[str] = mapped_column(String(200), nullable=False)
    event_type: Mapped[str] = mapped_column(String(24), nullable=False)
    previous_status: Mapped[str] = mapped_column(String(24), nullable=False)
    resulting_status: Mapped[str] = mapped_column(String(24), nullable=False)
    evidence_type: Mapped[str] = mapped_column(String(40), nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False, index=True
    )


@event.listens_for(SkinImageStorageEvent, "before_update")
def _reject_storage_audit_update(mapper, connection, target) -> None:
    """Prevent ordinary ORM updates to the operational audit trail."""
    raise ValueError("Skin-image storage audit events are immutable.")


@event.listens_for(SkinImageStorageEvent, "before_delete")
def _reject_storage_audit_delete(mapper, connection, target) -> None:
    """Prevent ordinary ORM deletes from erasing the operational audit trail."""
    raise ValueError("Skin-image storage audit events cannot be deleted.")
