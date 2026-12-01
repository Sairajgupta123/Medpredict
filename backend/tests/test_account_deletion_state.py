"""State-reconciliation tests for the account deletion worker."""

from datetime import datetime, timedelta, timezone
from uuid import uuid4

from sqlalchemy import create_engine, select
import pytest
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import models  # noqa: F401 - register ORM metadata
from app.db.base import Base
from app.models.account_deletion import AccountDeletionRequest
from app.models.prediction import Prediction, SkinImageAnalysis
from app.models.user import User
from app.workers.account_deletion import DeletionClaimLost, process_deletion_request

engine = create_engine(
    "sqlite+pysqlite:///:memory:",
    connect_args={"check_same_thread": False},
    poolclass=StaticPool,
)
Session = sessionmaker(bind=engine, expire_on_commit=False)


class NoopStorage:
    def __init__(self):
        self.deleted = []

    def delete_private(self, object_key):
        self.deleted.append(object_key)


@pytest.mark.parametrize("storage_status", ["pending_upload", "unknown"])
def test_unresolved_image_storage_state_is_retained_for_manual_reconciliation(storage_status):
    Base.metadata.create_all(bind=engine)
    db = Session()
    try:
        user = User(
            email=f"{storage_status}-image-state@example.test",
            password_hash="test-only-hash",
            role="patient",
            is_active=False,
        )
        db.add(user)
        db.flush()
        prediction = Prediction(
            user_id=user.id,
            modality="skin_image",
            status="review_required",
        )
        request = AccountDeletionRequest(user_id=user.id, status="processing")
        db.add_all([prediction, request])
        db.flush()
        image = SkinImageAnalysis(
            prediction_id=prediction.id,
            object_key="private/unknown-state.jpg",
            content_type="image/jpeg",
            image_sha256="f" * 64,
            storage_status=storage_status,
        )
        db.add(image)
        db.commit()

        request_id = request.id
        prediction_id = prediction.id
        image_id = image.id
        storage = NoopStorage()

        assert process_deletion_request(db, request_id, storage) is False

        db.expire_all()
        stored_request = db.get(AccountDeletionRequest, request_id)
        assert stored_request is not None
        assert stored_request.status == "pending"
        assert stored_request.last_error_code == "image_storage_state_requires_reconciliation"
        assert db.get(Prediction, prediction_id) is not None
        stored_image = db.get(SkinImageAnalysis, image_id)
        assert stored_image is not None
        assert stored_image.storage_status == storage_status
        assert storage.deleted == []
    finally:
        db.close()
        Base.metadata.drop_all(bind=engine)


def test_account_deletion_reconciles_failed_image_upload():
    Base.metadata.create_all(bind=engine)
    db = Session()
    try:
        user = User(
            email="failed-image-upload-erasure@example.test",
            password_hash="test-only-hash",
            role="patient",
            is_active=False,
        )
        db.add(user)
        db.flush()
        prediction = Prediction(
            user_id=user.id,
            modality="skin_image",
            status="review_required",
        )
        request = AccountDeletionRequest(user_id=user.id, status="processing")
        db.add_all([prediction, request])
        db.flush()
        image = SkinImageAnalysis(
            prediction_id=prediction.id,
            object_key="private/failed-upload.jpg",
            content_type="image/jpeg",
            image_sha256="e" * 64,
            storage_status="failed",
        )
        db.add(image)
        db.commit()

        prediction_id = prediction.id
        request_id = request.id
        storage = NoopStorage()
        assert process_deletion_request(db, request_id, storage) is True

        db.expire_all()
        stored_request = db.get(AccountDeletionRequest, request_id)
        assert stored_request is not None and stored_request.status == "completed"
        assert db.get(Prediction, prediction_id) is None
        assert storage.deleted == ["private/failed-upload.jpg"]
    finally:
        db.close()
        Base.metadata.drop_all(bind=engine)


def test_account_deletion_refuses_to_erase_an_active_account():
    Base.metadata.create_all(bind=engine)
    db = Session()
    try:
        user = User(
            email="active-account-delete@example.test",
            password_hash="test-only-hash",
            role="patient",
            is_active=True,
        )
        db.add(user)
        db.flush()
        request = AccountDeletionRequest(user_id=user.id, status="processing")
        db.add(request)
        db.commit()

        assert process_deletion_request(db, request.id, NoopStorage()) is False
        db.refresh(request)
        assert request.status == "failed"
        assert request.last_error_code == "account_state_requires_manual_review"
        assert db.get(User, user.id).is_active is True
    finally:
        db.close()
        Base.metadata.drop_all(bind=engine)

