"""Regression tests for static skin-image review routes."""

from datetime import datetime, timedelta, timezone
from hashlib import sha256
from io import BytesIO
from uuid import UUID, uuid4

from PIL import Image

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import models  # noqa: F401 - register ORM metadata
from app.core.security import create_access_token
from app.db.base import Base
from app.db.session import get_db
from app.main import app
from app.api.v1.skin_images import _lock_active_patient_account
from app.models.user import RoleProvisioningEvent, User
from app.models.prediction import (
    Prediction,
    PredictionConsentEvent,
    SkinImageAnalysis,
    SkinImageReviewEvent,
)
from app.models.skin_image_storage_event import SkinImageStorageEvent
from app.models.reviewer_scope import CatalogReviewerScope, CatalogReviewerScopeEvent


test_engine = create_engine(
    "sqlite+pysqlite:///:memory:",
    connect_args={"check_same_thread": False},
    poolclass=StaticPool,
)
TestingSessionLocal = sessionmaker(
    bind=test_engine,
    autoflush=False,
    autocommit=False,
    expire_on_commit=False,
)


@pytest.fixture()
def client():
    Base.metadata.create_all(bind=test_engine)

    def override_get_db():
        db = TestingSessionLocal()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_get_db
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()
    Base.metadata.drop_all(bind=test_engine)


def _admin_headers() -> dict[str, str]:
    db = TestingSessionLocal()
    try:
        admin = User(
            email=f"skin-review-admin-{uuid4().hex}@example.test",
            password_hash="test-only-hash",
            role="admin",
        )
        db.add(admin)
        db.commit()
        token = create_access_token(admin.id)
    finally:
        db.close()
    return {"Authorization": f"Bearer {token}"}


def _user_headers(role: str) -> dict[str, str]:
    db = TestingSessionLocal()
    try:
        user = User(
            email=f"skin-review-{role}-{uuid4().hex}@example.test",
            password_hash="test-only-hash",
            role=role,
        )
        db.add(user)
        db.commit()
        token = create_access_token(user.id)
    finally:
        db.close()
    return {"Authorization": f"Bearer {token}"}


def test_admin_governance_reports_aggregate_image_storage_states(
    client: TestClient,
) -> None:
    db = TestingSessionLocal()
    try:
        patient = User(
            email=f"storage-governance-{uuid4().hex}@example.test",
            password_hash="test-only-hash",
            role="patient",
        )
        db.add(patient)
        db.flush()
        for index, storage_status in enumerate(("unknown", "pending_upload", "stored")):
            prediction = Prediction(user_id=patient.id, modality="skin_image")
            db.add(prediction)
            db.flush()
            db.add(SkinImageAnalysis(
                prediction_id=prediction.id,
                object_key=f"skin-images/{uuid4().hex}.jpg",
                content_type="image/jpeg",
                image_sha256=f"{index + 1:x}" * 64,
                storage_status=storage_status,
            ))
        db.commit()
    finally:
        db.close()

    response = client.get("/api/v1/admin/governance", headers=_admin_headers())

    assert response.status_code == 200
    assert response.json()["skin_image_storage"] == {
        "unknown": 1,
        "pending_upload": 1,
        "stored": 1,
    }
    unresolved = client.get(
        "/api/v1/admin/skin-image-storage/unresolved",
        headers=_admin_headers(),
    )
    assert unresolved.status_code == 200
    records = unresolved.json()
    assert {record["storage_status"] for record in records} == {"unknown", "pending_upload"}
    assert all(record["automatic_cleanup_blocked"] is True for record in records)
    assert all(record["age_seconds"] >= 0 for record in records)
    assert all("object_key" not in record and "image_sha256" not in record for record in records)
    assert all("patient_id" not in record and "user_id" not in record for record in records)
    assert all("prediction_id" not in record for record in records)


def test_patient_cannot_read_admin_storage_governance_metrics(client: TestClient) -> None:
    headers = _user_headers("patient")
    response = client.get("/api/v1/admin/governance", headers=headers)
    unresolved = client.get("/api/v1/admin/skin-image-storage/unresolved", headers=headers)
    assert response.status_code == 403
    assert unresolved.status_code == 403


def test_image_intake_rechecks_patient_activation_under_row_lock(
    client: TestClient,
) -> None:
    db = TestingSessionLocal()
    try:
        patient = User(
            email=f"skin-intake-lock-{uuid4().hex}@example.test",
            password_hash="test-only-hash",
            role="patient",
            is_active=True,
        )
        db.add(patient)
        db.commit()
        patient_id = patient.id

        concurrent_db = TestingSessionLocal()
        try:
            current = concurrent_db.get(User, patient_id)
            assert current is not None
            current.is_active = False
            concurrent_db.commit()
        finally:
            concurrent_db.close()

        with pytest.raises(HTTPException) as error:
            _lock_active_patient_account(db, patient)

        assert error.value.status_code == 403
        assert "active patient account" in error.value.detail
    finally:
        db.close()


def test_static_review_queue_and_audit_routes_are_not_shadowed(
    client: TestClient,
) -> None:
    headers = _admin_headers()

    queue = client.get("/api/v1/skin-images/review/queue", headers=headers)
    audit = client.get("/api/v1/skin-images/review/audit", headers=headers)

    assert queue.status_code == 200
    assert queue.json() == []
    assert audit.status_code == 200
    assert audit.json() == []


def test_owner_image_route_rejects_non_uuid_path_segment(
    client: TestClient,
) -> None:
    response = client.get(
        "/api/v1/skin-images/not-a-uuid",
        headers=_admin_headers(),
    )
    assert response.status_code == 404


def test_patient_cannot_access_reviewer_queue_or_audit(
    client: TestClient,
) -> None:
    headers = _user_headers("patient")

    queue = client.get("/api/v1/skin-images/review/queue", headers=headers)
    audit = client.get("/api/v1/skin-images/review/audit", headers=headers)

    assert queue.status_code == 403
    assert audit.status_code == 403



@pytest.mark.parametrize(
    "revoked_purpose",
    ["skin_image_processing", "skin_image_review"],
)
def test_revoked_image_consent_blocks_reviewer_queue_and_access_even_with_stale_scope(
    client: TestClient,
    revoked_purpose: str,
) -> None:
    """A leftover scope grant must never override either image-consent decision."""
    db = TestingSessionLocal()
    try:
        administrator = User(
            email=f"skin-review-owner-{uuid4().hex}@example.test",
            password_hash="test-only-hash",
            role="admin",
        )
        reviewer = User(
            email=f"skin-review-verified-{uuid4().hex}@example.test",
            password_hash="test-only-hash",
            role="reviewer",
            is_active=True,
            email_verified=True,
        )
        db.add_all([administrator, reviewer])
        db.flush()

        prediction = Prediction(
            user_id=administrator.id,
            modality="skin_image",
            status="pending",
        )
        db.add(prediction)
        db.flush()
        image_record = SkinImageAnalysis(
            prediction_id=prediction.id,
            object_key="private/test-image",
            content_type="image/png",
            image_sha256="0" * 64,
            storage_status="stored",
            review_status="assigned",
            assigned_reviewer_id=reviewer.id,
            assigned_by=administrator.id,
        )
        db.add(image_record)
        consent_time = datetime.now(timezone.utc)
        db.add_all([
            PredictionConsentEvent(
                prediction_id=prediction.id,
                purpose="skin_image_processing",
                action="granted",
                policy_version="v1",
                captured_at=consent_time,
            ),
            PredictionConsentEvent(
                prediction_id=prediction.id,
                purpose="skin_image_review",
                action="granted",
                policy_version="v1",
                captured_at=consent_time,
            ),
            PredictionConsentEvent(
                prediction_id=prediction.id,
                purpose=revoked_purpose,
                action="revoked",
                policy_version="v1",
                captured_at=consent_time + timedelta(seconds=1),
            ),
            CatalogReviewerScope(
                reviewer_id=reviewer.id,
                scope_type="skin_image",
                scope_key=str(prediction.id),
                granted_by=administrator.id,
                grant_reason="Assigned for a controlled image review.",
            ),
        ])
        db.commit()
        prediction_id = str(prediction.id)
        reviewer_uuid = reviewer.id
        token = create_access_token(reviewer.id)
    finally:
        db.close()

    headers = {"Authorization": f"Bearer {token}"}
    queue = client.get("/api/v1/skin-images/review/queue", headers=headers)
    image = client.get(
        f"/api/v1/skin-images/review/{prediction_id}/image",
        headers=headers,
    )
    events = client.get(
        f"/api/v1/skin-images/review/{prediction_id}/events",
        headers=headers,
    )
    assignment = client.post(
        f"/api/v1/skin-images/review/{prediction_id}/assign",
        headers=_admin_headers(),
        json={
            "reviewer_id": str(reviewer_uuid),
            "reason": "Reassignment must respect revoked consent.",
        },
    )
    decision = client.post(
        f"/api/v1/skin-images/review/{prediction_id}/decision",
        headers=headers,
        json={
            "outcome": "capture_adequate",
            "reason": "Decision must respect revoked consent.",
        },
    )

    assert queue.status_code == 200
    assert queue.json() == []
    assert image.status_code == 403
    assert "consent" in image.json()["detail"].lower()
    assert events.status_code == 403
    assert "consent" in events.json()["detail"].lower()
    assert assignment.status_code == 403
    assert "consent" in assignment.json()["detail"].lower()
    assert decision.status_code == 403
    assert "consent" in decision.json()["detail"].lower()



