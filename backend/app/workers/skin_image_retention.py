"""Scheduled private skin-image retention cleanup entry point.

Run with: python -m app.workers.skin_image_retention
Schedule this command using the deployment platform's cron/job scheduler.
"""

from datetime import datetime, timezone

from app.db.session import SessionLocal
from app.services.prediction_history import (
    list_expired_skin_image_records,
    purge_expired_skin_image_records,
)
from app.services.skin_image_storage import DisabledSkinImageStorage
from app.services.skin_image_storage_factory import build_skin_image_storage


RETENTION_BATCH_LIMIT = 100


def run_retention_batch(*, limit: int = RETENTION_BATCH_LIMIT) -> dict[str, int | bool]:
    """Execute one bounded retention batch without logging image identifiers."""
    if not 1 <= limit <= 500:
        raise ValueError("Retention batch limit must be between 1 and 500.")

    storage = build_skin_image_storage()
    if isinstance(storage, DisabledSkinImageStorage):
        raise RuntimeError(
            "Private image storage is not configured; retention cleanup is disabled."
        )
    db = SessionLocal()
    try:
        as_of = datetime.now(timezone.utc)
        summary = purge_expired_skin_image_records(
            db,
            image_storage=storage,
            as_of=as_of,
            limit=limit,
        )
        # A full batch is not necessarily a backlog. Probe one additional
        # eligible row after processing; failed deletions hold a fresh lease
        # and therefore remain retryable without falsely counting as backlog.
        remaining = list_expired_skin_image_records(
            db,
            as_of=datetime.now(timezone.utc),
            retry_before=datetime.now(timezone.utc) - __import__("datetime").timedelta(hours=2),
            limit=1,
        )
        return {**summary, "possible_backlog": bool(remaining)}
    finally:
        db.close()


def main() -> int:
    """Print aggregate-only status and return non-zero when any deletion failed."""
    summary = run_retention_batch()
    print(
        "Skin-image retention batch: "
        f"processed={summary['processed']} "
        f"deleted={summary['deleted']} "
        f"failed={summary['failed']} "
        f"possible_backlog={str(summary['possible_backlog']).lower()}"
    )
    return 1 if summary["failed"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