def test_account_deletion_retries_recent_retention_pending_image_immediately():
    """Account erasure must not wait for the retention worker's retry lease."""
    Base.metadata.create_all(bind=engine)
    db = Session()
    try:
        user = User(
            email="retention-pending-erasure@example.test",
            password_hash="test-only-hash",
            role="patient",
            is_active=False,
        )
        db.add(user)
        db.flush()
        prediction = Prediction(
            user_id=user.id,
            modality="skin_image",
            status="review_required",
        )
        request = AccountDeletionRequest(user_id=user.id, status="processing")
        db.add_all([prediction, request])
        db.flush()
        image = SkinImageAnalysis(
            prediction_id=prediction.id,
            object_key="private/recent-retention-pending.jpg",
            content_type="image/jpeg",
            image_sha256="b" * 64,
            storage_status="deletion_pending",
            deletion_requested_at=datetime.now(timezone.utc) - timedelta(hours=3),
        )
        db.add(image)
        db.commit()

        request_id = request.id
        prediction_id = prediction.id
        image_id = image.id
        old_lease = image.deletion_requested_at

        class LeaseCheckingStorage(NoopStorage):
            def delete_private(self, object_key):
                db.expire_all()
                claimed_image = db.get(SkinImageAnalysis, image_id)
                assert claimed_image is not None
                assert claimed_image.deletion_requested_at.replace(tzinfo=timezone.utc) > old_lease.replace(tzinfo=timezone.utc)
                self.deleted.append(object_key)

        storage = LeaseCheckingStorage()
        assert process_deletion_request(db, request_id, storage) is True

        db.expire_all()
        stored_request = db.get(AccountDeletionRequest, request_id)
        assert stored_request is not None and stored_request.status == "completed"
        assert db.get(Prediction, prediction_id) is None
        assert storage.deleted == ["private/recent-retention-pending.jpg"]
    finally:
        db.close()
        Base.metadata.drop_all(bind=engine)

def test_account_deletion_revokes_image_scope_when_image_metadata_is_missing():
    """Legacy image grants must be revoked even without a storage metadata row."""
    from app.models.reviewer_scope import CatalogReviewerScope, CatalogReviewerScopeEvent

    Base.metadata.create_all(bind=engine)
    db = Session()
    try:
        user = User(
            email="missing-image-metadata-erasure@example.test",
            password_hash="test-only-hash",
            role="patient",
            is_active=False,
        )
        reviewer = User(
            email="missing-image-metadata-reviewer@example.test",
            password_hash="test-only-hash",
            role="reviewer",
            is_active=True,
            email_verified=True,
        )
        db.add_all([user, reviewer])
        db.flush()
        prediction = Prediction(
            user_id=user.id,
            modality="skin_image",
            status="review_required",
        )
        request = AccountDeletionRequest(user_id=user.id, status="processing")
        db.add_all([prediction, request])
        db.flush()
        scope = CatalogReviewerScope(
            reviewer_id=reviewer.id,
            scope_type="skin_image",
            scope_key=str(prediction.id),
            granted_by=user.id,
            grant_reason="Legacy exact-image review authorization.",
        )
        db.add(scope)
        db.commit()

        request_id = request.id
        prediction_id = prediction.id
        scope_id = scope.id

        assert process_deletion_request(db, request_id, NoopStorage()) is True

        db.expire_all()
        stored_scope = db.get(CatalogReviewerScope, scope_id)
        assert stored_scope is not None
        assert stored_scope.revoked_at is not None
        assert stored_scope.revoked_by == user.id
        assert stored_scope.revoke_reason == "Owner requested account deletion."
        audit = db.scalar(select(CatalogReviewerScopeEvent).where(
            CatalogReviewerScopeEvent.scope_id == scope_id,
            CatalogReviewerScopeEvent.event_type == "revoked",
        ))
        assert audit is not None
        assert audit.operator_id == user.id
        assert audit.reason == "Owner requested account deletion."
        assert db.get(Prediction, prediction_id) is None
    finally:
        db.close()
        Base.metadata.drop_all(bind=engine)