def test_assigned_reviewer_image_retrieval_is_private_and_audited(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A successful image read requires active consent and creates an audit event."""
    from app.api.v1 import skin_images

    output = BytesIO()
    with Image.new("RGB", (256, 256), (110, 80, 70)) as source:
        source.save(output, format="PNG")
    image_bytes = output.getvalue()

    class FakePrivateStorage:
        def get_private(self, object_key: str) -> bytes:
            assert object_key == "private/reviewer-fetch-test"
            return image_bytes

    monkeypatch.setattr(
        skin_images,
        "build_skin_image_storage",
        lambda: FakePrivateStorage(),
    )

    db = TestingSessionLocal()
    try:
        owner = User(
            email=f"skin-fetch-owner-{uuid4().hex}@example.test",
            password_hash="test-only-hash",
            role="patient",
        )
        reviewer = User(
            email=f"skin-fetch-reviewer-{uuid4().hex}@example.test",
            password_hash="test-only-hash",
            role="reviewer",
            is_active=True,
            email_verified=True,
        )
        db.add_all([owner, reviewer])
        db.flush()
        prediction = Prediction(
            user_id=owner.id,
            modality="skin_image",
            status="pending",
        )
        db.add(prediction)
        db.flush()
        captured_at = datetime.now(timezone.utc)
        image_record = SkinImageAnalysis(
            prediction_id=prediction.id,
            object_key="private/reviewer-fetch-test",
            content_type="image/png",
            image_sha256=sha256(image_bytes).hexdigest(),
            storage_status="stored",
            review_status="assigned",
            assigned_reviewer_id=reviewer.id,
        )
        db.add_all([
            image_record,
            PredictionConsentEvent(
                prediction_id=prediction.id,
                purpose="skin_image_processing",
                action="granted",
                policy_version="v1",
                captured_at=captured_at,
            ),
            PredictionConsentEvent(
                prediction_id=prediction.id,
                purpose="skin_image_review",
                action="granted",
                policy_version="v1",
                captured_at=captured_at,
            ),
            CatalogReviewerScope(
                reviewer_id=reviewer.id,
                scope_type="skin_image",
                scope_key=str(prediction.id),
                granted_by=owner.id,
                grant_reason="Owner approved this exact image review.",
            ),
        ])
        db.flush()  # Populate image_record.id before creating its audit event.
        db.add(SkinImageReviewEvent(
            prediction_id=prediction.id,
            image_analysis_id=image_record.id,
            event_type="assigned",
            actor_id=owner.id,
            assigned_reviewer_id=reviewer.id,
            reason="Owner-originated assignment record for privacy verification.",
        ))
        db.commit()
        prediction_id = str(prediction.id)
        prediction_uuid = prediction.id
        reviewer_id = reviewer.id
        reviewer_token = create_access_token(reviewer.id)
    finally:
        db.close()

    response = client.get(
        f"/api/v1/skin-images/review/{prediction_id}/image",
        headers={"Authorization": f"Bearer {reviewer_token}"},
    )

    assert response.status_code == 200
    assert response.content == image_bytes
    assert response.headers["content-type"] == "image/png"
    assert response.headers["cache-control"] == "private, no-store, max-age=0"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["cross-origin-resource-policy"] == "same-origin"
    assert "sandbox" in response.headers["content-security-policy"]

    reviewer_events = client.get(
        f"/api/v1/skin-images/review/{prediction_id}/events",
        headers={"Authorization": f"Bearer {reviewer_token}"},
    )
    assert reviewer_events.status_code == 200
    owner_event = next(
        item for item in reviewer_events.json()
        if item["event_type"] == "assigned"
    )
    assert owner_event["actor_id"] is None
    assert owner_event["assigned_reviewer_id"] == str(reviewer_id)

    db = TestingSessionLocal()
    try:
        access_events = db.query(SkinImageReviewEvent).filter_by(
            prediction_id=prediction_uuid,
            event_type="image_accessed",
        ).all()
        assert len(access_events) == 1
        assert str(access_events[0].actor_id) == str(reviewer_id)
        assert access_events[0].reason == "Authorized private image retrieval completed."
    finally:
        db.close()


def test_revoked_history_consent_blocks_owner_image_retrieval(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stale owner consent grant cannot authorize image retrieval."""
    from app.api.v1 import skin_images

    def unexpected_storage():
        raise AssertionError("storage must not be accessed after consent revocation")

    monkeypatch.setattr(skin_images, "build_skin_image_storage", unexpected_storage)

    db = TestingSessionLocal()
    try:
        owner = User(
            email=f"skin-owner-revoked-{uuid4().hex}@example.test",
            password_hash="test-only-hash",
            role="patient",
        )
        db.add(owner)
        db.flush()
        prediction = Prediction(
            user_id=owner.id,
            modality="skin_image",
            status="pending",
        )
        db.add(prediction)
        db.flush()
        captured_at = datetime.now(timezone.utc)
        db.add_all([
            SkinImageAnalysis(
                prediction_id=prediction.id,
                object_key="private/owner-revoked-test",
                content_type="image/png",
                image_sha256="0" * 64,
                storage_status="stored",
            ),
            PredictionConsentEvent(
                prediction_id=prediction.id,
                purpose="skin_image_history",
                action="granted",
                policy_version="v1",
                captured_at=captured_at,
            ),
            PredictionConsentEvent(
                prediction_id=prediction.id,
                purpose="skin_image_history",
                action="revoked",
                policy_version="v1",
                captured_at=captured_at + timedelta(seconds=1),
            ),
        ])
        db.commit()
        prediction_id = str(prediction.id)
        owner_token = create_access_token(owner.id)
    finally:
        db.close()

    response = client.get(
        f"/api/v1/skin-images/{prediction_id}",
        headers={"Authorization": f"Bearer {owner_token}"},
    )

    assert response.status_code == 403
    assert "image-history consent" in response.json()["detail"].lower()


def test_owner_revocation_atomically_disables_reviewer_scope(
    client: TestClient,
) -> None:
    db = TestingSessionLocal()
    try:
        owner = User(
            email=f"skin-image-owner-{uuid4().hex}@example.test",
            password_hash="test-only-hash",
            role="patient",
        )
        reviewer = User(
            email=f"skin-image-reviewer-{uuid4().hex}@example.test",
            password_hash="test-only-hash",
            role="reviewer",
            is_active=True,
            email_verified=True,
        )
        db.add_all([owner, reviewer])
        db.flush()
        prediction = Prediction(
            user_id=owner.id,
            modality="skin_image",
            status="pending",
        )
        db.add(prediction)
        db.flush()
        db.add_all([
            SkinImageAnalysis(
                prediction_id=prediction.id,
                object_key="private/revocation-test",
                content_type="image/png",
                image_sha256="1" * 64,
                storage_status="stored",
                review_status="assigned",
                assigned_reviewer_id=reviewer.id,
            ),
            PredictionConsentEvent(
                prediction_id=prediction.id,
                purpose="skin_image_review",
                action="granted",
                policy_version="v1",
                captured_at=datetime.now(timezone.utc),
            ),
            CatalogReviewerScope(
                reviewer_id=reviewer.id,
                scope_type="skin_image",
                scope_key=str(prediction.id),
                granted_by=owner.id,
                grant_reason="Owner approved this exact image review.",
            ),
        ])
        db.commit()
        prediction_id = str(prediction.id)
        prediction_uuid = prediction.id
        owner_token = create_access_token(owner.id)
        reviewer_id = reviewer.id
    finally:
        db.close()

    response = client.post(
        f"/api/v1/skin-images/{prediction_id}/revoke-review-consent",
        headers={"Authorization": f"Bearer {owner_token}"},
    )

    assert response.status_code == 200
    assert response.json()["reviewer_access_revoked"] is True

    owner_status = client.get(
        f"/api/v1/skin-images/{prediction_id}/review-status",
        headers={"Authorization": f"Bearer {owner_token}"},
    )
    assert owner_status.status_code == 200
    assert owner_status.json()["status"] == "review_access_withdrawn"
    assert owner_status.json()["clinical_interpretation_performed"] is False
    assert owner_status.json()["disease_prediction_performed"] is False
    assert "reviewer_id" not in owner_status.json()
    assert "object_key" not in owner_status.json()

    # Repeating the same withdrawal must not append duplicate consent or scope
    # audit events, and must not claim that an already-revoked grant was active.
    repeated_response = client.post(
        f"/api/v1/skin-images/{prediction_id}/revoke-review-consent",
        headers={"Authorization": f"Bearer {owner_token}"},
    )
    assert repeated_response.status_code == 409
    assert "no active consent" in repeated_response.json()["detail"].lower()

    db = TestingSessionLocal()
    try:
        scope = db.query(CatalogReviewerScope).filter_by(
            reviewer_id=reviewer_id,
            scope_type="skin_image",
            scope_key=prediction_id,
        ).one()
        scope_event = db.query(CatalogReviewerScopeEvent).filter_by(
            scope_id=scope.id,
            event_type="revoked",
        ).one()
        revoked_consent = db.query(PredictionConsentEvent).filter_by(
            prediction_id=prediction_uuid,
            purpose="skin_image_review",
            action="revoked",
        ).one()
        assert revoked_consent is not None
        assert scope.revoked_at is not None
        assert scope.revoked_by is not None
        assert scope.revoke_reason
        assert scope_event.reason
        image_record = db.query(SkinImageAnalysis).filter_by(
            prediction_id=prediction_uuid,
        ).one()
        assert image_record.review_status == "pending"
        assert image_record.assigned_reviewer_id is None
        assert image_record.assigned_by is None
        assert image_record.assigned_at is None
        unassignment = db.query(SkinImageReviewEvent).filter_by(
            prediction_id=prediction_uuid,
            event_type="unassigned",
            assigned_reviewer_id=reviewer_id,
        ).one()
        assert "revoked human-review consent" in unassignment.reason
    finally:
        db.close()

def test_reassignment_revokes_previous_reviewers_access(
    client: TestClient,
) -> None:
    """Reassignment transfers access and revokes the previous reviewer's scope."""
    db = TestingSessionLocal()
    try:
        administrator = User(
            email=f"skin-reassign-admin-{uuid4().hex}@example.test",
            password_hash="test-only-hash",
            role="admin",
        )
        previous_reviewer = User(
            email=f"skin-reassign-old-{uuid4().hex}@example.test",
            password_hash="test-only-hash",
            role="reviewer",
            is_active=True,
            email_verified=True,
        )
        new_reviewer = User(
            email=f"skin-reassign-new-{uuid4().hex}@example.test",
            password_hash="test-only-hash",
            role="reviewer",
            is_active=True,
            email_verified=True,
        )
        db.add_all([administrator, previous_reviewer, new_reviewer])
        db.flush()

        prediction = Prediction(
            user_id=administrator.id,
            modality="skin_image",
            status="pending",
        )
        db.add(prediction)
        db.flush()
        captured_at = datetime.now(timezone.utc)
        image_record = SkinImageAnalysis(
            prediction_id=prediction.id,
            object_key="private/reassignment-test",
            content_type="image/png",
            image_sha256="2" * 64,
            storage_status="stored",
            review_status="assigned",
            assigned_reviewer_id=previous_reviewer.id,
            assigned_by=administrator.id,
        )
        db.add_all([
            image_record,
            PredictionConsentEvent(
                prediction_id=prediction.id,
                purpose="skin_image_processing",
                action="granted",
                policy_version="v1",
                captured_at=captured_at,
            ),
            PredictionConsentEvent(
                prediction_id=prediction.id,
                purpose="skin_image_review",
                action="granted",
                policy_version="v1",
                captured_at=captured_at,
            ),
            CatalogReviewerScope(
                reviewer_id=previous_reviewer.id,
                scope_type="skin_image",
                scope_key=str(prediction.id),
                granted_by=administrator.id,
                grant_reason="Initial reviewer access approved.",
            ),
            CatalogReviewerScope(
                reviewer_id=new_reviewer.id,
                scope_type="skin_image",
                scope_key=str(prediction.id),
                granted_by=administrator.id,
                grant_reason="Replacement reviewer access approved.",
            ),
        ])
        db.commit()
        prediction_id = str(prediction.id)
        prediction_uuid = prediction.id
        previous_id = previous_reviewer.id
        new_id = new_reviewer.id
        admin_token = create_access_token(administrator.id)
        previous_token = create_access_token(previous_reviewer.id)
        new_token = create_access_token(new_reviewer.id)
    finally:
        db.close()

    assignment = client.post(
        f"/api/v1/skin-images/review/{prediction_id}/assign",
        headers={"Authorization": f"Bearer {admin_token}"},
        json={
            "reviewer_id": str(new_id),
            "reason": "Transfer to the replacement reviewer.",
        },
    )
    assert assignment.status_code == 200
    assert assignment.json()["reviewer_id"] == str(new_id)

    previous_headers = {"Authorization": f"Bearer {previous_token}"}
    previous_queue = client.get(
        "/api/v1/skin-images/review/queue",
        headers=previous_headers,
    )
    previous_image = client.get(
        f"/api/v1/skin-images/review/{prediction_id}/image",
        headers=previous_headers,
    )
    previous_events = client.get(
        f"/api/v1/skin-images/review/{prediction_id}/events",
        headers=previous_headers,
    )

    new_headers = {"Authorization": f"Bearer {new_token}"}
    new_queue = client.get(
        "/api/v1/skin-images/review/queue",
        headers=new_headers,
    )
    new_events = client.get(
        f"/api/v1/skin-images/review/{prediction_id}/events",
        headers=new_headers,
    )

    assert previous_queue.status_code == 200
    assert previous_queue.json() == []
    assert previous_image.status_code == 404
    assert previous_events.status_code == 404
    assert new_queue.status_code == 200
    assert [item["prediction_id"] for item in new_queue.json()] == [prediction_id]
    assert new_events.status_code == 200

    db = TestingSessionLocal()
    try:
        old_scope = db.query(CatalogReviewerScope).filter_by(
            reviewer_id=previous_id,
            scope_type="skin_image",
            scope_key=prediction_id,
        ).one()
        old_scope_event = db.query(CatalogReviewerScopeEvent).filter_by(
            scope_id=old_scope.id,
            event_type="revoked",
        ).one()
        current_image = db.query(SkinImageAnalysis).filter_by(
            prediction_id=prediction_uuid,
        ).one()
        assert old_scope.revoked_at is not None
        assert old_scope.revoke_reason
        assert old_scope_event.reason
        assert current_image.assigned_reviewer_id == new_id
        assignment_events = db.query(SkinImageReviewEvent).filter_by(
            prediction_id=prediction_uuid,
        ).order_by(SkinImageReviewEvent.created_at.asc()).all()
        assert any(
            event.event_type == "unassigned"
            and event.assigned_reviewer_id == previous_id
            for event in assignment_events
        )
        assert any(
            event.event_type == "reassigned"
            and event.assigned_reviewer_id == new_id
            for event in assignment_events
        )
    finally:
        db.close()


def test_admin_can_recover_pending_image_after_reviewer_deactivation(
    client: TestClient,
) -> None:
    """A pending image can be safely assigned to a newly authorized reviewer."""
    admin_headers = _admin_headers()
    db = TestingSessionLocal()
    try:
        # The test helper creates exactly one administrator for this test.
        administrator = db.query(User).filter_by(role="admin").one()
        reviewer = User(
            email=f"skin-recovery-reviewer-{uuid4().hex}@example.test",
            password_hash="test-only-hash",
            role="reviewer",
            is_active=True,
            email_verified=True,
        )
        db.add(reviewer)
        db.flush()
        prediction = Prediction(
            user_id=administrator.id,
            modality="skin_image",
            status="pending",
        )
        db.add(prediction)
        db.flush()
        captured_at = datetime.now(timezone.utc)
        db.add_all([
            SkinImageAnalysis(
                prediction_id=prediction.id,
                object_key="private/recovery-test",
                content_type="image/png",
                image_sha256="3" * 64,
                storage_status="stored",
                review_status="pending",
            ),
            PredictionConsentEvent(
                prediction_id=prediction.id,
                purpose="skin_image_processing",
                action="granted",
                policy_version="v1",
                captured_at=captured_at,
            ),
            PredictionConsentEvent(
                prediction_id=prediction.id,
                purpose="skin_image_review",
                action="granted",
                policy_version="v1",
                captured_at=captured_at,
            ),
            CatalogReviewerScope(
                reviewer_id=reviewer.id,
                scope_type="skin_image",
                scope_key=str(prediction.id),
                granted_by=administrator.id,
                grant_reason="Replacement reviewer explicitly authorized.",
            ),
        ])
        db.commit()
        prediction_id = str(prediction.id)
        reviewer_id = str(reviewer.id)
    finally:
        db.close()

    response = client.post(
        f"/api/v1/skin-images/review/{prediction_id}/assign",
        headers=admin_headers,
        json={
            "reviewer_id": reviewer_id,
            "reason": "Recover pending work after reviewer deactivation.",
        },
    )
    assert response.status_code == 200, response.text
    assert response.json()["reviewer_id"] == reviewer_id
    assert response.json()["review_status"] == "assigned"

    replacement_reviewer_headers = {
        "Authorization": f"Bearer {create_access_token(UUID(reviewer_id))}"
    }
    replacement_queue = client.get(
        "/api/v1/skin-images/review/queue",
        headers=replacement_reviewer_headers,
    )
    assert replacement_queue.status_code == 200, replacement_queue.text
    assert any(
        item["prediction_id"] == prediction_id
        and item["review_status"] == "assigned"
        for item in replacement_queue.json()
    )

    db = TestingSessionLocal()
    try:
        image_record = db.query(SkinImageAnalysis).filter_by(
            prediction_id=UUID(prediction_id),
        ).one()
        assert image_record.review_status == "assigned"
        assert image_record.assigned_reviewer_id == UUID(reviewer_id)
    finally:
        db.close()


def test_review_decision_is_terminal_and_audited_once(
    client: TestClient,
) -> None:
    """A completed technical review cannot be overwritten by a second decision."""
    db = TestingSessionLocal()
    try:
        administrator = User(
            email=f"skin-decision-admin-{uuid4().hex}@example.test",
            password_hash="test-only-hash",
            role="admin",
        )
        reviewer = User(
            email=f"skin-decision-reviewer-{uuid4().hex}@example.test",
            password_hash="test-only-hash",
            role="reviewer",
            is_active=True,
            email_verified=True,
        )
        db.add_all([administrator, reviewer])
        db.flush()
        prediction = Prediction(
            user_id=administrator.id,
            modality="skin_image",
            status="pending",
        )
        db.add(prediction)
        db.flush()
        captured_at = datetime.now(timezone.utc)
        db.add_all([
            SkinImageAnalysis(
                prediction_id=prediction.id,
                object_key="private/decision-test",
                content_type="image/png",
                image_sha256="3" * 64,
                storage_status="stored",
                review_status="assigned",
                assigned_reviewer_id=reviewer.id,
                assigned_by=administrator.id,
            ),
            PredictionConsentEvent(
                prediction_id=prediction.id,
                purpose="skin_image_processing",
                action="granted",
                policy_version="v1",
                captured_at=captured_at,
            ),
            PredictionConsentEvent(
                prediction_id=prediction.id,
                purpose="skin_image_review",
                action="granted",
                policy_version="v1",
                captured_at=captured_at,
            ),
            CatalogReviewerScope(
                reviewer_id=reviewer.id,
                scope_type="skin_image",
                scope_key=str(prediction.id),
                granted_by=administrator.id,
                grant_reason="Reviewer approved for technical assessment.",
            ),
        ])
        db.commit()
        prediction_id = str(prediction.id)
        prediction_uuid = prediction.id
        reviewer_token = create_access_token(reviewer.id)
        reviewer_uuid = reviewer.id
    finally:
        db.close()

    headers = {"Authorization": f"Bearer {reviewer_token}"}
    endpoint = f"/api/v1/skin-images/review/{prediction_id}/decision"
    first = client.post(
        endpoint,
        headers=headers,
        json={
            "outcome": "capture_adequate",
            "reason": "Image capture quality is adequate.",
        },
    )
    second = client.post(
        endpoint,
        headers=headers,
        json={
            "outcome": "unable_to_assess",
            "reason": "Attempt to overwrite completed review.",
        },
    )

    assert first.status_code == 200
    assert first.json()["review_status"] == "reviewed"
    assert first.json()["review_outcome"] == "capture_adequate"
    assert first.json()["clinical_interpretation_performed"] is False
    assert first.json()["disease_prediction_performed"] is False
    assert second.status_code == 409

    db = TestingSessionLocal()
    try:
        image_record = db.query(SkinImageAnalysis).filter_by(
            prediction_id=prediction_uuid,
        ).one()
        review_events = db.query(SkinImageReviewEvent).filter_by(
            prediction_id=prediction_uuid,
            event_type="reviewed",
        ).all()
        assert image_record.assigned_reviewer_id == reviewer_uuid
        assert image_record.review_status == "reviewed"
        assert image_record.review_outcome == "capture_adequate"
        assert len(review_events) == 1
        assert review_events[0].actor_id == reviewer_uuid
        assert review_events[0].reason == "Image capture quality is adequate."
    finally:
        db.close()

def test_review_decision_rejects_invalid_outcome_and_short_reason(
    client: TestClient,
) -> None:
    """Invalid review payloads must not mutate the review record or audit trail."""
    db = TestingSessionLocal()
    try:
        administrator = User(
            email=f"skin-invalid-admin-{uuid4().hex}@example.test",
            password_hash="test-only-hash",
            role="admin",
        )
        reviewer = User(
            email=f"skin-invalid-reviewer-{uuid4().hex}@example.test",
            password_hash="test-only-hash",
            role="reviewer",
            is_active=True,
            email_verified=True,
        )
        db.add_all([administrator, reviewer])
        db.flush()
        prediction = Prediction(
            user_id=administrator.id,
            modality="skin_image",
            status="pending",
        )
        db.add(prediction)
        db.flush()
        captured_at = datetime.now(timezone.utc)
        db.add_all([
            SkinImageAnalysis(
                prediction_id=prediction.id,
                object_key="private/invalid-decision-test",
                content_type="image/png",
                image_sha256="4" * 64,
                storage_status="stored",
                review_status="assigned",
                assigned_reviewer_id=reviewer.id,
                assigned_by=administrator.id,
            ),
            PredictionConsentEvent(
                prediction_id=prediction.id,
                purpose="skin_image_processing",
                action="granted",
                policy_version="v1",
                captured_at=captured_at,
            ),
            PredictionConsentEvent(
                prediction_id=prediction.id,
                purpose="skin_image_review",
                action="granted",
                policy_version="v1",
                captured_at=captured_at,
            ),
            CatalogReviewerScope(
                reviewer_id=reviewer.id,
                scope_type="skin_image",
                scope_key=str(prediction.id),
                granted_by=administrator.id,
                grant_reason="Reviewer approved for technical assessment.",
            ),
        ])
        db.commit()
        prediction_id = str(prediction.id)
        prediction_uuid = prediction.id
        reviewer_token = create_access_token(reviewer.id)
    finally:
        db.close()

    headers = {"Authorization": f"Bearer {reviewer_token}"}
    endpoint = f"/api/v1/skin-images/review/{prediction_id}/decision"
    invalid_outcome = client.post(
        endpoint,
        headers=headers,
        json={
            "outcome": "diagnose_melanoma",
            "reason": "This outcome is not a supported technical review.",
        },
    )
    short_reason = client.post(
        endpoint,
        headers=headers,
        json={
            "outcome": "capture_adequate",
            "reason": "bad",
        },
    )

    assert invalid_outcome.status_code == 422
    assert short_reason.status_code == 422

    db = TestingSessionLocal()
    try:
        image_record = db.query(SkinImageAnalysis).filter_by(
            prediction_id=prediction_uuid,
        ).one()
        review_events = db.query(SkinImageReviewEvent).filter_by(
            prediction_id=prediction_uuid,
            event_type="reviewed",
        ).all()
        assert image_record.review_status == "assigned"
        assert image_record.review_outcome is None
        assert image_record.reviewed_at is None
        assert review_events == []
    finally:
        db.close()

def test_review_audit_is_scoped_and_pagination_is_bounded(
    client: TestClient,
) -> None:
    """Reviewers see only related events; admins can page through all events."""
    db = TestingSessionLocal()
    try:
        reviewer = User(
            email=f"skin-audit-reviewer-{uuid4().hex}@example.test",
            password_hash="test-only-hash",
            role="reviewer",
            is_active=True,
            email_verified=True,
        )
        other_reviewer = User(
            email=f"skin-audit-other-{uuid4().hex}@example.test",
            password_hash="test-only-hash",
            role="reviewer",
            is_active=True,
            email_verified=True,
        )
        administrator = User(
            email=f"skin-audit-admin-{uuid4().hex}@example.test",
            password_hash="test-only-hash",
            role="admin",
        )
        patient = User(
            email=f"skin-audit-patient-{uuid4().hex}@example.test",
            password_hash="test-only-hash",
            role="patient",
        )
        db.add_all([reviewer, other_reviewer, administrator, patient])
        db.flush()

        prediction_ids = [uuid4(), uuid4(), uuid4(), uuid4()]
        image_ids = [uuid4(), uuid4(), uuid4(), uuid4()]
        db.add_all([
            SkinImageReviewEvent(
                prediction_id=prediction_ids[0],
                image_analysis_id=image_ids[0],
                event_type="assigned",
                actor_id=administrator.id,
                assigned_reviewer_id=reviewer.id,
                reason="Assigned to the requesting reviewer.",
            ),
            SkinImageReviewEvent(
                prediction_id=prediction_ids[1],
                image_analysis_id=image_ids[1],
                event_type="reviewed",
                actor_id=reviewer.id,
                assigned_reviewer_id=other_reviewer.id,
                outcome="capture_adequate",
                reason="Reviewer acted on an assigned review.",
            ),
            SkinImageReviewEvent(
                prediction_id=prediction_ids[2],
                image_analysis_id=image_ids[2],
                event_type="assigned",
                actor_id=administrator.id,
                assigned_reviewer_id=other_reviewer.id,
                reason="Assigned only to another reviewer.",
            ),
            SkinImageReviewEvent(
                prediction_id=prediction_ids[3],
                image_analysis_id=image_ids[3],
                event_type="unassigned",
                actor_id=patient.id,
                assigned_reviewer_id=other_reviewer.id,
                reason="Owner withdrew human-review consent.",
            ),
        ])
        db.commit()
        reviewer_token = create_access_token(reviewer.id)
        admin_token = create_access_token(administrator.id)
    finally:
        db.close()

    reviewer_headers = {"Authorization": f"Bearer {reviewer_token}"}
    admin_headers = {"Authorization": f"Bearer {admin_token}"}
    reviewer_audit = client.get(
        "/api/v1/skin-images/review/audit?limit=10&offset=0",
        headers=reviewer_headers,
    )
    admin_first_page = client.get(
        "/api/v1/skin-images/review/audit?limit=2&offset=0",
        headers=admin_headers,
    )
    admin_second_page = client.get(
        "/api/v1/skin-images/review/audit?limit=2&offset=2",
        headers=admin_headers,
    )
    admin_all_events = client.get(
        "/api/v1/skin-images/review/audit?limit=10&offset=0",
        headers=admin_headers,
    )
    invalid_limit = client.get(
        "/api/v1/skin-images/review/audit?limit=201",
        headers=admin_headers,
    )
    invalid_offset = client.get(
        "/api/v1/skin-images/review/audit?offset=-1",
        headers=admin_headers,
    )

    assert reviewer_audit.status_code == 200
    assert {item["prediction_id"] for item in reviewer_audit.json()} == {
        str(prediction_ids[0]),
        str(prediction_ids[1]),
    }
    assert len(reviewer_audit.json()) == 2
    # Reviewer audit results retain staff actor identities but redact
    # patient identities on owner-originated events.
    assert all(
        item["actor_identity"] is None and item["actor_id"] is None
        for item in reviewer_audit.json()
        if item["actor_role"] == "patient"
    )
    assert all(
        item["actor_identity"] is not None and item["actor_id"] is not None
        for item in reviewer_audit.json()
        if item["actor_role"] in {"admin", "reviewer"}
    )
    # Reviewer views only expose their own assignment identifier, never
    # another reviewer's stable UUID from a reassignment/history event.
    assert all(
        item["assigned_reviewer_id"] in {None, str(reviewer.id)}
        for item in reviewer_audit.json()
    )
    # Administrators retain complete actor and assignment identifiers.
    assert all(
        item["actor_id"] is not None
        for item in admin_all_events.json()
    )
    assert admin_first_page.status_code == 200
    assert len(admin_first_page.json()) == 2
    assert admin_second_page.status_code == 200
    assert len(admin_second_page.json()) == 2
    assert admin_all_events.status_code == 200
    assert any(
        item["actor_role"] == "patient"
        and item["event_type"] == "unassigned"
        for item in admin_all_events.json()
    )
    assert invalid_limit.status_code == 422
    assert invalid_offset.status_code == 422
    for item in reviewer_audit.json():
        assert "object_key" not in item
        assert "patient_email" not in item
        assert "image_bytes" not in item

def test_skin_image_storage_audit_events_reject_orm_updates_and_deletes(
    client: TestClient,
) -> None:
    """Normal ORM writes cannot rewrite or erase storage reconciliation history."""
    db = TestingSessionLocal()
    event_id = uuid4()
    original_reason = "Provider metadata confirmed no object exists."
    try:
        audit_event = SkinImageStorageEvent(
            id=event_id,
            image_analysis_id=uuid4(),
            operator_identity="admin@example.test",
            event_type="verified_absent",
            previous_status="unknown",
            resulting_status="failed",
            evidence_type="provider_head",
            reason=original_reason,
        )
        db.add(audit_event)
        db.commit()

        audit_event.reason = "Attempted audit rewrite."
        with pytest.raises(ValueError, match="audit events are immutable"):
            db.flush()
        db.rollback()

        persisted = db.get(SkinImageStorageEvent, event_id)
        assert persisted is not None
        assert persisted.reason == original_reason

        db.delete(persisted)
        with pytest.raises(ValueError, match="cannot be deleted"):
            db.flush()
        db.rollback()
        assert db.get(SkinImageStorageEvent, event_id) is not None
    finally:
        db.close()


def test_skin_image_intake_requires_each_separate_consent(
    client: TestClient,
) -> None:
    """No image bytes are accepted unless all three purpose-specific grants exist."""
    headers = _user_headers("patient")
    response = client.post(
        "/api/v1/skin-images/intake",
        headers=headers,
        files={"image": ("lesion.png", b"not-a-real-image", "image/png")},
        data={
            "processing_consent": "true",
            "history_consent": "true",
            "review_consent": "false",
            "processing_policy_version": "processing-v1",
            "history_policy_version": "history-v1",
            "review_policy_version": "review-v1",
        },
    )

    assert response.status_code == 422
    assert "Separate image-processing" in response.json()["detail"]

def test_skin_image_intake_returns_503_when_storage_initialization_fails(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Storage SDK/configuration failures are controlled and create no intake rows."""
    from types import SimpleNamespace

    import app.api.v1.skin_images as skin_images_module

    monkeypatch.setattr(
        skin_images_module,
        "get_settings",
        lambda: SimpleNamespace(skin_image_retention_days=30),
    )

    def fail_storage_initialization():
        raise RuntimeError("storage SDK configuration failed")

    monkeypatch.setattr(
        skin_images_module,
        "build_skin_image_storage",
        fail_storage_initialization,
    )

    image_buffer = BytesIO()
    Image.new("RGB", (32, 32), color="red").save(image_buffer, format="PNG")
    image_buffer.seek(0)
    response = client.post(
        "/api/v1/skin-images/intake",
        headers=_user_headers("patient"),
        files={"image": ("lesion.png", image_buffer.getvalue(), "image/png")},
        data={
            "processing_consent": "true",
            "history_consent": "true",
            "review_consent": "true",
            "processing_policy_version": "processing-v1",
            "history_policy_version": "history-v1",
            "review_policy_version": "review-v1",
        },
    )

    assert response.status_code == 503
    assert "Private image storage is unavailable" in response.json()["detail"]
    db = TestingSessionLocal()
    try:
        assert db.query(Prediction).count() == 0
        assert db.query(SkinImageAnalysis).count() == 0
    finally:
        db.close()


def test_skin_image_model_status_reports_inference_unavailable(
    client: TestClient,
) -> None:
    """Clients must not present image intake as an active disease classifier."""
    response = client.get("/api/v1/skin-images/model-status")

    assert response.status_code == 200
    body = response.json()
    assert body["inference_available"] is False
    assert body["model_configured"] is False
    assert body["disease_prediction_performed"] is False
    assert body["clinical_validation_status"] == "not_established"
    assert body["human_review_required"] is True
    assert body["image_intake_configured"] is False
    assert body["image_retention_days"] is None
    assert "not configured" in body["message"]

@pytest.mark.parametrize(
    ("bucket", "region"),
    [
        (" ", "us-east-1"),
        ("medpredict-private", "  "),
        ("", "us-east-1"),
        ("medpredict-private", ""),
    ],
)
def test_skin_image_model_status_rejects_blank_storage_configuration(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    bucket: str,
    region: str,
) -> None:
    """Capability status must match the storage factory's nonblank config gate."""
    from types import SimpleNamespace

    import app.api.v1.skin_images as skin_images_module

    monkeypatch.setattr(
        skin_images_module,
        "get_settings",
        lambda: SimpleNamespace(
            skin_image_s3_bucket=bucket,
            skin_image_s3_region=region,
            skin_image_retention_days=30,
        ),
    )

    response = client.get("/api/v1/skin-images/model-status")

    assert response.status_code == 200
    assert response.json()["image_intake_configured"] is False
    assert response.json()["image_retention_days"] is None


@pytest.mark.parametrize(
    ("encryption", "kms_key_id", "endpoint_url"),
    [
        ("INVALID", None, None),
        ("aws:kms", None, None),
        ("AES256", "unexpected-key", None),
        ("AES256", None, "http://localhost:9000"),
    ],
)
def test_skin_image_model_status_rejects_unsafe_storage_options(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    encryption: str,
    kms_key_id: str | None,
    endpoint_url: str | None,
) -> None:
    from types import SimpleNamespace

    import app.api.v1.skin_images as skin_images_module

    monkeypatch.setattr(
        skin_images_module,
        "get_settings",
        lambda: SimpleNamespace(
            skin_image_s3_bucket="private-medipredict",
            skin_image_s3_region="ap-south-1",
            skin_image_retention_days=30,
            skin_image_s3_encryption=encryption,
            skin_image_s3_kms_key_id=kms_key_id,
            skin_image_s3_endpoint_url=endpoint_url,
        ),
    )

    response = client.get("/api/v1/skin-images/model-status")

    assert response.status_code == 200
    assert response.json()["image_intake_configured"] is False
    assert response.json()["image_retention_days"] is None


def test_owner_review_status_is_private_and_reports_only_non_diagnostic_states(
    client: TestClient,
) -> None:
    """Owner status is scoped and never exposes reviewer, storage or diagnostic data."""
    db = TestingSessionLocal()
    try:
        owner = User(
            email=f"skin-status-owner-{uuid4().hex}@example.test",
            password_hash="test-only-hash",
            role="patient",
        )
        other_user = User(
            email=f"skin-status-other-{uuid4().hex}@example.test",
            password_hash="test-only-hash",
            role="patient",
        )
        reviewer = User(
            email=f"skin-status-reviewer-{uuid4().hex}@example.test",
            password_hash="test-only-hash",
            role="reviewer",
            is_active=True,
            email_verified=True,
        )
        db.add_all([owner, other_user, reviewer])
        db.flush()
        prediction = Prediction(
            user_id=owner.id,
            modality="skin_image",
            status="pending",
        )
        db.add(prediction)
        db.flush()
        captured_at = datetime.now(timezone.utc)
        image_record = SkinImageAnalysis(
            prediction_id=prediction.id,
            object_key="private/owner-status-test",
            content_type="image/png",
            image_sha256="5" * 64,
            storage_status="stored",
            review_status="pending",
        )
        db.add(image_record)
        db.add_all([
            PredictionConsentEvent(
                prediction_id=prediction.id,
                purpose="skin_image_processing",
                action="granted",
                policy_version="v1",
                captured_at=captured_at,
            ),
            PredictionConsentEvent(
                prediction_id=prediction.id,
                purpose="skin_image_review",
                action="granted",
                policy_version="v1",
                captured_at=captured_at,
            ),
        ])
        db.commit()
        prediction_id = str(prediction.id)
        owner_headers = {"Authorization": f"Bearer {create_access_token(owner.id)}"}
        other_headers = {"Authorization": f"Bearer {create_access_token(other_user.id)}"}
        reviewer_id = reviewer.id
        image_id = image_record.id
    finally:
        db.close()

    endpoint = f"/api/v1/skin-images/{prediction_id}/review-status"
    unauthenticated_view = client.get(endpoint)
    forbidden_owner_view = client.get(endpoint, headers=other_headers)
    malformed_reference = client.get(
        "/api/v1/skin-images/not-a-uuid/review-status",
        headers=owner_headers,
    )
    assert unauthenticated_view.status_code == 401
    assert forbidden_owner_view.status_code == 404
    assert malformed_reference.status_code == 404

    def assert_safe_status(expected: str) -> dict:
        response = client.get(endpoint, headers=owner_headers)
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["prediction_id"] == prediction_id
        assert body["status"] == expected
        assert body["clinical_interpretation_performed"] is False
        assert body["disease_prediction_performed"] is False
        assert not {
            "object_key", "image_bytes", "image_sha256", "assigned_reviewer_id",
            "reviewer_id", "reviewer_email", "review_outcome", "confidence",
            "predicted_class", "audit_events",
        }.intersection(body)
        return body

    assert_safe_status("awaiting_review")

    db = TestingSessionLocal()
    try:
        image_record = db.get(SkinImageAnalysis, image_id)
        assert image_record is not None
        image_record.review_status = "assigned"
        image_record.assigned_reviewer_id = reviewer_id
        image_record.assigned_at = datetime.now(timezone.utc)
        db.commit()
    finally:
        db.close()
    assert_safe_status("assigned")

    db = TestingSessionLocal()
    try:
        image_record = db.get(SkinImageAnalysis, image_id)
        assert image_record is not None
        image_record.review_status = "reviewed"
        image_record.review_outcome = "capture_adequate"
        image_record.reviewed_at = datetime.now(timezone.utc)
        db.commit()
    finally:
        db.close()
    assert_safe_status("reviewed")

    db = TestingSessionLocal()
    try:
        image_record = db.get(SkinImageAnalysis, image_id)
        assert image_record is not None
        image_record.review_status = "unable_to_assess"
        image_record.review_outcome = "unable_to_assess"
        image_record.reviewed_at = datetime.now(timezone.utc)
        db.commit()
    finally:
        db.close()
    assert_safe_status("unable_to_assess")

    db = TestingSessionLocal()
    try:
        image_record = db.get(SkinImageAnalysis, image_id)
        assert image_record is not None
        image_record.storage_status = "failed"
        db.commit()
    finally:
        db.close()
    assert_safe_status("submission_unavailable")

    db = TestingSessionLocal()
    try:
        image_record = db.get(SkinImageAnalysis, image_id)
        assert image_record is not None
        image_record.storage_status = "stored"
        db.add(PredictionConsentEvent(
            prediction_id=UUID(prediction_id),
            purpose="skin_image_review",
            action="revoked",
            policy_version="v1",
            captured_at=datetime.now(timezone.utc),
        ))
        db.commit()
    finally:
        db.close()
    assert_safe_status("review_access_withdrawn")

def test_consent_withdrawal_after_completed_review_blocks_future_reviewer_access(
    client: TestClient,
) -> None:
    """Withdrawal hides the result from the owner and preserves audit history."""
    db = TestingSessionLocal()
    try:
        owner = User(
            email=f"skin-post-review-owner-{uuid4().hex}@example.test",
            password_hash="test-only-hash",
            role="patient",
        )
        reviewer = User(
            email=f"skin-post-review-reviewer-{uuid4().hex}@example.test",
            password_hash="test-only-hash",
            role="reviewer",
            is_active=True,
            email_verified=True,
        )
        db.add_all([owner, reviewer])
        db.flush()
        prediction = Prediction(
            user_id=owner.id,
            modality="skin_image",
            status="pending",
        )
        db.add(prediction)
        db.flush()
        captured_at = datetime.now(timezone.utc)
        db.add_all([
            SkinImageAnalysis(
                prediction_id=prediction.id,
                object_key="private/post-review-withdrawal",
                content_type="image/png",
                image_sha256="3" * 64,
                storage_status="stored",
                review_status="assigned",
                assigned_reviewer_id=reviewer.id,
            ),
            PredictionConsentEvent(
                prediction_id=prediction.id,
                purpose="skin_image_processing",
                action="granted",
                policy_version="v1",
                captured_at=captured_at,
            ),
            PredictionConsentEvent(
                prediction_id=prediction.id,
                purpose="skin_image_review",
                action="granted",
                policy_version="v1",
                captured_at=captured_at,
            ),
            CatalogReviewerScope(
                reviewer_id=reviewer.id,
                scope_type="skin_image",
                scope_key=str(prediction.id),
                granted_by=owner.id,
                grant_reason="Owner approved this exact image review.",
            ),
        ])
        db.commit()
        prediction_id = str(prediction.id)
        prediction_uuid = prediction.id
        owner_headers = {
            "Authorization": f"Bearer {create_access_token(owner.id)}"
        }
        reviewer_headers = {
            "Authorization": f"Bearer {create_access_token(reviewer.id)}"
        }
        reviewer_id = reviewer.id
    finally:
        db.close()

    decision = client.post(
        f"/api/v1/skin-images/review/{prediction_id}/decision",
        headers=reviewer_headers,
        json={
            "outcome": "capture_adequate",
            "reason": "The image is sufficiently clear for this limited technical check.",
        },
    )
    assert decision.status_code == 200
    assert decision.json()["review_status"] == "reviewed"
    assert decision.json()["clinical_interpretation_performed"] is False
    assert decision.json()["disease_prediction_performed"] is False

    withdrawal = client.post(
        f"/api/v1/skin-images/{prediction_id}/revoke-review-consent",
        headers=owner_headers,
    )
    assert withdrawal.status_code == 200
    assert withdrawal.json()["reviewer_access_revoked"] is True

    owner_status = client.get(
        f"/api/v1/skin-images/{prediction_id}/review-status",
        headers=owner_headers,
    )
    assert owner_status.status_code == 200
    assert owner_status.json()["status"] == "review_access_withdrawn"
    assert owner_status.json()["clinical_interpretation_performed"] is False
    assert owner_status.json()["disease_prediction_performed"] is False
    assert "review_outcome" not in owner_status.json()
    assert "reviewer_id" not in owner_status.json()

    reviewer_image = client.get(
        f"/api/v1/skin-images/review/{prediction_id}/image",
        headers=reviewer_headers,
    )
    reviewer_events = client.get(
        f"/api/v1/skin-images/review/{prediction_id}/events",
        headers=reviewer_headers,
    )
    assert reviewer_image.status_code == 404
    assert reviewer_events.status_code == 403

    db = TestingSessionLocal()
    try:
        image_record = db.query(SkinImageAnalysis).filter_by(
            prediction_id=prediction_uuid,
        ).one()
        assert image_record.review_status == "reviewed"
        assert image_record.review_outcome == "capture_adequate"
        scope = db.query(CatalogReviewerScope).filter_by(
            reviewer_id=reviewer_id,
            scope_type="skin_image",
            scope_key=prediction_id,
        ).one()
        assert scope.revoked_at is not None
        retained_decision = db.query(SkinImageReviewEvent).filter_by(
            prediction_id=prediction_uuid,
            event_type="reviewed",
            outcome="capture_adequate",
        ).one()
        assert retained_decision is not None
    finally:
        db.close()

def test_consent_withdrawal_revokes_stale_scope_when_image_metadata_is_missing(
    client: TestClient,
) -> None:
    """Missing image metadata must not leave an active reviewer authorization."""
    db = TestingSessionLocal()
    try:
        owner = User(
            email=f"skin-missing-meta-owner-{uuid4().hex}@example.test",
            password_hash="test-only-hash",
            role="patient",
        )
        reviewer = User(
            email=f"skin-missing-meta-reviewer-{uuid4().hex}@example.test",
            password_hash="test-only-hash",
            role="reviewer",
            is_active=True,
            email_verified=True,
        )
        db.add_all([owner, reviewer])
        db.flush()
        prediction = Prediction(
            user_id=owner.id,
            modality="skin_image",
            status="pending",
        )
        db.add(prediction)
        db.flush()
        prediction_id = str(prediction.id)
        prediction_uuid = prediction.id
        reviewer_id = reviewer.id
        db.add_all([
            PredictionConsentEvent(
                prediction_id=prediction.id,
                purpose="skin_image_review",
                action="granted",
                policy_version="v1",
                captured_at=datetime.now(timezone.utc),
            ),
            CatalogReviewerScope(
                reviewer_id=reviewer.id,
                scope_type="skin_image",
                scope_key=prediction_id,
                granted_by=owner.id,
                grant_reason="Historical exact-image authorization.",
            ),
        ])
        db.commit()
        owner_headers = {
            "Authorization": f"Bearer {create_access_token(owner.id)}"
        }
    finally:
        db.close()

    response = client.post(
        f"/api/v1/skin-images/{prediction_id}/revoke-review-consent",
        headers=owner_headers,
    )
    assert response.status_code == 200
    assert response.json()["consent_status"] == "revoked"
    assert response.json()["reviewer_access_revoked"] is True

    db = TestingSessionLocal()
    try:
        scope = db.query(CatalogReviewerScope).filter_by(
            reviewer_id=reviewer_id,
            scope_type="skin_image",
            scope_key=str(prediction_uuid),
        ).one()
        assert scope.revoked_at is not None
        assert scope.revoked_by is not None
        assert scope.revoke_reason == "Image owner revoked human-review consent."
        event = db.query(CatalogReviewerScopeEvent).filter_by(
            scope_id=scope.id,
            event_type="revoked",
        ).one()
        assert event.reason == "Image owner revoked human-review consent."
    finally:
        db.close()



def test_admin_storage_audit_history_is_read_only_and_redacted(
    client: TestClient,
) -> None:
    """Admins can inspect reconciliation events without patient/storage secrets."""
    admin_headers = _admin_headers()
    image_id = uuid4()
    db = TestingSessionLocal()
    try:
        db.add_all([
            SkinImageStorageEvent(
                image_analysis_id=image_id,
                operator_identity="admin@example.test",
                event_type="verified_present",
                previous_status="unknown",
                resulting_status="stored",
                evidence_type="provider_checksum_match",
                reason="Provider metadata and checksum were independently verified.",
            ),
            SkinImageStorageEvent(
                image_analysis_id=uuid4(),
                operator_identity="ops@example.test",
                event_type="manual_hold",
                previous_status="pending_upload",
                resulting_status="unknown",
                evidence_type="upload_completion_unconfirmed",
                reason="Upload completion remains uncertain; automatic cleanup blocked.",
            ),
        ])
        db.commit()
    finally:
        db.close()

    unauthenticated = client.get("/api/v1/admin/skin-image-storage/history")
    history = client.get(
        "/api/v1/admin/skin-image-storage/history?limit=1",
        headers=admin_headers,
    )
    second_page = client.get(
        "/api/v1/admin/skin-image-storage/history?limit=1&offset=1",
        headers=admin_headers,
    )
    invalid_limit = client.get(
        "/api/v1/admin/skin-image-storage/history?limit=201",
        headers=admin_headers,
    )
    invalid_offset = client.get(
        "/api/v1/admin/skin-image-storage/history?offset=-1",
        headers=admin_headers,
    )

    assert unauthenticated.status_code == 401
    assert history.status_code == 200
    assert second_page.status_code == 200
    assert len(history.json()) == 1
    assert len(second_page.json()) == 1
    assert history.json()[0]["image_record_id"] != second_page.json()[0]["image_record_id"]
    assert invalid_limit.status_code == 422
    assert invalid_offset.status_code == 422
    for item in history.json() + second_page.json():
        assert item["operator_identity"]
        assert len(item["reason"]) >= 8
        assert not {
            "patient_id", "user_id", "prediction_id", "object_key",
            "image_sha256", "image_bytes",
        }.intersection(item)


@pytest.mark.parametrize(
    ("verified_present", "expected_status", "expected_event"),
    [
        (True, "stored", "verified_present"),
        (False, "unknown", "verified_absent"),
    ],
)
def test_admin_reconciliation_only_marks_upload_stored_on_positive_integrity_match(
    client: TestClient,
    monkeypatch,
    verified_present: bool,
    expected_status: str,
    expected_event: str,
) -> None:
    from app.api.v1 import admin as admin_routes

    db = TestingSessionLocal()
    try:
        patient = User(
            email=f"reconcile-patient-{uuid4().hex}@example.test",
            password_hash="test-only-hash",
            role="patient",
        )
        db.add(patient)
        db.flush()
        prediction = Prediction(user_id=patient.id, modality="skin_image")
        db.add(prediction)
        db.flush()
        image = SkinImageAnalysis(
            prediction_id=prediction.id,
            object_key=f"skin-images/{uuid4().hex}.jpg",
            content_type="image/jpeg",
            image_sha256="a" * 64,
            storage_status="unknown",
        )
        db.add(image)
        db.commit()
        image_id = image.id
    finally:
        db.close()

    class FakeVerificationStorage:
        def verify_private(self, object_key, *, expected_sha256, expected_content_type):
            assert object_key.startswith("skin-images/")
            assert expected_sha256 == "a" * 64
            assert expected_content_type == "image/jpeg"
            return verified_present

    monkeypatch.setattr(
        admin_routes, "build_skin_image_storage", lambda: FakeVerificationStorage()
    )
    response = client.post(
        f"/api/v1/admin/skin-image-storage/{image_id}/verify",
        headers=_admin_headers(),
        params={"reason": "Operator checked upload storage state."},
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["storage_status"] == expected_status
    assert payload["verified_present"] is verified_present
    assert payload["automatic_cleanup_blocked"] is (not verified_present)

    db = TestingSessionLocal()
    try:
        refreshed = db.get(SkinImageAnalysis, image_id)
        assert refreshed is not None
        assert refreshed.storage_status == expected_status
        event = db.query(SkinImageStorageEvent).filter_by(
            image_analysis_id=image_id
        ).one()
        assert event.event_type == expected_event
        assert event.previous_status == "unknown"
        assert event.resulting_status == expected_status
        assert event.operator_identity
        assert event.reason == "Operator checked upload storage state."
        assert event.evidence_type == (
            "s3_head_sha256_content_type_size_encryption"
            if verified_present
            else "s3_head_not_found_observation"
        )
    finally:
        db.close()



def test_admin_reconciliation_cannot_reverify_a_resolved_image_or_duplicate_audit(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A resolved upload leaves the unresolved queue and cannot append duplicate verification events."""
    from app.api.v1 import admin as admin_routes

    db = TestingSessionLocal()
    try:
        patient = User(
            email=f"reconcile-repeat-{uuid4().hex}@example.test",
            password_hash="test-only-hash",
            role="patient",
        )
        db.add(patient)
        db.flush()
        prediction = Prediction(user_id=patient.id, modality="skin_image")
        db.add(prediction)
        db.flush()
        image = SkinImageAnalysis(
            prediction_id=prediction.id,
            object_key=f"skin-images/{uuid4().hex}.jpg",
            content_type="image/jpeg",
            image_sha256="f" * 64,
            storage_status="unknown",
        )
        db.add(image)
        db.commit()
        image_id = image.id
    finally:
        db.close()

    class PresentStorage:
        calls = 0

        def verify_private(self, object_key, *, expected_sha256, expected_content_type):
            self.calls += 1
            assert expected_sha256 == "f" * 64
            assert expected_content_type == "image/jpeg"
            return True

    storage = PresentStorage()
    monkeypatch.setattr(admin_routes, "build_skin_image_storage", lambda: storage)
    headers = _admin_headers()
    params = {"reason": "Operator verified the private object metadata."}

    first = client.post(
        f"/api/v1/admin/skin-image-storage/{image_id}/verify",
        headers=headers,
        params=params,
    )
    second = client.post(
        f"/api/v1/admin/skin-image-storage/{image_id}/verify",
        headers=headers,
        params=params,
    )

    assert first.status_code == 200
    assert first.json()["storage_status"] == "stored"
    assert second.status_code == 404
    assert storage.calls == 1

    db = TestingSessionLocal()
    try:
        image = db.get(SkinImageAnalysis, image_id)
        assert image is not None
        assert image.storage_status == "stored"
        events = db.query(SkinImageStorageEvent).filter_by(
            image_analysis_id=image_id
        ).all()
        assert len(events) == 1
        assert events[0].event_type == "verified_present"
    finally:
        db.close()


def test_admin_reconciliation_rejects_short_reason_without_mutation(
    client: TestClient,
) -> None:
    db = TestingSessionLocal()
    try:
        patient = User(
            email=f"reconcile-reason-{uuid4().hex}@example.test",
            password_hash="test-only-hash",
            role="patient",
        )
        db.add(patient)
        db.flush()
        prediction = Prediction(user_id=patient.id, modality="skin_image")
        db.add(prediction)
        db.flush()
        image = SkinImageAnalysis(
            prediction_id=prediction.id,
            object_key=f"skin-images/{uuid4().hex}.jpg",
            content_type="image/jpeg",
            image_sha256="b" * 64,
            storage_status="pending_upload",
        )
        db.add(image)
        db.commit()
        image_id = image.id
    finally:
        db.close()

    response = client.post(
        f"/api/v1/admin/skin-image-storage/{image_id}/verify",
        headers=_admin_headers(),
        params={"reason": "short"},
    )
    assert response.status_code == 422
    db = TestingSessionLocal()
    try:
        refreshed = db.get(SkinImageAnalysis, image_id)
        assert refreshed is not None
        assert refreshed.storage_status == "pending_upload"
        assert db.query(SkinImageStorageEvent).filter_by(
            image_analysis_id=image_id
        ).count() == 0
    finally:
        db.close()


@pytest.mark.parametrize(
    ("failure", "expected_status"),
    [
        ("integrity", 409),
        ("unavailable", 503),
    ],
)
def test_admin_reconciliation_fails_closed_without_changing_unresolved_state(
    client: TestClient,
    monkeypatch,
    failure: str,
    expected_status: int,
) -> None:
    from app.api.v1 import admin as admin_routes
    from app.services.skin_image_storage import SkinImageStorageIntegrityError

    db = TestingSessionLocal()
    try:
        patient = User(
            email=f"reconcile-failure-{uuid4().hex}@example.test",
            password_hash="test-only-hash",
            role="patient",
        )
        db.add(patient)
        db.flush()
        prediction = Prediction(user_id=patient.id, modality="skin_image")
        db.add(prediction)
        db.flush()
        image = SkinImageAnalysis(
            prediction_id=prediction.id,
            object_key=f"skin-images/{uuid4().hex}.jpg",
            content_type="image/jpeg",
            image_sha256="d" * 64,
            storage_status="pending_upload",
        )
        db.add(image)
        db.commit()
        image_id = image.id
    finally:
        db.close()

    class FailingVerificationStorage:
        def verify_private(self, object_key, *, expected_sha256, expected_content_type):
            if failure == "integrity":
                raise SkinImageStorageIntegrityError("metadata mismatch")
            raise RuntimeError("storage unavailable")

    monkeypatch.setattr(
        admin_routes,
        "build_skin_image_storage",
        lambda: FailingVerificationStorage(),
    )
    response = client.post(
        f"/api/v1/admin/skin-image-storage/{image_id}/verify",
        headers=_admin_headers(),
        params={"reason": "Operator reviewed storage verification failure."},
    )

    assert response.status_code == expected_status
    db = TestingSessionLocal()
    try:
        refreshed = db.get(SkinImageAnalysis, image_id)
        assert refreshed is not None
        assert refreshed.storage_status == "pending_upload"
        assert db.query(SkinImageStorageEvent).filter_by(
            image_analysis_id=image_id
        ).count() == 0
    finally:
        db.close()


def test_non_admin_cannot_reconcile_unresolved_image_upload(
    client: TestClient,
) -> None:
    db = TestingSessionLocal()
    try:
        patient = User(
            email=f"reconcile-auth-{uuid4().hex}@example.test",
            password_hash="test-only-hash",
            role="patient",
        )
        db.add(patient)
        db.flush()
        prediction = Prediction(user_id=patient.id, modality="skin_image")
        db.add(prediction)
        db.flush()
        image = SkinImageAnalysis(
            prediction_id=prediction.id,
            object_key=f"skin-images/{uuid4().hex}.jpg",
            content_type="image/jpeg",
            image_sha256="e" * 64,
            storage_status="unknown",
        )
        db.add(image)
        db.commit()
        image_id = image.id
    finally:
        db.close()

    response = client.post(
        f"/api/v1/admin/skin-image-storage/{image_id}/verify",
        headers=_user_headers("patient"),
        params={"reason": "Patient cannot perform admin reconciliation."},
    )
    assert response.status_code == 403

def test_storage_readiness_never_enables_skin_disease_inference(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A ready private image store must not be confused with an enabled classifier."""
    from types import SimpleNamespace

    import app.api.v1.skin_images as skin_images_module

    monkeypatch.setattr(
        skin_images_module,
        "get_settings",
        lambda: SimpleNamespace(
            skin_image_s3_bucket="private-medipredict",
            skin_image_s3_region="ap-south-1",
            skin_image_retention_days=30,
            skin_image_s3_encryption="AES256",
            skin_image_s3_kms_key_id=None,
            skin_image_s3_endpoint_url=None,
        ),
    )

    response = client.get("/api/v1/skin-images/model-status")

    assert response.status_code == 200
    body = response.json()
    assert body["image_intake_configured"] is True
    assert body["image_retention_days"] == 30
    assert body["inference_available"] is False
    assert body["model_configured"] is False
    assert body["disease_prediction_performed"] is False
    assert body["clinical_validation_status"] == "not_established"



def _create_active_patient_for_intake() -> tuple[str, UUID]:
    """Create an active patient and return its bearer token and database ID."""
    db = TestingSessionLocal()
    try:
        patient = User(
            email=f"skin-intake-upload-{uuid4().hex}@example.test",
            password_hash="test-only-hash",
            role="patient",
            is_active=True,
            email_verified=True,
        )
        db.add(patient)
        db.commit()
        return create_access_token(patient.id), patient.id
    finally:
        db.close()


def _valid_skin_image_upload() -> tuple[str, bytes, str]:
    output = BytesIO()
    with Image.new("RGB", (256, 256), (110, 80, 70)) as source:
        source.save(output, format="PNG")
    return "skin.png", output.getvalue(), "image/png"


def _skin_image_consent_form() -> dict[str, str]:
    return {
        "processing_consent": "true",
        "history_consent": "true",
        "review_consent": "true",
        "processing_policy_version": "processing-v1",
        "history_policy_version": "history-v1",
        "review_policy_version": "review-v1",
    }


def test_skin_image_intake_persists_stored_state_after_private_upload(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A confirmed private PUT is reflected in the row and safe API response."""
    from types import SimpleNamespace

    import app.api.v1.skin_images as skin_images_module

    token, patient_id = _create_active_patient_for_intake()
    monkeypatch.setattr(
        skin_images_module,
        "get_settings",
        lambda: SimpleNamespace(skin_image_retention_days=30),
    )

    class SuccessfulPrivateStorage:
        def __init__(self) -> None:
            self.uploads: list[tuple[str, bytes, str]] = []

        def put_private(self, object_key: str, content: bytes, content_type: str) -> None:
            self.uploads.append((object_key, content, content_type))

    storage = SuccessfulPrivateStorage()
    monkeypatch.setattr(skin_images_module, "build_skin_image_storage", lambda: storage)
    filename, content, content_type = _valid_skin_image_upload()

    response = client.post(
        "/api/v1/skin-images/intake",
        headers={"Authorization": f"Bearer {token}"},
        files={"image": (filename, content, content_type)},
        data=_skin_image_consent_form(),
    )

    assert response.status_code == 201
    body = response.json()
    assert body["storage_status"] == "stored"
    assert body["disease_prediction_performed"] is False
    assert body["clinical_interpretation_performed"] is False
    assert "object_key" not in body
    assert len(storage.uploads) == 1
    assert storage.uploads[0][1]
    assert storage.uploads[0][2] == "image/png"

    db = TestingSessionLocal()
    try:
        prediction = db.query(Prediction).filter_by(
            id=UUID(body["prediction_id"]), user_id=patient_id
        ).one()
        image_record = db.query(SkinImageAnalysis).filter_by(
            prediction_id=prediction.id
        ).one()
        assert image_record.storage_status == "stored"
        assert image_record.retention_expires_at is not None
        assert image_record.object_key not in str(body)
        consent_actions = db.query(PredictionConsentEvent).filter_by(
            prediction_id=prediction.id
        ).all()
        assert {(event.purpose, event.action) for event in consent_actions} == {
            ("skin_image_processing", "granted"),
            ("skin_image_history", "granted"),
            ("skin_image_review", "granted"),
        }
    finally:
        db.close()


def test_skin_image_intake_keeps_unknown_state_when_private_put_times_out(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A timed-out PUT may finish remotely, so cleanup must remain blocked."""
    from types import SimpleNamespace

    import app.api.v1.skin_images as skin_images_module

    token, patient_id = _create_active_patient_for_intake()
    monkeypatch.setattr(
        skin_images_module,
        "get_settings",
        lambda: SimpleNamespace(skin_image_retention_days=30),
    )

    class TimedOutPrivateStorage:
        def put_private(self, object_key: str, content: bytes, content_type: str) -> None:
            raise TimeoutError("simulated provider response timeout")

    monkeypatch.setattr(
        skin_images_module,
        "build_skin_image_storage",
        lambda: TimedOutPrivateStorage(),
    )
    filename, content, content_type = _valid_skin_image_upload()

    response = client.post(
        "/api/v1/skin-images/intake",
        headers={"Authorization": f"Bearer {token}"},
        files={"image": (filename, content, content_type)},
        data=_skin_image_consent_form(),
    )

    assert response.status_code == 503
    assert "unknown" in response.json()["detail"].lower()
    assert "object_key" not in response.json()

    db = TestingSessionLocal()
    try:
        prediction = db.query(Prediction).filter_by(user_id=patient_id).one()
        image_record = db.query(SkinImageAnalysis).filter_by(
            prediction_id=prediction.id
        ).one()
        assert image_record.storage_status == "unknown"
        assert image_record.retention_expires_at is not None
        # Unresolved provider outcomes are deliberately excluded from automatic
        # retention deletion until an administrator reconciles the object.
        from app.services.prediction_history import list_expired_skin_image_records

        assert list_expired_skin_image_records(
            db,
            as_of=datetime.now(timezone.utc) + timedelta(days=31),
            limit=10,
        ) == []
        consent_actions = db.query(PredictionConsentEvent).filter_by(
            prediction_id=prediction.id
        ).all()
        assert {(event.purpose, event.action) for event in consent_actions} == {
            ("skin_image_processing", "granted"),
            ("skin_image_history", "granted"),
            ("skin_image_review", "granted"),
        }
    finally:
        db.close()


def test_skin_image_intake_marks_unknown_after_ambiguous_database_confirmation(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Even a committed-but-unacknowledged DB write must become unresolved."""
    from types import SimpleNamespace

    from sqlalchemy.orm import Session as SQLAlchemySession

    import app.api.v1.skin_images as skin_images_module

    token, patient_id = _create_active_patient_for_intake()
    monkeypatch.setattr(
        skin_images_module,
        "get_settings",
        lambda: SimpleNamespace(skin_image_retention_days=30),
    )

    class SuccessfulPrivateStorage:
        def __init__(self) -> None:
            self.deleted: list[str] = []

        def put_private(self, object_key: str, content: bytes, content_type: str) -> None:
            return None

        def delete_private(self, object_key: str) -> None:
            self.deleted.append(object_key)

    storage = SuccessfulPrivateStorage()
    monkeypatch.setattr(skin_images_module, "build_skin_image_storage", lambda: storage)

    original_commit = SQLAlchemySession.commit
    original_dependency = app.dependency_overrides[get_db]

    def commit_with_ambiguous_second_result(session):
        # The upload rate limiter commits its own counter before any image row
        # exists. Count only commits that actually touch SkinImageAnalysis so
        # this fault injection continues to target the storage-confirmation write.
        image_write = any(
            isinstance(item, SkinImageAnalysis)
            for item in (*session.new, *session.dirty)
        )
        if session.info.get("simulate_ambiguous_image_confirmation") and image_write:
            count = session.info.get("image_confirmation_commit_count", 0) + 1
            session.info["image_confirmation_commit_count"] = count
            if count == 2:
                # Simulate PostgreSQL committing the state while the client
                # loses the acknowledgement and receives an exception.
                original_commit(session)
                raise RuntimeError("simulated lost database commit acknowledgement")
        return original_commit(session)

    def override_get_db():
        db = TestingSessionLocal()
        db.info["simulate_ambiguous_image_confirmation"] = True
        try:
            yield db
        finally:
            db.close()

    monkeypatch.setattr(SQLAlchemySession, "commit", commit_with_ambiguous_second_result)
    app.dependency_overrides[get_db] = override_get_db
    try:
        filename, content, content_type = _valid_skin_image_upload()
        response = client.post(
            "/api/v1/skin-images/intake",
            headers={"Authorization": f"Bearer {token}"},
            files={"image": (filename, content, content_type)},
            data=_skin_image_consent_form(),
        )
    finally:
        app.dependency_overrides[get_db] = original_dependency

    assert response.status_code == 503
    assert "confirmation failed" in response.json()["detail"].lower()
    assert len(storage.deleted) == 1

    db = TestingSessionLocal()
    try:
        prediction = db.query(Prediction).filter_by(user_id=patient_id).one()
        image_record = db.query(SkinImageAnalysis).filter_by(
            prediction_id=prediction.id
        ).one()
        assert image_record.storage_status == "unknown"
        assert image_record.object_key == storage.deleted[0]
    finally:
        db.close()


def test_owner_image_retrieval_blocks_deletion_pending_even_with_active_consent(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A deletion lease blocks reads before object storage is contacted."""
    from app.api.v1 import skin_images

    def unexpected_storage():
        raise AssertionError("storage must not be accessed while deletion is pending")

    monkeypatch.setattr(skin_images, "build_skin_image_storage", unexpected_storage)

    db = TestingSessionLocal()
    try:
        owner = User(
            email=f"skin-owner-deleting-{uuid4().hex}@example.test",
            password_hash="test-only-hash",
            role="patient",
        )
        db.add(owner)
        db.flush()
        prediction = Prediction(
            user_id=owner.id,
            modality="skin_image",
            status="pending",
        )
        db.add(prediction)
        db.flush()
        db.add_all([
            SkinImageAnalysis(
                prediction_id=prediction.id,
                object_key="private/owner-deletion-pending-test",
                content_type="image/png",
                image_sha256="2" * 64,
                storage_status="deletion_pending",
                deletion_requested_at=datetime.now(timezone.utc),
            ),
            PredictionConsentEvent(
                prediction_id=prediction.id,
                purpose="skin_image_history",
                action="granted",
                policy_version="v1",
                captured_at=datetime.now(timezone.utc),
            ),
        ])
        db.commit()
        prediction_id = str(prediction.id)
        owner_token = create_access_token(owner.id)
    finally:
        db.close()

    response = client.get(
        f"/api/v1/skin-images/{prediction_id}",
        headers={"Authorization": f"Bearer {owner_token}"},
    )

    assert response.status_code == 404
    assert "not available" in response.json()["detail"].lower()


def test_reviewer_image_retrieval_blocks_deletion_pending_before_storage(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An assigned reviewer cannot fetch bytes once deletion has been claimed."""
    from app.api.v1 import skin_images

    def unexpected_storage():
        raise AssertionError("review storage must not be accessed during deletion")

    monkeypatch.setattr(skin_images, "build_skin_image_storage", unexpected_storage)

    db = TestingSessionLocal()
    try:
        owner = User(
            email=f"skin-review-delete-owner-{uuid4().hex}@example.test",
            password_hash="test-only-hash",
            role="patient",
        )
        reviewer = User(
            email=f"skin-review-delete-reviewer-{uuid4().hex}@example.test",
            password_hash="test-only-hash",
            role="reviewer",
            is_active=True,
            email_verified=True,
        )
        db.add_all([owner, reviewer])
        db.flush()
        prediction = Prediction(
            user_id=owner.id,
            modality="skin_image",
            status="pending",
        )
        db.add(prediction)
        db.flush()
        now = datetime.now(timezone.utc)
        image_record = SkinImageAnalysis(
            prediction_id=prediction.id,
            object_key="private/reviewer-deletion-pending-test",
            content_type="image/png",
            image_sha256="3" * 64,
            storage_status="deletion_pending",
            deletion_requested_at=now,
            review_status="assigned",
            assigned_reviewer_id=reviewer.id,
            assigned_by=owner.id,
            assigned_at=now,
        )
        db.add_all([
            image_record,
            PredictionConsentEvent(
                prediction_id=prediction.id,
                purpose="skin_image_processing",
                action="granted",
                policy_version="v1",
                captured_at=now,
            ),
            PredictionConsentEvent(
                prediction_id=prediction.id,
                purpose="skin_image_review",
                action="granted",
                policy_version="v1",
                captured_at=now,
            ),
            CatalogReviewerScope(
                reviewer_id=reviewer.id,
                scope_type="skin_image",
                scope_key=str(prediction.id),
                granted_by=owner.id,
                grant_reason="Owner authorized this exact review.",
            ),
        ])
        db.commit()
        prediction_id = str(prediction.id)
        reviewer_token = create_access_token(reviewer.id)
    finally:
        db.close()

    response = client.get(
        f"/api/v1/skin-images/review/{prediction_id}/image",
        headers={"Authorization": f"Bearer {reviewer_token}"},
    )

    assert response.status_code == 404
    assert "not found" in response.json()["detail"].lower()



def test_admin_image_retrieval_cannot_bypass_withdrawn_review_consent(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Administrator scope bypass must not override the owner's consent choice."""
    from app.api.v1 import skin_images

    def unexpected_storage():
        raise AssertionError("storage must not be accessed after consent withdrawal")

    monkeypatch.setattr(skin_images, "build_skin_image_storage", unexpected_storage)

    db = TestingSessionLocal()
    try:
        owner = User(
            email=f"skin-admin-consent-owner-{uuid4().hex}@example.test",
            password_hash="test-only-hash",
            role="patient",
        )
        reviewer = User(
            email=f"skin-admin-consent-reviewer-{uuid4().hex}@example.test",
            password_hash="test-only-hash",
            role="reviewer",
            is_active=True,
            email_verified=True,
        )
        administrator = User(
            email=f"skin-admin-consent-admin-{uuid4().hex}@example.test",
            password_hash="test-only-hash",
            role="admin",
        )
        db.add_all([owner, reviewer, administrator])
        db.flush()
        prediction = Prediction(
            user_id=owner.id,
            modality="skin_image",
            status="pending",
        )
        db.add(prediction)
        db.flush()
        captured_at = datetime.now(timezone.utc)
        db.add_all([
            SkinImageAnalysis(
                prediction_id=prediction.id,
                object_key="private/admin-consent-withdrawn-test",
                content_type="image/png",
                image_sha256="4" * 64,
                storage_status="stored",
                review_status="assigned",
                assigned_reviewer_id=reviewer.id,
                assigned_by=administrator.id,
                assigned_at=captured_at,
            ),
            PredictionConsentEvent(
                prediction_id=prediction.id,
                purpose="skin_image_processing",
                action="granted",
                policy_version="v1",
                captured_at=captured_at,
            ),
            PredictionConsentEvent(
                prediction_id=prediction.id,
                purpose="skin_image_review",
                action="granted",
                policy_version="v1",
                captured_at=captured_at,
            ),
            PredictionConsentEvent(
                prediction_id=prediction.id,
                purpose="skin_image_review",
                action="revoked",
                policy_version="v1",
                captured_at=captured_at + timedelta(seconds=1),
            ),
        ])
        db.commit()
        prediction_id = str(prediction.id)
        administrator_token = create_access_token(administrator.id)
    finally:
        db.close()

    response = client.get(
        f"/api/v1/skin-images/review/{prediction_id}/image",
        headers={"Authorization": f"Bearer {administrator_token}"},
    )

    assert response.status_code == 403
    assert "consent" in response.json()["detail"].lower()



def test_skin_image_intake_is_rate_limited_before_upload_processing(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A patient can create at most five image intakes per hour."""
    from types import SimpleNamespace

    import app.api.v1.skin_images as skin_images_module
    import app.core.auth_rate_limit as auth_rate_limit

    token, _ = _create_active_patient_for_intake()
    monkeypatch.setattr(
        skin_images_module,
        "get_settings",
        lambda: SimpleNamespace(skin_image_retention_days=30),
    )
    monkeypatch.setattr(
        auth_rate_limit,
        "get_settings",
        lambda: SimpleNamespace(app_secret_key="test-rate-limit-secret"),
    )

    class SuccessfulPrivateStorage:
        def put_private(self, object_key: str, content: bytes, content_type: str) -> None:
            return None

    monkeypatch.setattr(
        skin_images_module,
        "build_skin_image_storage",
        lambda: SuccessfulPrivateStorage(),
    )
    filename, content, content_type = _valid_skin_image_upload()

    for _ in range(5):
        response = client.post(
            "/api/v1/skin-images/intake",
            headers={"Authorization": f"Bearer {token}"},
            files={"image": (filename, content, content_type)},
            data=_skin_image_consent_form(),
        )
        assert response.status_code == 201

    limited = client.post(
        "/api/v1/skin-images/intake",
        headers={"Authorization": f"Bearer {token}"},
        files={"image": (filename, content, content_type)},
        data=_skin_image_consent_form(),
    )

    assert limited.status_code == 429
    assert limited.headers.get("Retry-After") is not None
    assert int(limited.headers["Retry-After"]) <= 3600
    assert "object_key" not in limited.text



def test_reviewer_deactivation_revokes_scopes_and_returns_open_assignments(
    client: TestClient,
) -> None:
    """Deactivation invalidates the reviewer and atomically clears unfinished work."""
    db = TestingSessionLocal()
    try:
        administrator = User(
            email=f"reviewer-deactivate-admin-{uuid4().hex}@example.test",
            password_hash="test-only-hash",
            role="admin",
        )
        owner = User(
            email=f"reviewer-deactivate-owner-{uuid4().hex}@example.test",
            password_hash="test-only-hash",
            role="patient",
        )
        reviewer = User(
            email=f"reviewer-deactivate-target-{uuid4().hex}@example.test",
            password_hash="test-only-hash",
            role="reviewer",
            is_active=True,
            email_verified=True,
        )
        db.add_all([administrator, owner, reviewer])
        db.flush()

        prediction = Prediction(
            user_id=owner.id,
            modality="skin_image",
            status="review_required",
        )
        db.add(prediction)
        db.flush()
        image = SkinImageAnalysis(
            prediction_id=prediction.id,
            object_key="private/reviewer-deactivation-test",
            content_type="image/png",
            image_sha256="d" * 64,
            storage_status="stored",
            review_status="assigned",
            assigned_reviewer_id=reviewer.id,
            assigned_by=administrator.id,
            assigned_at=datetime.now(timezone.utc),
        )
        scope = CatalogReviewerScope(
            reviewer_id=reviewer.id,
            scope_type="skin_image",
            scope_key=str(prediction.id),
            granted_by=administrator.id,
            grant_reason="Approved exact image review scope.",
        )
        db.add_all([image, scope])
        db.commit()

        reviewer_id = reviewer.id
        prediction_id = prediction.id
        scope_id = scope.id
        reviewer_token = create_access_token(reviewer.id)
        administrator_token = create_access_token(administrator.id)
    finally:
        db.close()

    response = client.post(
        f"/api/v1/admin/reviewers/{reviewer_id}/deactivate",
        headers={"Authorization": f"Bearer {administrator_token}"},
        json={"reason": "Reviewer access is no longer required."},
    )

    assert response.status_code == 200
    assert response.json()["account_status"] == "inactive"
    assert response.json()["new_role"] == "patient"
    assert response.json()["revoked_scope_count"] == 1
    assert response.json()["returned_assignment_count"] == 1

    db = TestingSessionLocal()
    try:
        reviewer = db.get(User, reviewer_id)
        image = db.query(SkinImageAnalysis).filter_by(
            prediction_id=prediction_id,
        ).one()
        scope = db.get(CatalogReviewerScope, scope_id)
        assert reviewer is not None
        assert reviewer.role == "patient"
        assert reviewer.is_active is False
        assert reviewer.token_version == 1
        assert image.review_status == "pending"
        assert image.assigned_reviewer_id is None
        assert image.assigned_by is None
        assert image.assigned_at is None
        assert scope is not None
        assert scope.revoked_at is not None
        assert scope.revoked_by == administrator.id
        assert db.query(CatalogReviewerScopeEvent).filter_by(
            scope_id=scope_id,
            reviewer_id=reviewer_id,
            event_type="revoked",
        ).count() == 1
        assert db.query(SkinImageReviewEvent).filter_by(
            prediction_id=prediction_id,
            event_type="unassigned",
            assigned_reviewer_id=reviewer_id,
        ).count() == 1
        role_event = db.query(RoleProvisioningEvent).filter_by(
            target_user_id=reviewer_id,
            previous_role="reviewer",
            new_role="patient",
        ).one()
        assert "Reviewer account deactivated" in role_event.reason
    finally:
        db.close()

    # The old bearer token cannot regain reviewer privileges after deactivation.
    queue = client.get(
        "/api/v1/skin-images/review/queue",
        headers={"Authorization": f"Bearer {reviewer_token}"},
    )
    assert queue.status_code in {401, 403}

    # Deactivation is deliberately non-repeatable and must not duplicate audit events.
    repeated = client.post(
        f"/api/v1/admin/reviewers/{reviewer_id}/deactivate",
        headers={"Authorization": f"Bearer {administrator_token}"},
        json={"reason": "Repeated deactivation request."},
    )
    assert repeated.status_code == 409


def test_prediction_review_events_require_current_assignment_scope_and_consent(
    client: TestClient,
) -> None:
    """Per-image audit history is visible only to the currently authorized reviewer."""
    db = TestingSessionLocal()
    try:
        owner = User(
            email=f"skin-events-owner-{uuid4().hex}@example.test",
            password_hash="test-only-hash",
            role="patient",
        )
        reviewer = User(
            email=f"skin-events-reviewer-{uuid4().hex}@example.test",
            password_hash="test-only-hash",
            role="reviewer",
            is_active=True,
            email_verified=True,
        )
        other_reviewer = User(
            email=f"skin-events-other-{uuid4().hex}@example.test",
            password_hash="test-only-hash",
            role="reviewer",
            is_active=True,
            email_verified=True,
        )
        administrator = User(
            email=f"skin-events-admin-{uuid4().hex}@example.test",
            password_hash="test-only-hash",
            role="admin",
        )
        db.add_all([owner, reviewer, other_reviewer, administrator])
        db.flush()

        prediction = Prediction(
            user_id=owner.id,
            modality="skin_image",
            status="review_required",
        )
        db.add(prediction)
        db.flush()
        image_id = uuid4()
        image_record = SkinImageAnalysis(
            id=image_id,
            prediction_id=prediction.id,
            object_key=f"private/{uuid4()}",
            content_type="image/png",
            image_sha256="a" * 64,
            storage_status="stored",
            review_status="assigned",
            assigned_reviewer_id=reviewer.id,
            assigned_by=administrator.id,
            assigned_at=datetime.now(timezone.utc),
        )
        scope = CatalogReviewerScope(
            reviewer_id=reviewer.id,
            scope_type="skin_image",
            scope_key=str(prediction.id),
            granted_by=administrator.id,
            grant_reason="Assigned to review this image.",
        )
        event_time = datetime.now(timezone.utc)
        db.add_all([
            image_record,
            scope,
            PredictionConsentEvent(
                prediction_id=prediction.id,
                purpose="skin_image_processing",
                action="granted",
                policy_version="processing-v1",
            ),
            PredictionConsentEvent(
                prediction_id=prediction.id,
                purpose="skin_image_review",
                action="granted",
                policy_version="review-v1",
            ),
            SkinImageReviewEvent(
                prediction_id=prediction.id,
                image_analysis_id=image_id,
                event_type="assigned",
                actor_id=administrator.id,
                assigned_reviewer_id=reviewer.id,
                reason="Administrator assigned the image for review.",
                created_at=event_time,
            ),
            SkinImageReviewEvent(
                prediction_id=prediction.id,
                image_analysis_id=image_id,
                event_type="image_accessed",
                actor_id=reviewer.id,
                assigned_reviewer_id=reviewer.id,
                reason="Assigned reviewer accessed the private image.",
                created_at=event_time + timedelta(seconds=1),
            ),
        ])
        db.commit()
        prediction_id = str(prediction.id)
        reviewer_token = create_access_token(reviewer.id)
        other_token = create_access_token(other_reviewer.id)
        admin_token = create_access_token(administrator.id)
    finally:
        db.close()

    endpoint = f"/api/v1/skin-images/review/{prediction_id}/events"
    reviewer_headers = {"Authorization": f"Bearer {reviewer_token}"}
    other_headers = {"Authorization": f"Bearer {other_token}"}
    admin_headers = {"Authorization": f"Bearer {admin_token}"}

    visible = client.get(endpoint, headers=reviewer_headers)
    unrelated = client.get(endpoint, headers=other_headers)
    admin_visible = client.get(endpoint, headers=admin_headers)

    assert visible.status_code == 200
    assert [event["event_type"] for event in visible.json()] == [
        "assigned",
        "image_accessed",
    ]
    assert visible.json()[0]["actor_id"] == str(administrator.id)
    assert visible.json()[1]["actor_id"] == str(reviewer.id)
    assert unrelated.status_code == 404
    assert admin_visible.status_code == 200
    assert len(admin_visible.json()) == 2

    # Revoking the exact scope immediately removes reviewer access to audit history.
    db = TestingSessionLocal()
    try:
        active_scope = db.query(CatalogReviewerScope).filter_by(
            reviewer_id=reviewer.id,
            scope_type="skin_image",
            scope_key=prediction_id,
            revoked_at=None,
        ).one()
        active_scope.revoked_at = datetime.now(timezone.utc)
        active_scope.revoked_by = administrator.id
        active_scope.revoke_reason = "Test scope withdrawal."
        db.commit()
    finally:
        db.close()

    revoked = client.get(endpoint, headers=reviewer_headers)
    assert revoked.status_code == 403
