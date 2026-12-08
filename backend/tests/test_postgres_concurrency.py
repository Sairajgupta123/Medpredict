"""PostgreSQL-only multi-session concurrency regressions.

The ordinary worker tests use SQLite for speed. These tests run against the
PostgreSQL service configured by backend-tests.yml and exercise the real
database's concurrent conditional UPDATE behavior.
"""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Barrier
from uuid import uuid4

import pytest
from sqlalchemy import select, delete
from sqlalchemy.orm import sessionmaker

from app import models  # noqa: F401 - register ORM mappings
from app.db.session import engine
from app.models.account_deletion import AccountDeletionRequest
from app.models.user import User
from app.workers.account_deletion import _claim_deletion_request


pytestmark = pytest.mark.skipif(
    engine.dialect.name != "postgresql",
    reason="Requires the PostgreSQL service configured in CI.",
)


def test_concurrent_postgres_workers_cannot_claim_the_same_deletion_request():
    """Two independent PostgreSQL sessions race; exactly one obtains the claim."""
    session_factory = sessionmaker(bind=engine, expire_on_commit=False)
    user_id = uuid4()
    request_id = uuid4()
    email = f"pg-claim-{user_id.hex}@example.test"
    now = datetime.now(timezone.utc)
    stale_before = now - timedelta(hours=2)
    start = Barrier(2)

    with session_factory() as setup:
        setup.add(
            User(
                id=user_id,
                email=email,
                password_hash="test-only-password-hash",
                role="patient",
                is_active=False,
            )
        )
        setup.flush()
        setup.add(
            AccountDeletionRequest(
                id=request_id,
                user_id=user_id,
                status="pending",
            )
        )
        setup.commit()

    def attempt_claim():
        with session_factory() as db:
            start.wait(timeout=10)
            return _claim_deletion_request(
                db,
                request_id,
                now=now,
                stale_before=stale_before,
            )

    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(attempt_claim) for _ in range(2)]
            tokens = [future.result(timeout=20) for future in futures]

        winners = [token for token in tokens if token is not None]
        assert len(winners) == 1

        with session_factory() as verify:
            stored = verify.scalar(
                select(AccountDeletionRequest).where(
                    AccountDeletionRequest.id == request_id
                )
            )
            assert stored is not None
            assert stored.status == "processing"
            assert stored.claim_token == winners[0]
            assert stored.attempts == 1
    finally:
        with session_factory() as cleanup:
            cleanup.execute(
                delete(AccountDeletionRequest).where(
                    AccountDeletionRequest.id == request_id
                )
            )
            cleanup.execute(delete(User).where(User.id == user_id))
            cleanup.commit()



def test_postgres_retention_skip_locked_does_not_wait_for_claimed_image():
    """A second retention worker skips an image row locked by the first worker."""
    from app.models.prediction import Prediction, SkinImageAnalysis

    session_factory = sessionmaker(bind=engine, expire_on_commit=False)
    user_id = uuid4()
    prediction_id = uuid4()
    image_id = uuid4()
    email = f"pg-retention-lock-{user_id.hex}@example.test"

    with session_factory() as setup:
        setup.add(
            User(
                id=user_id,
                email=email,
                password_hash="test-only-password-hash",
                role="patient",
                is_active=False,
            )
        )
        setup.flush()
        setup.add(
            Prediction(
                id=prediction_id,
                user_id=user_id,
                modality="skin_image",
                status="review_required",
            )
        )
        setup.flush()
        setup.add(
            SkinImageAnalysis(
                id=image_id,
                prediction_id=prediction_id,
                object_key=f"private/pg-retention-{image_id.hex}.jpg",
                content_type="image/jpeg",
                image_sha256="a" * 64,
                storage_status="stored",
                retention_expires_at=datetime.now(timezone.utc) - timedelta(minutes=1),
            )
        )
        setup.commit()

    first = session_factory()
    second = session_factory()
    try:
        locked = first.scalar(
            select(SkinImageAnalysis)
            .where(SkinImageAnalysis.id == image_id)
            .with_for_update(skip_locked=True)
        )
        assert locked is not None

        skipped = second.scalar(
            select(SkinImageAnalysis)
            .where(SkinImageAnalysis.id == image_id)
            .with_for_update(skip_locked=True)
        )
        assert skipped is None
    finally:
        first.rollback()
        second.rollback()
        first.close()
        second.close()
        with session_factory() as cleanup:
            cleanup.execute(
                delete(SkinImageAnalysis).where(SkinImageAnalysis.id == image_id)
            )
            cleanup.execute(
                delete(Prediction).where(Prediction.id == prediction_id)
            )
            cleanup.execute(delete(User).where(User.id == user_id))
            cleanup.commit()