def test_account_deletion_does_not_finalize_after_retention_takes_image_lease():
    """A retention worker taking over storage cleanup must fence account erasure."""
    Base.metadata.create_all(bind=engine)
    db = Session()
    try:
        user = User(
            email="retention-lease-takeover-erasure@example.test",
            password_hash="test-only-hash",
            role="patient",
            is_active=False,
        )
        db.add(user)
        db.flush()
        prediction = Prediction(
            user_id=user.id,
            modality="skin_image",
            status="review_required",
        )
        request = AccountDeletionRequest(user_id=user.id, status="processing")
        db.add_all([prediction, request])
        db.flush()
        image = SkinImageAnalysis(
            prediction_id=prediction.id,
            object_key="private/retention-takes-lease.jpg",
            content_type="image/jpeg",
            image_sha256="c" * 64,
            storage_status="stored",
        )
        db.add(image)
        db.commit()

        request_id = request.id
        prediction_id = prediction.id
        image_id = image.id
        retention_lease = datetime.now(timezone.utc) + timedelta(seconds=1)

        class RetentionTakingStorage(NoopStorage):
            def delete_private(self, object_key):
                super().delete_private(object_key)
                db.expire_all()
                current_image = db.get(SkinImageAnalysis, image_id)
                assert current_image is not None
                current_image.storage_status = "deletion_pending"
                current_image.deletion_requested_at = retention_lease
                db.commit()

        storage = RetentionTakingStorage()
        assert process_deletion_request(db, request_id, storage) is False

        db.expire_all()
        stored_request = db.get(AccountDeletionRequest, request_id)
        retained_prediction = db.get(Prediction, prediction_id)
        retained_image = db.get(SkinImageAnalysis, image_id)
        assert stored_request is not None
        assert stored_request.status == "pending"
        assert stored_request.last_error_code == "image_deletion_lease_lost"
        assert retained_prediction is not None
        assert retained_image is not None
        assert retained_image.storage_status == "deletion_pending"
        assert retained_image.deletion_requested_at.replace(tzinfo=timezone.utc) == retention_lease
        assert storage.deleted == ["private/retention-takes-lease.jpg"]
    finally:
        db.close()
        Base.metadata.drop_all(bind=engine)


def test_account_deletion_storage_failure_cannot_release_reclaimed_job_or_image_lease():
    """A stale erasure worker must preserve newer request and image lease owners."""
    Base.metadata.create_all(bind=engine)
    db = Session()
    try:
        user = User(
            email="erasure-failure-lease-fence@example.test",
            password_hash="test-only-hash",
            role="patient",
            is_active=False,
        )
        db.add(user)
        db.flush()
        prediction = Prediction(
            user_id=user.id,
            modality="skin_image",
            status="review_required",
        )
        old_claim = uuid4()
        request = AccountDeletionRequest(
            user_id=user.id,
            status="processing",
            claim_token=old_claim,
            last_attempt_at=datetime.now(timezone.utc),
        )
        db.add_all([prediction, request])
        db.flush()
        image = SkinImageAnalysis(
            prediction_id=prediction.id,
            object_key="private/erasure-failure-lease-fence.jpg",
            content_type="image/jpeg",
            image_sha256="d" * 64,
            storage_status="stored",
        )
        db.add(image)
        db.commit()

        request_id = request.id
        image_id = image.id
        newer_claim = uuid4()
        newer_image_lease = datetime.now(timezone.utc) + timedelta(seconds=10)

        class TakeoverThenFailStorage(NoopStorage):
            def delete_private(self, object_key):
                self.deleted.append(object_key)
                current_request = db.get(AccountDeletionRequest, request_id)
                current_image = db.get(SkinImageAnalysis, image_id)
                assert current_request is not None
                assert current_image is not None
                current_request.claim_token = newer_claim
                current_request.last_attempt_at = datetime.now(timezone.utc)
                current_image.storage_status = "deletion_pending"
                current_image.deletion_requested_at = newer_image_lease
                db.commit()
                raise RuntimeError("simulated stale worker delete failure")

        with pytest.raises(DeletionClaimLost):
            process_deletion_request(
                db,
                request_id,
                TakeoverThenFailStorage(),
                claim_token=old_claim,
            )

        db.expire_all()
        retained_request = db.get(AccountDeletionRequest, request_id)
        retained_image = db.get(SkinImageAnalysis, image_id)
        assert retained_request is not None
        assert retained_request.status == "processing"
        assert retained_request.claim_token == newer_claim
        assert retained_image is not None
        assert retained_image.storage_status == "deletion_pending"
        assert retained_image.deletion_requested_at.replace(tzinfo=timezone.utc) == newer_image_lease
    finally:
        db.close()
        Base.metadata.drop_all(bind=engine)



def test_unexpected_error_release_cannot_clear_a_reclaimed_account_deletion_claim(monkeypatch):
    """The exception path must conditionally release only its own fencing token."""
    from app.workers import account_deletion

    Base.metadata.create_all(bind=engine)
    db = Session()
    try:
        user = User(
            email="unexpected-error-claim-fence@example.test",
            password_hash="test-only-hash",
            role="patient",
            is_active=False,
        )
        db.add(user)
        db.flush()
        request = AccountDeletionRequest(user_id=user.id, status="pending")
        db.add(request)
        db.commit()
        request_id = request.id
        newer_claim = uuid4()

        def fail_after_takeover(worker_db, claimed_id, storage, *, claim_token=None):
            current = worker_db.get(AccountDeletionRequest, claimed_id)
            assert current is not None
            current.claim_token = newer_claim
            current.last_attempt_at = datetime.now(timezone.utc)
            worker_db.commit()
            raise RuntimeError("simulated unexpected worker failure")

        monkeypatch.setattr(account_deletion, "SessionLocal", Session)
        monkeypatch.setattr(account_deletion, "build_skin_image_storage", lambda: NoopStorage())
        monkeypatch.setattr(account_deletion, "process_deletion_request", fail_after_takeover)

        summary = account_deletion.run_deletion_batch(limit=1)
        assert summary["failed"] == 1

        db.expire_all()
        retained = db.get(AccountDeletionRequest, request_id)
        assert retained is not None
        assert retained.status == "processing"
        assert retained.claim_token == newer_claim
    finally:
        db.close()
        Base.metadata.drop_all(bind=engine)


def test_account_deletion_rechecks_role_before_final_erasure_after_storage_io():
    """A role promotion during storage I/O must stop patient-account tombstoning."""
    Base.metadata.create_all(bind=engine)
    db = Session()
    try:
        user = User(
            email="role-change-during-erasure@example.test",
            password_hash="test-only-hash",
            role="patient",
            is_active=False,
        )
        db.add(user)
        db.flush()
        prediction = Prediction(
            user_id=user.id,
            modality="skin_image",
            status="review_required",
        )
        request = AccountDeletionRequest(user_id=user.id, status="processing")
        db.add_all([prediction, request])
        db.flush()
        image = SkinImageAnalysis(
            prediction_id=prediction.id,
            object_key="private/role-change-during-erasure.jpg",
            content_type="image/jpeg",
            image_sha256="a" * 64,
            storage_status="stored",
        )
        db.add(image)
        db.commit()

        request_id = request.id
        prediction_id = prediction.id
        image_id = image.id

        class PromoteDuringStorage(NoopStorage):
            def delete_private(self, object_key):
                super().delete_private(object_key)
                current_user = db.get(User, user.id)
                assert current_user is not None
                current_user.role = "admin"
                db.commit()

        assert process_deletion_request(
            db, request_id, PromoteDuringStorage()
        ) is False

        db.expire_all()
        retained_request = db.get(AccountDeletionRequest, request_id)
        retained_user = db.get(User, user.id)
        retained_prediction = db.get(Prediction, prediction_id)
        deleted_image = db.get(SkinImageAnalysis, image_id)
        assert retained_request is not None
        assert retained_request.status == "failed"
        assert retained_request.claim_token is None
        assert retained_request.last_error_code == "account_state_requires_manual_review"
        assert retained_user is not None and retained_user.role == "admin"
        assert retained_user.is_active is False
        assert retained_prediction is not None
        assert deleted_image is not None and deleted_image.storage_status == "deleted"
    finally:
        db.close()
        Base.metadata.drop_all(bind=engine)
