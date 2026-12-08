"""Tests for public disease and symptom catalog endpoints."""

from datetime import datetime, timezone
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import models  # noqa: F401 - register ORM metadata
from app.db.base import Base
from app.db.session import get_db
from app.main import app
from app.api.v1 import admin as admin_api
from app.core.security import create_access_token
from app.models.catalog import CatalogReviewEvent, Disease, DiseaseSymptom, Symptom
from app.schemas.catalog_match import CatalogMatchRequest
from app.models.catalog_reference import CatalogReferenceEvent
from app.models.knowledge import MedicalReference, MedicalReferenceEvent
from app.models.user import RoleProvisioningEvent, User
from app.models.reviewer_scope import CatalogReviewerScope, CatalogReviewerScopeEvent
from app.models.prediction import Prediction, PredictionConsentEvent, SkinImageAnalysis, SkinImageReviewEvent
from app.models.skin_image_storage_event import SkinImageStorageEvent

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
    """Create a fresh in-memory catalog database for each test."""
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


def _approved_disease(code: str, name: str) -> Disease:
    """Build a disease fixture with required reviewer audit metadata."""
    return Disease(
        code=code,
        name=name,
        is_active=True,
        review_status="approved",
        reviewed_by="reviewer-test",
        reviewed_at=datetime.now(timezone.utc),
    )


def _approved_symptom(code: str, name: str) -> Symptom:
    """Build a symptom fixture with the required approval audit metadata."""
    return Symptom(
        code=code,
        name=name,
        is_active=True,
        review_status="approved",
        reviewed_by="reviewer-test",
        reviewed_at=datetime.now(timezone.utc),
    )


def test_symptom_catalog_returns_only_active_approved_items(
    client: TestClient,
) -> None:
    db = TestingSessionLocal()
    try:
        db.add_all(
            [
                _approved_symptom("SYM_FEVER", "Fever"),
                Symptom(
                    code="SYM_COUGH",
                    name="Cough",
                    is_active=True,
                    review_status="draft",
                ),
                Symptom(
                    code="SYM_INTERNAL",
                    name="Internal Retired",
                    is_active=True,
                    review_status="retired",
                    reviewed_by="reviewer-test",
                    reviewed_at=datetime.now(timezone.utc),
                ),
                Symptom(
                    code="SYM_INACTIVE",
                    name="Inactive Approved",
                    is_active=False,
                    review_status="approved",
                    reviewed_by="reviewer-test",
                    reviewed_at=datetime.now(timezone.utc),
                ),
            ]
        )
        db.commit()
    finally:
        db.close()

    response = client.get("/api/v1/catalog/symptoms")
    assert response.status_code == 200
    body = response.json()
    assert body["total"] == 1
    assert [item["name"] for item in body["items"]] == ["Fever"]


def test_symptom_catalog_searches_approved_items_by_name_and_code(
    client: TestClient,
) -> None:
    db = TestingSessionLocal()
    try:
        db.add_all(
            [
                _approved_symptom("SYM_FEVER", "Fever"),
                _approved_symptom("SYM_COUGH", "Cough"),
            ]
        )
        db.commit()
    finally:
        db.close()

    by_name = client.get("/api/v1/catalog/symptoms", params={"q": "fev"})
    by_code = client.get("/api/v1/catalog/symptoms", params={"q": "SYM_COUGH"})
    assert [item["name"] for item in by_name.json()["items"]] == ["Fever"]
    assert [item["name"] for item in by_code.json()["items"]] == ["Cough"]


def test_symptom_cannot_be_approved_without_reviewer_audit(
    client: TestClient,
) -> None:
    db = TestingSessionLocal()
    try:
        db.add(
            Symptom(
                code="SYM_UNREVIEWED",
                name="Unreviewed",
                is_active=True,
                review_status="approved",
            )
        )
        with pytest.raises(IntegrityError):
            db.commit()
    finally:
        db.rollback()
        db.close()


def test_disease_catalog_paginates(client: TestClient) -> None:
    db = TestingSessionLocal()
    try:
        db.add_all(
            [
                _approved_disease("DIS_B", "Beta Condition"),
                _approved_disease("DIS_A", "Alpha Condition"),
                _approved_disease("DIS_C", "Gamma Condition"),
            ]
        )
        db.commit()
    finally:
        db.close()

    response = client.get(
        "/api/v1/catalog/diseases",
        params={"limit": 2, "offset": 1},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["total"] == 3
    assert len(body["items"]) == 2
    assert [item["name"] for item in body["items"]] == [
        "Beta Condition",
        "Gamma Condition",
    ]


def test_catalog_validates_pagination(client: TestClient) -> None:
    assert client.get(
        "/api/v1/catalog/symptoms",
        params={"limit": 0},
    ).status_code == 422
    assert client.get(
        "/api/v1/catalog/diseases",
        params={"limit": 101},
    ).status_code == 422

def test_disease_catalog_returns_only_active_approved_items(
    client: TestClient,
) -> None:
    db = TestingSessionLocal()
    try:
        db.add_all(
            [
                _approved_disease("DIS_APPROVED", "Approved Condition"),
                Disease(
                    code="DIS_DRAFT",
                    name="Draft Condition",
                    is_active=True,
                    review_status="draft",
                ),
                Disease(
                    code="DIS_RETIRED",
                    name="Retired Condition",
                    is_active=True,
                    review_status="retired",
                    reviewed_by="reviewer-test",
                    reviewed_at=datetime.now(timezone.utc),
                ),
                Disease(
                    code="DIS_INACTIVE",
                    name="Inactive Approved Condition",
                    is_active=False,
                    review_status="approved",
                    reviewed_by="reviewer-test",
                    reviewed_at=datetime.now(timezone.utc),
                ),
            ]
        )
        db.commit()
    finally:
        db.close()

    response = client.get("/api/v1/catalog/diseases")
    assert response.status_code == 200
    body = response.json()
    assert body["total"] == 1
    assert [item["name"] for item in body["items"]] == ["Approved Condition"]


def test_disease_cannot_be_approved_without_reviewer_audit(
    client: TestClient,
) -> None:
    db = TestingSessionLocal()
    try:
        db.add(
            Disease(
                code="DIS_UNREVIEWED",
                name="Unreviewed Condition",
                is_active=True,
                review_status="approved",
            )
        )
        with pytest.raises(IntegrityError):
            db.commit()
    finally:
        db.rollback()
        db.close()

def _approved_link(disease: Disease, symptom: Symptom) -> DiseaseSymptom:
    """Build a disease-symptom association with reviewer audit metadata."""
    return DiseaseSymptom(
        disease_id=disease.id,
        symptom_id=symptom.id,
        relevance_weight=1.0,
        review_status="approved",
        reviewed_by="reviewer-test",
        reviewed_at=datetime.now(timezone.utc),
    )


def test_disease_symptom_endpoint_requires_approved_disease(
    client: TestClient,
) -> None:
    db = TestingSessionLocal()
    try:
        db.add(
            Disease(
                code="DIS_DRAFT_LINK",
                name="Draft Disease",
                is_active=True,
                review_status="draft",
            )
        )
        db.commit()
    finally:
        db.close()

    response = client.get("/api/v1/catalog/diseases/DIS_DRAFT_LINK/symptoms")
    assert response.status_code == 404


def test_disease_symptom_endpoint_returns_only_approved_links_and_symptoms(
    client: TestClient,
) -> None:
    db = TestingSessionLocal()
    try:
        disease = _approved_disease("DIS_LINKED", "Linked Disease")
        approved_symptom = _approved_symptom("SYM_LINKED", "Approved Symptom")
        draft_symptom = Symptom(
            code="SYM_DRAFT_LINK",
            name="Draft Symptom",
            is_active=True,
            review_status="draft",
        )
        retired_link_symptom = _approved_symptom(
            "SYM_UNREVIEWED_LINK", "Unreviewed Link Symptom"
        )
        db.add_all([disease, approved_symptom, draft_symptom, retired_link_symptom])
        db.flush()
        db.add_all(
            [
                _approved_link(disease, approved_symptom),
                _approved_link(disease, draft_symptom),
                DiseaseSymptom(
                    disease_id=disease.id,
                    symptom_id=retired_link_symptom.id,
                    relevance_weight=1.0,
                    review_status="draft",
                ),
            ]
        )
        db.commit()
    finally:
        db.close()

    response = client.get("/api/v1/catalog/diseases/DIS_LINKED/symptoms")
    assert response.status_code == 200
    body = response.json()
    assert len(body) == 1
    assert body[0]["symptom"]["name"] == "Approved Symptom"
    assert body[0]["relevance_weight"] == 1.0


def test_disease_symptom_link_cannot_be_approved_without_reviewer_audit(
    client: TestClient,
) -> None:
    db = TestingSessionLocal()
    try:
        disease = _approved_disease("DIS_AUDIT", "Audit Disease")
        symptom = _approved_symptom("SYM_AUDIT", "Audit Symptom")
        db.add_all([disease, symptom])
        db.flush()
        db.add(
            DiseaseSymptom(
                disease_id=disease.id,
                symptom_id=symptom.id,
                review_status="approved",
            )
        )
        with pytest.raises(IntegrityError):
            db.commit()
    finally:
        db.rollback()
        db.close()

def _user_headers(
    role: str,
    grant_scopes: bool = True,
    email_suffix: str = "reviewer",
) -> dict[str, str]:
    """Create a test account; reviewer fixtures receive explicit test scopes."""
    db = TestingSessionLocal()
    try:
        user = User(
            email=f"{role}-{email_suffix}@example.com",
            password_hash="test-only-not-used",
            role=role,
        )
        db.add(user)
        db.flush()
        if role == "reviewer" and grant_scopes:
            for scope_type in ("disease", "symptom", "disease_symptom"):
                db.add(
                    CatalogReviewerScope(
                        reviewer_id=user.id,
                        scope_type=scope_type,
                        scope_key=None,
                        granted_by=user.id,
                        grant_reason="Test fixture scope grant.",
                    )
                )
        db.commit()
        db.refresh(user)
        token = create_access_token(user.id)
    finally:
        db.close()
    return {"Authorization": f"Bearer {token}"}


def test_patient_cannot_review_catalog_items(client: TestClient) -> None:
    db = TestingSessionLocal()
    try:
        db.add(Disease(code="DIS_REVIEW_DENIED", name="Review Denied"))
        db.commit()
    finally:
        db.close()

    headers = _user_headers("patient")
    response = client.patch(
        "/api/v1/catalog/review/diseases/DIS_REVIEW_DENIED",
        headers=headers,
        json={"expected_status": "draft",
            "status": "approved", "reason": "Reviewed against approved source."},
    )
    assert response.status_code == 403

    db = TestingSessionLocal()
    try:
        disease = db.query(Disease).filter_by(code="DIS_REVIEW_DENIED").one()
        assert disease.review_status == "draft"
        assert disease.reviewed_by is None
    finally:
        db.close()


def test_reviewer_can_approve_disease_with_server_assigned_audit(
    client: TestClient,
) -> None:
    db = TestingSessionLocal()
    try:
        db.add(Disease(code="DIS_REVIEW_OK", name="Reviewable Condition"))
        db.commit()
    finally:
        db.close()

    headers = _user_headers("reviewer")
    response = client.patch(
        "/api/v1/catalog/review/diseases/DIS_REVIEW_OK",
        headers=headers,
        json={"expected_status": "draft",
            "status": "approved", "reason": "Clinical source and scope reviewed."},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["review_status"] == "approved"
    assert body["reviewed_by"]
    assert body["reviewed_at"]

    db = TestingSessionLocal()
    try:
        disease = db.query(Disease).filter_by(code="DIS_REVIEW_OK").one()
        assert disease.review_status == "approved"
        assert disease.reviewed_by == body["reviewed_by"]
        assert disease.reviewed_at is not None
    finally:
        db.close()


def test_registration_cannot_assign_reviewer_role(client: TestClient) -> None:
    response = client.post(
        "/api/v1/auth/register",
        json={
            "email": "self-promote@example.com",
            "password": "StrongPass123!",
            "role": "admin",
        },
    )
    assert response.status_code == 201
    db = TestingSessionLocal()
    try:
        user = db.query(User).filter_by(email="self-promote@example.com").one()
        assert user.role == "patient"
    finally:
        db.close()


def test_admin_can_review_disease_symptom_link(client: TestClient) -> None:
    db = TestingSessionLocal()
    try:
        disease = _approved_disease("DIS_LINK_REVIEW", "Linked Condition")
        symptom = _approved_symptom("SYM_LINK_REVIEW", "Linked Symptom")
        db.add_all([disease, symptom])
        db.flush()
        db.add(
            DiseaseSymptom(
                disease_id=disease.id,
                symptom_id=symptom.id,
                relevance_weight=1.0,
                review_status="draft",
            )
        )
        db.commit()
    finally:
        db.close()

    response = client.patch(
        "/api/v1/catalog/review/diseases/DIS_LINK_REVIEW/symptoms/SYM_LINK_REVIEW",
        headers=_user_headers("admin"),
        json={"expected_status": "draft",
            "status": "approved", "reason": "Relationship evidence reviewed."},
    )
    assert response.status_code == 200
    assert response.json()["review_status"] == "approved"
    assert response.json()["reviewed_by"]

def test_review_decision_is_written_to_audit_history(client: TestClient) -> None:
    db = TestingSessionLocal()
    try:
        db.add(Disease(code="DIS_AUDIT_HISTORY", name="Audit History Condition"))
        db.commit()
    finally:
        db.close()

    headers = _user_headers("reviewer")
    response = client.patch(
        "/api/v1/catalog/review/diseases/DIS_AUDIT_HISTORY",
        headers=headers,
        json={
            "expected_status": "draft",
            "status": "approved",
            "reason": "Evidence and scope reviewed by assigned reviewer.",
        },
    )
    assert response.status_code == 200

    history = client.get(
        "/api/v1/catalog/review/history",
        headers=headers,
        params={"target_type": "disease", "target_key": "DIS_AUDIT_HISTORY"},
    )
    assert history.status_code == 200
    events = history.json()
    assert len(events) == 1
    assert events[0]["target_type"] == "disease"
    assert events[0]["target_key"] == "DIS_AUDIT_HISTORY"
    assert events[0]["previous_status"] == "draft"
    assert events[0]["new_status"] == "approved"
    assert events[0]["reason"] == "Evidence and scope reviewed by assigned reviewer."
    assert events[0]["reviewer_id"] == response.json()["reviewed_by"]
    assert events[0]["created_at"]


def test_patient_cannot_read_catalog_review_history(client: TestClient) -> None:
    response = client.get(
        "/api/v1/catalog/review/history",
        headers=_user_headers("patient"),
    )
    assert response.status_code == 403


def test_review_requires_a_reason(client: TestClient) -> None:
    db = TestingSessionLocal()
    try:
        db.add(Disease(code="DIS_NO_REASON", name="No Reason Condition"))
        db.commit()
    finally:
        db.close()

    response = client.patch(
        "/api/v1/catalog/review/diseases/DIS_NO_REASON",
        headers=_user_headers("reviewer"),
        json={"status": "approved"},
    )
    assert response.status_code == 422

def test_review_rejects_whitespace_only_reason(client: TestClient) -> None:
    db = TestingSessionLocal()
    try:
        db.add(Disease(code="DIS_BLANK_REASON", name="Blank Reason Condition"))
        db.commit()
    finally:
        db.close()

    response = client.patch(
        "/api/v1/catalog/review/diseases/DIS_BLANK_REASON",
        headers=_user_headers("reviewer"),
        json={"expected_status": "draft",
            "status": "approved", "reason": "         "},
    )
    assert response.status_code == 422

def test_reviewer_queue_lists_draft_catalog_items_and_relationships(
    client: TestClient,
) -> None:
    db = TestingSessionLocal()
    try:
        disease = Disease(code="DIS_QUEUE", name="Queue Condition")
        symptom = Symptom(code="SYM_QUEUE", name="Queue Symptom")
        db.add_all([disease, symptom])
        db.flush()
        db.add(
            DiseaseSymptom(
                disease_id=disease.id,
                symptom_id=symptom.id,
                relevance_weight=1.0,
                review_status="draft",
            )
        )
        db.commit()
    finally:
        db.close()

    response = client.get(
        "/api/v1/catalog/review/queue",
        headers=_user_headers("reviewer"),
    )
    assert response.status_code == 200
    items = response.json()
    assert {
        (item["target_type"], item["target_key"], item["status"])
        for item in items
    } >= {
        ("disease", "DIS_QUEUE", "draft"),
        ("symptom", "SYM_QUEUE", "draft"),
        ("disease_symptom", "DIS_QUEUE:SYM_QUEUE", "draft"),
    }


def test_reviewer_queue_filters_status_and_rejects_patient(
    client: TestClient,
) -> None:
    db = TestingSessionLocal()
    try:
        db.add(Disease(code="DIS_QUEUE_FILTER", name="Filtered Queue Condition"))
        db.commit()
    finally:
        db.close()

    patient = client.get(
        "/api/v1/catalog/review/queue",
        headers=_user_headers("patient"),
    )
    assert patient.status_code == 403

    filtered = client.get(
        "/api/v1/catalog/review/queue",
        headers=_user_headers("reviewer"),
        params={"status": "retired", "target_type": "disease"},
    )
    assert filtered.status_code == 200
    assert filtered.json() == []

def test_stale_catalog_review_decision_returns_conflict_without_audit_event(
    client: TestClient,
) -> None:
    db = TestingSessionLocal()
    try:
        db.add(Disease(code="DIS_STALE_REVIEW", name="Stale Review Condition"))
        db.commit()
    finally:
        db.close()

    headers = _user_headers("reviewer")
    first = client.patch(
        "/api/v1/catalog/review/diseases/DIS_STALE_REVIEW",
        headers=headers,
        json={
            "expected_status": "draft",
            "status": "approved",
            "reason": "Evidence checked and approval recorded.",
        },
    )
    assert first.status_code == 200

    stale = client.patch(
        "/api/v1/catalog/review/diseases/DIS_STALE_REVIEW",
        headers=headers,
        json={
            "expected_status": "draft",
            "status": "retired",
            "reason": "Attempted stale decision after review.",
        },
    )
    assert stale.status_code == 409
    assert "changed after you opened it" in stale.json()["detail"]

    history = client.get(
        "/api/v1/catalog/review/history",
        headers=headers,
        params={"target_type": "disease", "target_key": "DIS_STALE_REVIEW"},
    )
    assert history.status_code == 200
    events = history.json()
    assert len(events) == 1
    assert events[0]["new_status"] == "approved"

@pytest.mark.parametrize(
    ("previous_status", "target_key"),
    [("unknown", "DIS_AUDIT_CONSTRAINT"), ("draft", "   ")],
)
def test_catalog_review_event_rejects_invalid_transition_metadata(
    client: TestClient,
    previous_status: str,
    target_key: str,
) -> None:
    headers = _user_headers("reviewer")
    db = TestingSessionLocal()
    try:
        reviewer = db.query(User).filter_by(email="reviewer-reviewer@example.com").one()
        db.add(
            CatalogReviewEvent(
                target_type="disease",
                target_key=target_key,
                previous_status=previous_status,
                new_status="approved",
                reason="Evidence and scope were reviewed.",
                reviewer_id=reviewer.id,
            )
        )
        with pytest.raises(IntegrityError):
            db.commit()
    finally:
        db.rollback()
        db.close()

def test_admin_governance_overview_is_admin_only_and_reports_audited_state(
    client: TestClient,
) -> None:
    admin_headers = _user_headers("admin")
    patient_headers = _user_headers("patient")

    db = TestingSessionLocal()
    try:
        target = User(
            email="governance-target@example.com",
            password_hash="test-only-not-used",
            role="reviewer",
            email_verified=True,
        )
        disease = Disease(code="DIS_GOVERNANCE", name="Governance Test Condition")
        symptom = Symptom(code="SYM_GOVERNANCE", name="Governance Test Symptom")
        db.add_all([target, disease, symptom])
        db.flush()
        db.add(
            RoleProvisioningEvent(
                target_user_id=target.id,
                previous_role="patient",
                new_role="reviewer",
                operator_identity="operations@example.org",
                reason="Verified reviewer appointment and scope.",
            )
        )
        db.commit()
    finally:
        db.close()

    denied = client.get(
        "/api/v1/admin/governance",
        headers=patient_headers,
    )
    assert denied.status_code == 403

    reviewer_denied = client.get(
        "/api/v1/admin/governance",
        headers=_user_headers("reviewer"),
    )
    assert reviewer_denied.status_code == 403

    response = client.get(
        "/api/v1/admin/governance",
        headers=admin_headers,
        params={"history_limit": 10},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["accounts"]["reviewer"]["active"] == 2
    assert body["catalog"]["diseases"]["draft"] == 1
    assert body["catalog"]["symptoms"]["draft"] == 1
    assert len(body["recent_role_changes"]) == 1
    event = body["recent_role_changes"][0]
    assert event["previous_role"] == "patient"
    assert event["new_role"] == "reviewer"
    assert event["operator_identity"] == "operations@example.org"
    assert "password" not in event

def test_reviewer_without_assignment_cannot_read_queue_or_change_catalog(
    client: TestClient,
) -> None:
    db = TestingSessionLocal()
    try:
        db.add(Disease(code="DIS_UNASSIGNED", name="Unassigned Condition"))
        db.commit()
    finally:
        db.close()

    headers = _user_headers("reviewer", grant_scopes=False)
    queue = client.get("/api/v1/catalog/review/queue", headers=headers)
    assert queue.status_code == 200
    assert queue.json() == []

    decision = client.patch(
        "/api/v1/catalog/review/diseases/DIS_UNASSIGNED",
        headers=headers,
        json={
            "expected_status": "draft",
            "status": "approved",
            "reason": "Reviewed evidence for this condition.",
        },
    )
    assert decision.status_code == 403


def test_admin_deactivation_revokes_reviewer_scopes_and_sessions(
    client: TestClient,
) -> None:
    admin_headers = _user_headers("admin", email_suffix="deactivate-reviewer-admin")
    reviewer_headers = _user_headers(
        "reviewer", grant_scopes=False, email_suffix="deactivate-reviewer-target"
    )
    reviewer_token = reviewer_headers["Authorization"].split(" ", 1)[1]
    db = TestingSessionLocal()
    try:
        reviewer = db.query(User).filter_by(
            email="reviewer-deactivate-reviewer-target@example.com"
        ).one()
        reviewer.email_verified = True
        owner = User(
            email="deactivate-reviewer-owner@example.com",
            password_hash="test-only-not-used",
            role="patient",
        )
        db.add(owner)
        db.flush()
        prediction = Prediction(user_id=owner.id, modality="skin_image")
        db.add(prediction)
        db.flush()
        image_record = SkinImageAnalysis(
            prediction_id=prediction.id,
            object_key="skin-images/deactivate-reviewer.jpg",
            content_type="image/jpeg",
            image_sha256="b" * 64,
            storage_status="stored",
            review_status="assigned",
            assigned_reviewer_id=reviewer.id,
            assigned_by=reviewer.id,
        )
        db.add(image_record)
        db.add_all([
            CatalogReviewerScope(
                reviewer_id=reviewer.id,
                scope_type="disease",
                scope_key=None,
                granted_by=reviewer.id,
                grant_reason="Broad catalog review access.",
            ),
            CatalogReviewerScope(
                reviewer_id=reviewer.id,
                scope_type="symptom",
                scope_key="SYM_DEACTIVATE",
                granted_by=reviewer.id,
                grant_reason="Exact symptom review access.",
            ),
        ])
        db.commit()
        reviewer_id = str(reviewer.id)
    finally:
        db.close()

    before = client.get("/api/v1/auth/me", headers=reviewer_headers)
    assert before.status_code == 200

    deactivated = client.post(
        f"/api/v1/admin/reviewers/{reviewer_id}/deactivate",
        headers=admin_headers,
        json={"reason": "Reviewer access is no longer required."},
    )
    assert deactivated.status_code == 200, deactivated.text
    assert deactivated.json()["account_status"] == "inactive"
    assert deactivated.json()["new_role"] == "patient"
    assert deactivated.json()["revoked_scope_count"] == 2
    assert deactivated.json()["returned_assignment_count"] == 1

    stale_headers = {"Authorization": f"Bearer {reviewer_token}"}
    stale_session = client.get("/api/v1/auth/me", headers=stale_headers)
    assert stale_session.status_code == 401

    # The same revoked session must not retrieve image bytes after deactivation,
    # even though the old assignment and token were valid before the admin action.
    stale_image_access = client.get(
        f"/api/v1/skin-images/review/{prediction.id}/image",
        headers=stale_headers,
    )
    assert stale_image_access.status_code == 401

    db = TestingSessionLocal()
    try:
        reviewer = db.query(User).filter_by(
            email="reviewer-deactivate-reviewer-target@example.com"
        ).one()
        scopes = db.query(CatalogReviewerScope).filter_by(
            reviewer_id=reviewer.id
        ).all()
        events = db.query(CatalogReviewerScopeEvent).filter_by(
            reviewer_id=reviewer.id,
            event_type="revoked",
        ).all()
        role_event = db.query(RoleProvisioningEvent).filter_by(
            target_user_id=reviewer.id
        ).one()
        returned_image = db.query(SkinImageAnalysis).filter_by(
            prediction_id=prediction.id
        ).one()
        unassignment_event = db.query(SkinImageReviewEvent).filter_by(
            prediction_id=prediction.id,
            event_type="unassigned",
        ).one()
        assert returned_image.review_status == "pending"
        assert returned_image.assigned_reviewer_id is None
        assert returned_image.assigned_by is None
        assert returned_image.assigned_at is None
        assert unassignment_event.assigned_reviewer_id == reviewer.id
        assert reviewer.is_active is False
        assert reviewer.role == "patient"
        assert reviewer.token_version == 1
        assert len(scopes) == 2
        assert all(scope.revoked_at is not None for scope in scopes)
        assert len(events) == 2
        assert role_event.previous_role == "reviewer"
        assert role_event.new_role == "patient"
    finally:
        db.close()


def test_admin_can_grant_exact_reviewer_scope_and_revoke_with_audit(
    client: TestClient,
) -> None:
    admin_headers = _user_headers("admin")
    reviewer_headers = _user_headers("reviewer", grant_scopes=False)

    db = TestingSessionLocal()
    try:
        reviewer = db.query(User).filter_by(email="reviewer-reviewer@example.com").one()
        reviewer.email_verified = True
        db.add_all([
            Disease(code="DIS_SCOPE_ALLOWED", name="Allowed Condition"),
            Disease(code="DIS_SCOPE_DENIED", name="Denied Condition"),
        ])
        db.commit()
        reviewer_id = str(reviewer.id)
    finally:
        db.close()

    granted = client.post(
        "/api/v1/admin/reviewer-scopes",
        headers=admin_headers,
        json={
            "reviewer_id": reviewer_id,
            "scope_type": "disease",
            "scope_key": "DIS_SCOPE_ALLOWED",
            "reason": "Assigned this disease review responsibility.",
        },
    )
    assert granted.status_code == 201
    scope_id = granted.json()["id"]
    assert granted.json()["reviewer_email"] == "reviewer-reviewer@example.com"

    duplicate_grant = client.post(
        "/api/v1/admin/reviewer-scopes",
        headers=admin_headers,
        json={
            "reviewer_id": reviewer_id,
            "scope_type": "disease",
            "scope_key": "DIS_SCOPE_ALLOWED",
            "reason": "Duplicate active assignment should be rejected.",
        },
    )
    assert duplicate_grant.status_code == 409

    allowed = client.patch(
        "/api/v1/catalog/review/diseases/DIS_SCOPE_ALLOWED",
        headers=reviewer_headers,
        json={
            "expected_status": "draft",
            "status": "in_review",
            "reason": "Initial evidence review has started.",
        },
    )
    assert allowed.status_code == 200

    denied = client.patch(
        "/api/v1/catalog/review/diseases/DIS_SCOPE_DENIED",
        headers=reviewer_headers,
        json={
            "expected_status": "draft",
            "status": "in_review",
            "reason": "Attempt to review an unassigned item.",
        },
    )
    assert denied.status_code == 403

    revoked = client.post(
        f"/api/v1/admin/reviewer-scopes/{scope_id}/revoke",
        headers=admin_headers,
        json={"reason": "Review assignment period has ended."},
    )
    assert revoked.status_code == 200
    assert revoked.json()["revoked_at"]

    after_revoke = client.patch(
        "/api/v1/catalog/review/diseases/DIS_SCOPE_ALLOWED",
        headers=reviewer_headers,
        json={
            "expected_status": "in_review",
            "status": "approved",
            "reason": "Attempt after the scope was revoked.",
        },
    )
    assert after_revoke.status_code == 403

    regranted = client.post(
        "/api/v1/admin/reviewer-scopes",
        headers=admin_headers,
        json={
            "reviewer_id": reviewer_id,
            "scope_type": "disease",
            "scope_key": "DIS_SCOPE_ALLOWED",
            "reason": "Restore the assignment for a new review period.",
        },
    )
    assert regranted.status_code == 201
    assert regranted.json()["id"] == scope_id
    assert regranted.json()["revoked_at"] is None

    allowed_again = client.patch(
        "/api/v1/catalog/review/diseases/DIS_SCOPE_ALLOWED",
        headers=reviewer_headers,
        json={
            "expected_status": "in_review",
            "status": "approved",
            "reason": "Review resumed after the scope was restored.",
        },
    )
    assert allowed_again.status_code == 200

    history = client.get(
        "/api/v1/admin/reviewer-scopes/history",
        headers=admin_headers,
    )
    assert history.status_code == 200
    assert sorted(event["event_type"] for event in history.json()) == sorted([
        "granted", "revoked", "granted"
    ])


def test_skin_image_scope_grant_requires_stored_image_and_active_consents(
    client: TestClient,
) -> None:
    admin_headers = _user_headers("admin", email_suffix="image-scope-admin")
    reviewer_headers = _user_headers(
        "reviewer", grant_scopes=False, email_suffix="image-scope-reviewer"
    )
    db = TestingSessionLocal()
    try:
        reviewer = db.query(User).filter_by(
            email="reviewer-image-scope-reviewer@example.com"
        ).one()
        reviewer.email_verified = True
        owner = User(
            email="image-scope-owner@example.com",
            password_hash="test-only-not-used",
            role="patient",
        )
        db.add(owner)
        db.flush()
        prediction = Prediction(user_id=owner.id, modality="skin_image")
        db.add(prediction)
        db.flush()
        db.add(SkinImageAnalysis(
            prediction_id=prediction.id,
            object_key="skin-images/test-image-scope.jpg",
            content_type="image/jpeg",
            image_sha256="a" * 64,
            storage_status="stored",
        ))
        db.commit()
        reviewer_id = str(reviewer.id)
        prediction_id = str(prediction.id)
    finally:
        db.close()

    payload = {
        "reviewer_id": reviewer_id,
        "scope_type": "skin_image",
        "scope_key": prediction_id,
        "reason": "Assign exact image review responsibility.",
    }
    no_consent = client.post(
        "/api/v1/admin/reviewer-scopes",
        headers=admin_headers,
        json=payload,
    )
    assert no_consent.status_code == 403

    db = TestingSessionLocal()
    try:
        db.add_all([
            PredictionConsentEvent(
                prediction_id=prediction.id,
                purpose="skin_image_processing",
                action="granted",
                policy_version="image-processing-v1",
            ),
            PredictionConsentEvent(
                prediction_id=prediction.id,
                purpose="skin_image_review",
                action="granted",
                policy_version="image-review-v1",
            ),
        ])
        db.commit()
    finally:
        db.close()

    granted = client.post(
        "/api/v1/admin/reviewer-scopes",
        headers=admin_headers,
        json=payload,
    )
    assert granted.status_code == 201, granted.text
    assert granted.json()["scope_type"] == "skin_image"
    assert granted.json()["scope_key"] == prediction_id

    db = TestingSessionLocal()
    try:
        image_record = db.query(SkinImageAnalysis).filter_by(
            prediction_id=prediction.id
        ).one()
        image_record.review_status = "assigned"
        image_record.assigned_reviewer_id = reviewer.id
        image_record.assigned_by = reviewer.id
        db.commit()
    finally:
        db.close()

    revoked = client.post(
        f"/api/v1/admin/reviewer-scopes/{granted.json()['id']}/revoke",
        headers=admin_headers,
        json={"reason": "Reviewer assignment is no longer authorized."},
    )
    assert revoked.status_code == 200, revoked.text
    db = TestingSessionLocal()
    try:
        image_record = db.query(SkinImageAnalysis).filter_by(
            prediction_id=prediction.id
        ).one()
        event = db.query(SkinImageReviewEvent).filter_by(
            prediction_id=prediction.id,
            event_type="unassigned",
        ).one()
        assert image_record.review_status == "pending"
        assert image_record.assigned_reviewer_id is None
        assert event.assigned_reviewer_id == reviewer.id
    finally:
        db.close()


def test_only_admin_can_manage_reviewer_scopes_and_verified_reviewers_are_required(
    client: TestClient,
) -> None:
    reviewer_headers = _user_headers("reviewer")
    patient_headers = _user_headers("patient")
    admin_headers = _user_headers("admin")

    forbidden = client.get("/api/v1/admin/reviewer-scopes", headers=reviewer_headers)
    assert forbidden.status_code == 403
    forbidden_patient = client.get("/api/v1/admin/reviewer-scopes", headers=patient_headers)
    assert forbidden_patient.status_code == 403

    db = TestingSessionLocal()
    try:
        target = User(
            email="unverified-reviewer@example.com",
            password_hash="test-only-not-used",
            role="reviewer",
            email_verified=False,
        )
        db.add(target)
        db.commit()
        target_id = str(target.id)
    finally:
        db.close()

    response = client.post(
        "/api/v1/admin/reviewer-scopes",
        headers=admin_headers,
        json={
            "reviewer_id": target_id,
            "scope_type": "disease",
            "scope_key": None,
            "reason": "Assign all disease catalog review work.",
        },
    )
    assert response.status_code == 404

def test_reviewer_history_is_limited_to_own_decisions(
    client: TestClient,
) -> None:
    db = TestingSessionLocal()
    try:
        db.add(Disease(code="DIS_PRIVATE_REVIEW_HISTORY", name="Private Review History"))
        db.commit()
    finally:
        db.close()

    first_reviewer = _user_headers("reviewer")
    second_reviewer = _user_headers("reviewer", email_suffix="second")
    decision = client.patch(
        "/api/v1/catalog/review/diseases/DIS_PRIVATE_REVIEW_HISTORY",
        headers=first_reviewer,
        json={
            "expected_status": "draft",
            "status": "in_review",
            "reason": "Initial review assigned and started.",
        },
    )
    assert decision.status_code == 200

    own_history = client.get(
        "/api/v1/catalog/review/history",
        headers=first_reviewer,
        params={"target_key": "DIS_PRIVATE_REVIEW_HISTORY"},
    )
    other_history = client.get(
        "/api/v1/catalog/review/history",
        headers=second_reviewer,
        params={"target_key": "DIS_PRIVATE_REVIEW_HISTORY"},
    )
    assert own_history.status_code == 200
    assert len(own_history.json()) == 1
    assert other_history.status_code == 200
    assert other_history.json() == []

def test_reviewer_workload_counts_only_exact_disease_symptom_links(
    client: TestClient,
) -> None:
    headers = _user_headers("reviewer", grant_scopes=False)
    db = TestingSessionLocal()
    try:
        reviewer = db.query(User).filter_by(email="reviewer-reviewer@example.com").one()
        disease_a = Disease(code="DIS_LINK_SCOPE_A", name="Scoped Disease A")
        disease_b = Disease(code="DIS_LINK_SCOPE_B", name="Unscoped Disease B")
        symptom_a = Symptom(code="SYM_LINK_SCOPE_A", name="Scoped Symptom A")
        symptom_b = Symptom(code="SYM_LINK_SCOPE_B", name="Unscoped Symptom B")
        db.add_all([disease_a, disease_b, symptom_a, symptom_b])
        db.flush()
        db.add_all([
            DiseaseSymptom(disease_id=disease_a.id, symptom_id=symptom_a.id),
            DiseaseSymptom(disease_id=disease_b.id, symptom_id=symptom_b.id),
        ])
        db.add(CatalogReviewerScope(
            reviewer_id=reviewer.id,
            scope_type="disease_symptom",
            scope_key="DIS_LINK_SCOPE_A:SYM_LINK_SCOPE_A",
            granted_by=reviewer.id,
            grant_reason="Test exact disease symptom workload scope.",
        ))
        db.commit()
    finally:
        db.close()

    response = client.get("/api/v1/catalog/review/workload", headers=headers)
    assert response.status_code == 200
    assert response.json()["pending_by_type"] == {
        "disease": 0,
        "symptom": 0,
        "disease_symptom": 1,
    }


def test_reviewer_workload_counts_only_assigned_items_and_personal_activity(
    client: TestClient,
) -> None:
    headers = _user_headers("reviewer", grant_scopes=False)
    db = TestingSessionLocal()
    try:
        reviewer = db.query(User).filter_by(email="reviewer-reviewer@example.com").one()
        db.add_all([
            Disease(code="DIS_WORKLOAD_ASSIGNED", name="Assigned Workload Condition"),
            Disease(code="DIS_WORKLOAD_OTHER", name="Other Workload Condition"),
            Symptom(code="SYM_WORKLOAD_OTHER", name="Other Workload Symptom"),
        ])
        db.flush()
        db.add(
            CatalogReviewerScope(
                reviewer_id=reviewer.id,
                scope_type="disease",
                scope_key="DIS_WORKLOAD_ASSIGNED",
                granted_by=reviewer.id,
                grant_reason="Test exact workload assignment.",
            )
        )
        db.commit()
    finally:
        db.close()

    initial = client.get("/api/v1/catalog/review/workload", headers=headers)
    assert initial.status_code == 200
    initial_body = initial.json()
    assert initial_body["pending_total"] == 1
    assert initial_body["pending_by_type"] == {
        "disease": 1,
        "symptom": 0,
        "disease_symptom": 0,
    }
    assert initial_body["is_unrestricted"] is False
    assert len(initial_body["assignments"]) == 1
    assert initial_body["assignments"][0]["scope_type"] == "disease"
    assert initial_body["assignments"][0]["scope_key"] == "DIS_WORKLOAD_ASSIGNED"
    assert initial_body["assignments"][0]["granted_at"]
    assert initial_body["activity"] == {
        "total_decisions": 0,
        "approved_decisions": 0,
        "retired_decisions": 0,
        "decisions_last_7_days": 0,
    }

    decision = client.patch(
        "/api/v1/catalog/review/diseases/DIS_WORKLOAD_ASSIGNED",
        headers=headers,
        json={
            "expected_status": "draft",
            "status": "approved",
            "reason": "Reviewed source evidence and catalog scope.",
        },
    )
    assert decision.status_code == 200

    updated = client.get("/api/v1/catalog/review/workload", headers=headers)
    assert updated.status_code == 200
    assert updated.json()["pending_total"] == 0
    assert updated.json()["activity"]["total_decisions"] == 1
    assert updated.json()["activity"]["approved_decisions"] == 1

    other_reviewer = _user_headers("reviewer", email_suffix="workload-other", grant_scopes=False)
    isolated = client.get(
        "/api/v1/catalog/review/workload",
        headers=other_reviewer,
    )
    assert isolated.status_code == 200
    assert isolated.json()["activity"]["total_decisions"] == 0
    assert isolated.json()["assignments"] == []


def test_reviewer_workload_requires_catalog_reviewer_role(
    client: TestClient,
) -> None:
    patient_headers = _user_headers("patient")
    response = client.get("/api/v1/catalog/review/workload", headers=patient_headers)
    assert response.status_code == 403

def test_review_history_filters_and_entry_detail_are_authorized(
    client: TestClient,
) -> None:
    db = TestingSessionLocal()
    try:
        db.add_all([
            Disease(
                code="DIS_HISTORY_DETAIL",
                name="History Detail Condition",
                description="A test catalog description.",
            ),
            Symptom(
                code="SYM_HISTORY_DETAIL",
                name="History Detail Symptom",
                description="A test symptom description.",
            ),
        ])
        db.commit()
    finally:
        db.close()

    reviewer_headers = _user_headers("reviewer")
    disease_decision = client.patch(
        "/api/v1/catalog/review/diseases/DIS_HISTORY_DETAIL",
        headers=reviewer_headers,
        json={
            "expected_status": "draft",
            "status": "approved",
            "reason": "Evidence checked for condition approval.",
        },
    )
    symptom_decision = client.patch(
        "/api/v1/catalog/review/symptoms/SYM_HISTORY_DETAIL",
        headers=reviewer_headers,
        json={
            "expected_status": "draft",
            "status": "in_review",
            "reason": "Need another source before approval.",
        },
    )
    assert disease_decision.status_code == 200
    assert symptom_decision.status_code == 200

    db = TestingSessionLocal()
    try:
        disease_event = db.query(CatalogReviewEvent).filter_by(
            target_key="DIS_HISTORY_DETAIL"
        ).one()
        disease_event_id = str(disease_event.id)
    finally:
        db.close()

    filtered = client.get(
        "/api/v1/catalog/review/history",
        headers=reviewer_headers,
        params={
            "target_type": "disease",
            "q": "condition approval",
            "date_from": "2020-01-01",
            "date_to": "2099-12-31",
        },
    )
    assert filtered.status_code == 200
    assert len(filtered.json()) == 1
    assert filtered.json()[0]["target_key"] == "DIS_HISTORY_DETAIL"

    invalid_dates = client.get(
        "/api/v1/catalog/review/history",
        headers=reviewer_headers,
        params={"date_from": "2099-01-01", "date_to": "2020-01-01"},
    )
    assert invalid_dates.status_code == 422

    detail = client.get(
        f"/api/v1/catalog/review/history/{disease_event_id}/entry",
        headers=reviewer_headers,
    )
    assert detail.status_code == 200
    assert detail.json()["entry"]["name"] == "History Detail Condition"
    assert detail.json()["entry"]["status"] == "approved"
    assert detail.json()["event"]["target_key"] == "DIS_HISTORY_DETAIL"

    other_reviewer = _user_headers(
        "reviewer", email_suffix="history-entry-other"
    )
    forbidden_detail = client.get(
        f"/api/v1/catalog/review/history/{disease_event_id}/entry",
        headers=other_reviewer,
    )
    assert forbidden_detail.status_code == 404

def test_reviewer_queue_search_and_offset_pagination_are_stable(
    client: TestClient,
) -> None:
    db = TestingSessionLocal()
    try:
        db.add_all([
            Disease(code="DIS_PAGE_A", name="Pagination Alpha"),
            Disease(code="DIS_PAGE_B", name="Pagination Beta"),
            Disease(code="DIS_PAGE_C", name="Pagination Gamma"),
            Disease(code="DIS_PAGE_D", name="Unrelated Condition"),
        ])
        db.commit()
    finally:
        db.close()

    headers = _user_headers("reviewer")
    first = client.get(
        "/api/v1/catalog/review/queue",
        headers=headers,
        params={"target_type": "disease", "q": "Pagination", "limit": 2},
    )
    assert first.status_code == 200
    first_items = first.json()
    assert [item["target_key"] for item in first_items] == [
        "DIS_PAGE_A", "DIS_PAGE_B", "DIS_PAGE_C"
    ]

    second = client.get(
        "/api/v1/catalog/review/queue",
        headers=headers,
        params={
            "target_type": "disease", "q": "Pagination",
            "limit": 2, "offset": 2,
        },
    )
    assert second.status_code == 200
    assert [item["target_key"] for item in second.json()] == ["DIS_PAGE_C"]

    empty = client.get(
        "/api/v1/catalog/review/queue",
        headers=headers,
        params={
            "target_type": "disease", "q": "Pagination",
            "limit": 2, "offset": 4,
        },
    )
    assert empty.status_code == 200
    assert empty.json() == []

    no_match = client.get(
        "/api/v1/catalog/review/queue",
        headers=headers,
        params={"target_type": "disease", "q": "No such catalog entry"},
    )
    assert no_match.status_code == 200
    assert no_match.json() == []



def test_pending_entry_inspection_returns_relationship_context_and_no_fake_evidence(
    client: TestClient,
) -> None:
    db = TestingSessionLocal()
    try:
        disease = Disease(code="DIS_INSPECT", name="Inspection Condition",
                          description="Condition description.", review_status="in_review")
        symptom = Symptom(code="SYM_INSPECT", name="Inspection Symptom",
                          description="Symptom description.", review_status="draft")
        db.add_all([disease, symptom])
        db.flush()
        db.add(DiseaseSymptom(
            disease_id=disease.id,
            symptom_id=symptom.id,
            relevance_weight=0.75,
            review_status="in_review",
        ))
        db.commit()
    finally:
        db.close()

    headers = _user_headers("reviewer")
    disease_detail = client.get(
        "/api/v1/catalog/review/queue/entry",
        headers=headers,
        params={"target_type": "disease", "target_key": "DIS_INSPECT"},
    )
    assert disease_detail.status_code == 200
    body = disease_detail.json()
    assert body["entry"]["name"] == "Inspection Condition"
    assert body["entry"]["status"] == "in_review"
    assert body["entry"]["description"] == "Condition description."
    assert body["evidence"]["references"] == []
    assert body["evidence"]["reference_support"] == "available"
    assert "No source references are attached" in body["evidence"]["message"]

    link_detail = client.get(
        "/api/v1/catalog/review/queue/entry",
        headers=headers,
        params={"target_type": "disease_symptom", "target_key": "DIS_INSPECT:SYM_INSPECT"},
    )
    assert link_detail.status_code == 200
    link = link_detail.json()["entry"]
    assert link["relevance_weight"] == 0.75
    assert {item["target_type"] for item in link["related_entries"]} == {
        "disease", "symptom"
    }


def test_pending_entry_inspection_enforces_role_scope_and_pending_state(
    client: TestClient,
) -> None:
    db = TestingSessionLocal()
    try:
        db.add_all([
            Disease(code="DIS_INSPECT_ALLOWED", name="Allowed Inspection"),
            Disease(code="DIS_INSPECT_DENIED", name="Denied Inspection"),
            _approved_disease("DIS_INSPECT_APPROVED", "Already Approved"),
        ])
        db.commit()
    finally:
        db.close()

    patient = client.get(
        "/api/v1/catalog/review/queue/entry",
        headers=_user_headers("patient"),
        params={"target_type": "disease", "target_key": "DIS_INSPECT_ALLOWED"},
    )
    assert patient.status_code == 403

    unassigned_headers = _user_headers(
        "reviewer", grant_scopes=False, email_suffix="inspect-unassigned"
    )
    # The fixture's reviewer identity is shared by role; remove its grants by
    # using a distinct reviewer identity with no active scope.
    db = TestingSessionLocal()
    try:
        reviewer = db.query(User).filter_by(
            email="reviewer-inspect-unassigned@example.com"
        ).one()
        db.query(CatalogReviewerScope).filter_by(reviewer_id=reviewer.id).delete()
        db.commit()
    finally:
        db.close()

    denied = client.get(
        "/api/v1/catalog/review/queue/entry",
        headers=unassigned_headers,
        params={"target_type": "disease", "target_key": "DIS_INSPECT_ALLOWED"},
    )
    assert denied.status_code == 403

    assigned_headers = _user_headers("reviewer", email_suffix="inspect-assigned")
    assigned = client.get(
        "/api/v1/catalog/review/queue/entry",
        headers=assigned_headers,
        params={"target_type": "disease", "target_key": "DIS_INSPECT_ALLOWED"},
    )
    assert assigned.status_code == 200

    approved = client.get(
        "/api/v1/catalog/review/queue/entry",
        headers=assigned_headers,
        params={"target_type": "disease", "target_key": "DIS_INSPECT_APPROVED"},
    )
    assert approved.status_code == 404

    missing = client.get(
        "/api/v1/catalog/review/queue/entry",
        headers=_user_headers("admin"),
        params={"target_type": "disease", "target_key": "DOES_NOT_EXIST"},
    )
    assert missing.status_code == 404


def test_catalog_source_reference_linking_inspection_and_removal_audit(
    client: TestClient,
) -> None:
    db = TestingSessionLocal()
    try:
        disease = Disease(
            code="DIS_SOURCE_LINK",
            name="Source Link Condition",
            review_status="in_review",
        )
        source = MedicalReference(
            title="Official Clinical Guidance",
            publisher="Public Health Authority",
            url="https://example.org/clinical-guidance",
            evidence_type="guideline",
            version="2026",
            review_status="draft",
        )
        db.add_all([disease, source])
        db.commit()
        reference_id = str(source.id)
    finally:
        db.close()

    reviewer_headers = _user_headers("reviewer")
    available = client.get(
        "/api/v1/catalog/review/references",
        headers=reviewer_headers,
        params={"q": "Clinical Guidance"},
    )
    assert available.status_code == 200
    assert len(available.json()) == 1
    assert available.json()[0]["review_status"] == "draft"

    linked = client.post(
        "/api/v1/catalog/review/queue/entry/references",
        headers=reviewer_headers,
        json={
            "target_type": "disease",
            "target_key": "DIS_SOURCE_LINK",
            "reference_id": reference_id,
            "reason": "Potentially relevant source for review.",
        },
    )
    assert linked.status_code == 201
    link_id = linked.json()["id"]

    inspected = client.get(
        "/api/v1/catalog/review/queue/entry",
        headers=reviewer_headers,
        params={"target_type": "disease", "target_key": "DIS_SOURCE_LINK"},
    )
    assert inspected.status_code == 200
    evidence = inspected.json()["evidence"]
    assert evidence["reference_support"] == "available"
    assert len(evidence["references"]) == 1
    assert evidence["references"][0]["title"] == "Official Clinical Guidance"
    assert evidence["references"][0]["review_status"] == "draft"
    assert "not clinical validation" in evidence["message"]

    duplicate = client.post(
        "/api/v1/catalog/review/queue/entry/references",
        headers=reviewer_headers,
        json={
            "target_type": "disease",
            "target_key": "DIS_SOURCE_LINK",
            "reference_id": reference_id,
            "reason": "Duplicate source link attempt.",
        },
    )
    assert duplicate.status_code == 409

    removed = client.post(
        f"/api/v1/catalog/review/queue/entry/references/{link_id}/remove",
        headers=reviewer_headers,
        json={"reason": "Source is not sufficiently relevant."},
    )
    assert removed.status_code == 200
    assert removed.json()["status"] == "removed"

    after_removal = client.get(
        "/api/v1/catalog/review/queue/entry",
        headers=reviewer_headers,
        params={"target_type": "disease", "target_key": "DIS_SOURCE_LINK"},
    )
    assert after_removal.status_code == 200
    assert after_removal.json()["evidence"]["references"] == []

    db = TestingSessionLocal()
    try:
        events = db.query(CatalogReferenceEvent).all()
        assert {event.event_type for event in events} == {"linked", "removed"}
    finally:
        db.close()


def test_catalog_source_reference_linking_requires_assigned_scope(
    client: TestClient,
) -> None:
    db = TestingSessionLocal()
    try:
        disease = Disease(code="DIS_SOURCE_SCOPE", name="Scoped Source Condition")
        source = MedicalReference(
            title="Source For Scope",
            publisher="Publisher",
            url="https://example.org/source-scope",
            evidence_type="review",
            version="1",
        )
        db.add_all([disease, source])
        db.commit()
        reference_id = str(source.id)
    finally:
        db.close()

    reviewer_headers = _user_headers(
        "reviewer", grant_scopes=False, email_suffix="source-unassigned"
    )
    response = client.post(
        "/api/v1/catalog/review/queue/entry/references",
        headers=reviewer_headers,
        json={
            "target_type": "disease",
            "target_key": "DIS_SOURCE_SCOPE",
            "reference_id": reference_id,
            "reason": "Attempt without a matching grant.",
        },
    )
    assert response.status_code == 403

    patient_response = client.get(
        "/api/v1/catalog/review/references",
        headers=_user_headers("patient"),
    )
    assert patient_response.status_code == 403


def test_admin_can_create_medical_reference_as_unapproved_draft(
    client: TestClient,
) -> None:
    payload = {
        "title": "New Medical Source",
        "publisher": "National Public Health Body",
        "url": "https://example.org/new-medical-source",
        "evidence_type": "guideline",
        "version": "2026.1",
        "published_on": "2026-01-15",
        "accessed_on": "2026-11-20",
        "content_sha256": "a" * 64,
        "reason": "Register source metadata for evidence review.",
    }
    denied = client.post(
        "/api/v1/admin/medical-references",
        headers=_user_headers("reviewer"),
        json=payload,
    )
    assert denied.status_code == 403

    admin_headers = _user_headers("admin")
    created = client.post(
        "/api/v1/admin/medical-references",
        headers=admin_headers,
        json=payload,
    )
    assert created.status_code == 201
    assert created.json()["review_status"] == "draft"
    assert created.json()["reviewed_at"] is None
    reference_id = created.json()["id"]

    in_review = client.post(
        f"/api/v1/admin/medical-references/{reference_id}/review",
        headers=admin_headers,
        json={
            "expected_status": "draft",
            "status": "in_review",
            "reason": "Begin source quality review.",
        },
    )
    assert in_review.status_code == 200
    assert in_review.json()["review_status"] == "in_review"

    approved = client.post(
        f"/api/v1/admin/medical-references/{reference_id}/review",
        headers=admin_headers,
        json={
            "expected_status": "in_review",
            "status": "approved",
            "reason": "Source metadata and currency checked.",
        },
    )
    assert approved.status_code == 200
    assert approved.json()["review_status"] == "approved"
    assert approved.json()["reviewed_by"]
    assert approved.json()["reviewed_at"]

    stale = client.post(
        f"/api/v1/admin/medical-references/{reference_id}/review",
        headers=admin_headers,
        json={
            "expected_status": "in_review",
            "status": "retired",
            "reason": "Stale decision should conflict.",
        },
    )
    assert stale.status_code == 409

    history = client.get(
        f"/api/v1/admin/medical-references/{reference_id}/history",
        headers=admin_headers,
    )
    assert history.status_code == 200
    assert sorted(event["event_type"] for event in history.json()) == sorted([
        "created", "status_changed", "status_changed"
    ])
    assert {event["new_status"] for event in history.json()} == {
        "draft", "in_review", "approved"
    }

    duplicate = client.post(
        "/api/v1/admin/medical-references",
        headers=admin_headers,
        json=payload,
    )
    assert duplicate.status_code == 409



def test_catalog_match_returns_only_approved_overlap_and_no_probability(
    client: TestClient,
) -> None:
    db = TestingSessionLocal()
    try:
        disease = _approved_disease("DIS_MATCH", "Catalog Match Condition")
        unreviewed_disease = Disease(
            code="DIS_MATCH_UNREVIEWED",
            name="Unreviewed Match Condition",
            is_active=True,
            review_status="in_review",
        )
        inactive_disease = _approved_disease("DIS_MATCH_INACTIVE", "Inactive Match Condition")
        inactive_disease.is_active = False
        fever = _approved_symptom("SYM_MATCH_FEVER", "Fever")
        cough = _approved_symptom("SYM_MATCH_COUGH", "Cough")
        draft = Symptom(
            code="SYM_MATCH_DRAFT",
            name="Draft Symptom",
            is_active=True,
            review_status="draft",
        )
        db.add_all([disease, unreviewed_disease, inactive_disease, fever, cough, draft])
        db.flush()
        db.add_all([
            _approved_link(disease, fever),
            _approved_link(disease, cough),
            _approved_link(inactive_disease, fever),
            DiseaseSymptom(
                disease_id=unreviewed_disease.id,
                symptom_id=fever.id,
                relevance_weight=1.0,
                review_status="in_review",
            ),
            DiseaseSymptom(
                disease_id=disease.id,
                symptom_id=draft.id,
                relevance_weight=1.0,
                review_status="approved",
                reviewed_by="reviewer-test",
                reviewed_at=datetime.now(timezone.utc),
            ),
        ])
        db.commit()
    finally:
        db.close()

    response = client.post(
        "/api/v1/symptoms/catalog-match",
        json={"symptom_ids": ["SYM_MATCH_FEVER"]},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["method"] == "approved_catalog_overlap"
    assert body["clinical_interpretation_performed"] is False
    assert body["disease_probability_provided"] is False
    assert len(body["results"]) == 1
    result = body["results"][0]
    assert result["disease_code"] == "DIS_MATCH"
    assert result["matched_symptom_count"] == 1
    assert result["catalog_symptom_count"] == 2
    assert result["catalog_overlap_ratio"] == 0.5
    assert result["matched_symptoms"][0]["symptom_code"] == "SYM_MATCH_FEVER"
    assert "not a probability" in body["disclaimer"]


def test_catalog_match_orders_by_confirmed_overlap_then_ratio(
    client: TestClient,
) -> None:
    db = TestingSessionLocal()
    try:
        broad = _approved_disease("DIS_MATCH_BROAD", "Broad Catalog Match")
        narrow = _approved_disease("DIS_MATCH_NARROW", "Narrow Catalog Match")
        fever = _approved_symptom("SYM_RANK_FEVER", "Fever")
        cough = _approved_symptom("SYM_RANK_COUGH", "Cough")
        headache = _approved_symptom("SYM_RANK_HEADACHE", "Headache")
        db.add_all([broad, narrow, fever, cough, headache])
        db.flush()
        db.add_all([
            _approved_link(broad, fever),
            _approved_link(broad, cough),
            _approved_link(broad, headache),
            _approved_link(narrow, fever),
        ])
        db.commit()
    finally:
        db.close()

    response = client.post(
        "/api/v1/symptoms/catalog-match",
        json={"symptom_ids": ["SYM_RANK_FEVER", "SYM_RANK_COUGH"]},
    )
    assert response.status_code == 200
    results = response.json()["results"]
    assert [item["disease_code"] for item in results] == [
        "DIS_MATCH_BROAD",
        "DIS_MATCH_NARROW",
    ]
    assert [item["matched_symptom_count"] for item in results] == [2, 1]
    assert [item["catalog_overlap_ratio"] for item in results] == [0.6667, 1.0]


def test_catalog_match_rejects_unknown_or_unapproved_symptom_ids(
    client: TestClient,
) -> None:
    response = client.post(
        "/api/v1/symptoms/catalog-match",
        json={"symptom_ids": ["SYM_DOES_NOT_EXIST"]},
    )
    assert response.status_code == 422


def test_catalog_match_rejects_duplicate_and_empty_symptom_lists(
    client: TestClient,
) -> None:
    duplicate = client.post(
        "/api/v1/symptoms/catalog-match",
        json={"symptom_ids": ["SYM_FEVER", "SYM_FEVER"]},
    )
    empty = client.post(
        "/api/v1/symptoms/catalog-match",
        json={"symptom_ids": []},
    )
    assert duplicate.status_code == 422
    assert empty.status_code == 422


def test_admin_unresolved_skin_image_storage_queue_paginates(client: TestClient) -> None:
    db = TestingSessionLocal()
    try:
        records = []
        for index, status in enumerate(("pending_upload", "unknown", "pending_upload")):
            prediction = Prediction(modality="skin_image", status="pending")
            db.add(prediction)
            db.flush()
            image = SkinImageAnalysis(
                prediction_id=prediction.id,
                object_key=f"skin-images/test-{index}.jpg",
                content_type="image/jpeg",
                image_sha256=("a" * 64),
                storage_status=status,
            )
            db.add(image)
            db.flush()
            records.append((image.id, image.created_at))
        db.commit()
    finally:
        db.close()

    headers = _user_headers("admin", email_suffix="storage-pagination")
    first = client.get(
        "/api/v1/admin/skin-image-storage/unresolved",
        params={"limit": 2, "offset": 0},
        headers=headers,
    )
    second = client.get(
        "/api/v1/admin/skin-image-storage/unresolved",
        params={"limit": 2, "offset": 2},
        headers=headers,
    )

    assert first.status_code == 200
    assert second.status_code == 200
    first_ids = [item["image_record_id"] for item in first.json()]
    second_ids = [item["image_record_id"] for item in second.json()]
    assert len(first_ids) == 2
    assert len(second_ids) == 1
    assert set(first_ids).isdisjoint(second_ids)
    assert set(first_ids + second_ids) == {str(record_id) for record_id, _ in records}


def test_admin_unresolved_skin_image_storage_queue_excludes_resolved_records(
    client: TestClient,
) -> None:
    db = TestingSessionLocal()
    try:
        prediction = Prediction(modality="skin_image", status="pending")
        db.add(prediction)
        db.flush()
        db.add(
            SkinImageAnalysis(
                prediction_id=prediction.id,
                object_key="skin-images/resolved-test.jpg",
                content_type="image/jpeg",
                image_sha256="b" * 64,
                storage_status="stored",
            )
        )
        db.commit()
    finally:
        db.close()

    response = client.get(
        "/api/v1/admin/skin-image-storage/unresolved",
        headers=_user_headers("admin", email_suffix="storage-resolved"),
    )
    assert response.status_code == 200
    assert response.json() == []


@pytest.mark.parametrize(
    ("params", "expected_status"),
    [
        ({"limit": 0}, 422),
        ({"limit": 201}, 422),
        ({"offset": -1}, 422),
        ({"offset": 100001}, 422),
    ],
)
def test_admin_unresolved_skin_image_storage_queue_validates_pagination(
    client: TestClient,
    params: dict[str, int],
    expected_status: int,
) -> None:
    response = client.get(
        "/api/v1/admin/skin-image-storage/unresolved",
        params=params,
        headers=_user_headers("admin", email_suffix="storage-pagination-validation"),
    )
    assert response.status_code == expected_status



def test_admin_skin_image_storage_history_is_authorized_and_metadata_only(
    client: TestClient,
) -> None:
    db = TestingSessionLocal()
    try:
        db.add(SkinImageStorageEvent(
            image_analysis_id=uuid4(),
            operator_identity="admin-test",
            event_type="verified_absent",
            previous_status="unknown",
            resulting_status="unknown",
            evidence_type="s3_head_not_found_observation",
            reason="Operator checked private storage state.",
        ))
        db.commit()
    finally:
        db.close()

    denied = client.get(
        "/api/v1/admin/skin-image-storage/history",
        headers=_user_headers("patient", email_suffix="storage-history-denied"),
    )
    assert denied.status_code == 403

    response = client.get(
        "/api/v1/admin/skin-image-storage/history",
        headers=_user_headers("admin", email_suffix="storage-history-admin"),
    )
    assert response.status_code == 200
    assert len(response.json()) == 1
    event = response.json()[0]
    assert event["event_type"] == "verified_absent"
    assert event["resulting_status"] == "unknown"
    assert event["reason"] == "Operator checked private storage state."
    assert not {"object_key", "image_sha256", "image_bytes", "patient_id", "prediction_id"} & set(event)



def test_admin_skin_image_storage_history_paginates_newest_first(
    client: TestClient,
) -> None:
    db = TestingSessionLocal()
    try:
        for index in range(3):
            db.add(SkinImageStorageEvent(
                image_analysis_id=uuid4(),
                operator_identity="admin-test",
                event_type="verified_absent",
                previous_status="unknown",
                resulting_status="unknown",
                evidence_type="s3_head_not_found_observation",
                reason=f"Operator reviewed unresolved item {index}.",
            ))
        db.commit()
    finally:
        db.close()

    headers = _user_headers("admin", email_suffix="storage-history-pagination")
    first = client.get(
        "/api/v1/admin/skin-image-storage/history",
        params={"limit": 2, "offset": 0},
        headers=headers,
    )
    second = client.get(
        "/api/v1/admin/skin-image-storage/history",
        params={"limit": 2, "offset": 2},
        headers=headers,
    )
    assert first.status_code == second.status_code == 200
    first_ids = [item["event_id"] for item in first.json()]
    second_ids = [item["event_id"] for item in second.json()]
    assert len(first_ids) == 2
    assert len(second_ids) == 1
    assert set(first_ids).isdisjoint(second_ids)
    assert len(set(first_ids + second_ids)) == 3


@pytest.mark.parametrize("operation", ["update", "delete"])
def test_skin_image_storage_audit_events_are_immutable(
    client: TestClient,
    operation: str,
) -> None:
    db = TestingSessionLocal()
    try:
        event = SkinImageStorageEvent(
            image_analysis_id=uuid4(),
            operator_identity="admin-test",
            event_type="verified_absent",
            previous_status="unknown",
            resulting_status="unknown",
            evidence_type="s3_head_not_found_observation",
            reason="Immutable audit event test.",
        )
        db.add(event)
        db.commit()
        if operation == "update":
            event.reason = "Attempted audit alteration."
        else:
            db.delete(event)
        with pytest.raises(ValueError, match="immutable|cannot be deleted"):
            db.flush()
    finally:
        db.rollback()
        db.close()


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("event_type", "unexpected"),
        ("previous_status", "unexpected"),
        ("resulting_status", "unexpected"),
        ("operator_identity", "  "),
        ("reason", "short"),
    ],
)
def test_skin_image_storage_audit_events_enforce_database_constraints(
    client: TestClient,
    field: str,
    value: str,
) -> None:
    db = TestingSessionLocal()
    try:
        event_data = {
            "image_analysis_id": uuid4(),
            "operator_identity": "admin-test",
            "event_type": "verified_absent",
            "previous_status": "unknown",
            "resulting_status": "unknown",
            "evidence_type": "s3_head_not_found_observation",
            "reason": "Operator checked private storage state.",
        }
        event_data[field] = value
        db.add(SkinImageStorageEvent(**event_data))
        with pytest.raises(IntegrityError):
            db.commit()
    finally:
        db.rollback()
        db.close()


@pytest.mark.parametrize(
    "params",
    [
        {"limit": 0},
        {"limit": 201},
        {"offset": -1},
    ],
)
def test_admin_skin_image_storage_history_validates_pagination(
    client: TestClient,
    params: dict[str, int],
) -> None:
    response = client.get(
        "/api/v1/admin/skin-image-storage/history",
        params=params,
        headers=_user_headers("admin", email_suffix="storage-history-pagination-bounds"),
    )
    assert response.status_code == 422


def test_admin_skin_image_storage_history_returns_empty_after_last_page(
    client: TestClient,
) -> None:
    headers = _user_headers("admin", email_suffix="storage-history-empty-page")
    response = client.get(
        "/api/v1/admin/skin-image-storage/history",
        params={"limit": 10, "offset": 100},
        headers=headers,
    )
    assert response.status_code == 200
    assert response.json() == []


@pytest.mark.parametrize(
    ("present", "expected_status", "expected_event"),
    [
        (True, "stored", "verified_present"),
        (False, "unknown", "verified_absent"),
    ],
)
def test_admin_reconciles_unresolved_image_storage_safely(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    present: bool,
    expected_status: str,
    expected_event: str,
) -> None:
    db = TestingSessionLocal()
    try:
        prediction = Prediction(modality="skin_image", status="pending")
        db.add(prediction)
        db.flush()
        image = SkinImageAnalysis(
            prediction_id=prediction.id,
            object_key="skin-images/reconciliation-test.jpg",
            content_type="image/jpeg",
            image_sha256="c" * 64,
            storage_status="unknown",
        )
        db.add(image)
        db.commit()
        image_id = image.id
    finally:
        db.close()

    class FakeStorage:
        def verify_private(self, object_key, expected_sha256, expected_content_type):
            assert object_key == "skin-images/reconciliation-test.jpg"
            assert expected_sha256 == "c" * 64
            assert expected_content_type == "image/jpeg"
            return present

    monkeypatch.setattr(admin_api, "build_skin_image_storage", FakeStorage)
    response = client.post(
        f"/api/v1/admin/skin-image-storage/{image_id}/verify",
        params={"reason": "Operator checked object metadata."},
        headers=_user_headers("admin", email_suffix=f"storage-verify-{present}"),
    )
    assert response.status_code == 200
    assert response.json()["storage_status"] == expected_status
    assert response.json()["verified_present"] is present
    assert response.json()["automatic_cleanup_blocked"] is (not present)

    db = TestingSessionLocal()
    try:
        image = db.get(SkinImageAnalysis, image_id)
        event = db.query(SkinImageStorageEvent).one()
        assert image.storage_status == expected_status
        assert event.event_type == expected_event
        assert event.resulting_status == expected_status
    finally:
        db.close()




def test_admin_verifies_pending_upload_and_rejects_repeat_reconciliation(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = TestingSessionLocal()
    try:
        prediction = Prediction(modality="skin_image", status="pending")
        db.add(prediction)
        db.flush()
        image = SkinImageAnalysis(
            prediction_id=prediction.id,
            object_key="skin-images/pending-verification.jpg",
            content_type="image/jpeg",
            image_sha256="a" * 64,
            storage_status="pending_upload",
        )
        db.add(image)
        db.commit()
        image_id = image.id
    finally:
        db.close()

    class PresentStorage:
        def verify_private(self, *args, **kwargs):
            return True

    monkeypatch.setattr(admin_api, "build_skin_image_storage", PresentStorage)
    headers = _user_headers("admin", email_suffix="pending-verify")
    first = client.post(
        f"/api/v1/admin/skin-image-storage/{image_id}/verify",
        params={"reason": "Confirmed pending upload object."},
        headers=headers,
    )
    second = client.post(
        f"/api/v1/admin/skin-image-storage/{image_id}/verify",
        params={"reason": "Attempted repeated verification."},
        headers=headers,
    )

    assert first.status_code == 200
    assert first.json()["storage_status"] == "stored"
    assert second.status_code == 404
    db = TestingSessionLocal()
    try:
        image = db.get(SkinImageAnalysis, image_id)
        events = db.query(SkinImageStorageEvent).all()
        assert image.storage_status == "stored"
        assert len(events) == 1
        assert events[0].previous_status == "pending_upload"
        assert events[0].event_type == "verified_present"
    finally:
        db.close()


@pytest.mark.parametrize(
    ("failure", "expected_status"),
    [
        ("unavailable", 503),
        ("integrity", 409),
    ],
)
def test_admin_storage_verification_failures_leave_upload_unresolved(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
    expected_status: int,
) -> None:
    db = TestingSessionLocal()
    try:
        prediction = Prediction(modality="skin_image", status="pending")
        db.add(prediction)
        db.flush()
        image = SkinImageAnalysis(
            prediction_id=prediction.id,
            object_key="skin-images/verification-failure.jpg",
            content_type="image/jpeg",
            image_sha256="d" * 64,
            storage_status="unknown",
        )
        db.add(image)
        db.commit()
        image_id = image.id
    finally:
        db.close()

    class FailingStorage:
        def verify_private(self, *args, **kwargs):
            if failure == "integrity":
                raise admin_api.SkinImageStorageIntegrityError("metadata mismatch")
            raise RuntimeError("storage unavailable")

    monkeypatch.setattr(admin_api, "build_skin_image_storage", FailingStorage)
    response = client.post(
        f"/api/v1/admin/skin-image-storage/{image_id}/verify",
        params={"reason": "Operator investigated storage failure."},
        headers=_user_headers("admin", email_suffix=f"storage-failure-{failure}"),
    )
    assert response.status_code == expected_status

    db = TestingSessionLocal()
    try:
        image = db.get(SkinImageAnalysis, image_id)
        assert image.storage_status == "unknown"
        assert db.query(SkinImageStorageEvent).count() == 0
    finally:
        db.close()


@pytest.mark.parametrize("reason", ["        ", "short"])
def test_admin_storage_verification_rejects_invalid_reason(
    client: TestClient,
    reason: str,
) -> None:
    response = client.post(
        f"/api/v1/admin/skin-image-storage/{uuid4()}/verify",
        params={"reason": reason},
        headers=_user_headers("admin", email_suffix="storage-invalid-reason"),
    )
    assert response.status_code == 422


def test_admin_storage_verification_rejects_resolved_or_missing_record(
    client: TestClient,
) -> None:
    db = TestingSessionLocal()
    try:
        prediction = Prediction(modality="skin_image", status="pending")
        db.add(prediction)
        db.flush()
        image = SkinImageAnalysis(
            prediction_id=prediction.id,
            object_key="skin-images/already-stored.jpg",
            content_type="image/jpeg",
            image_sha256="e" * 64,
            storage_status="stored",
        )
        db.add(image)
        db.commit()
        resolved_id = image.id
    finally:
        db.close()

    headers = _user_headers("admin", email_suffix="storage-resolved-verify")
    for image_id in (resolved_id, uuid4()):
        response = client.post(
            f"/api/v1/admin/skin-image-storage/{image_id}/verify",
            params={"reason": "Operator checked record eligibility."},
            headers=headers,
        )
        assert response.status_code == 404


def test_admin_absent_pending_upload_remains_pending_for_delayed_put(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = TestingSessionLocal()
    try:
        prediction = Prediction(modality="skin_image", status="pending")
        db.add(prediction)
        db.flush()
        image = SkinImageAnalysis(
            prediction_id=prediction.id,
            object_key="skin-images/pending-absent.jpg",
            content_type="image/jpeg",
            image_sha256="f" * 64,
            storage_status="pending_upload",
        )
        db.add(image)
        db.commit()
        image_id = image.id
    finally:
        db.close()

    class AbsentStorage:
        def verify_private(self, *args, **kwargs):
            return False

    monkeypatch.setattr(admin_api, "build_skin_image_storage", AbsentStorage)
    response = client.post(
        f"/api/v1/admin/skin-image-storage/{image_id}/verify",
        params={"reason": "Checked pending upload visibility."},
        headers=_user_headers("admin", email_suffix="pending-absent"),
    )

    assert response.status_code == 200
    assert response.json()["storage_status"] == "pending_upload"
    assert response.json()["automatic_cleanup_blocked"] is True
    db = TestingSessionLocal()
    try:
        image = db.get(SkinImageAnalysis, image_id)
        event = db.query(SkinImageStorageEvent).one()
        assert image.storage_status == "pending_upload"
        assert event.previous_status == "pending_upload"
        assert event.resulting_status == "pending_upload"
        assert event.event_type == "verified_absent"
    finally:
        db.close()


def test_admin_storage_verification_trims_audit_reason(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = TestingSessionLocal()
    try:
        prediction = Prediction(modality="skin_image", status="pending")
        db.add(prediction)
        db.flush()
        image = SkinImageAnalysis(
            prediction_id=prediction.id,
            object_key="skin-images/reason-trim.jpg",
            content_type="image/jpeg",
            image_sha256="9" * 64,
            storage_status="unknown",
        )
        db.add(image)
        db.commit()
        image_id = image.id
    finally:
        db.close()

    class PresentStorage:
        def verify_private(self, *args, **kwargs):
            return True

    monkeypatch.setattr(admin_api, "build_skin_image_storage", PresentStorage)
    response = client.post(
        f"/api/v1/admin/skin-image-storage/{image_id}/verify",
        params={"reason": "  Confirmed object metadata.  "},
        headers=_user_headers("admin", email_suffix="reason-trim"),
    )
    assert response.status_code == 200
    db = TestingSessionLocal()
    try:
        event = db.query(SkinImageStorageEvent).one()
        assert event.reason == "Confirmed object metadata."
    finally:
        db.close()



def test_catalog_match_request_trims_symptom_ids() -> None:
    payload = CatalogMatchRequest(symptom_ids=[" SYM_FEVER "])
    assert payload.symptom_ids == ["SYM_FEVER"]


def test_catalog_match_request_accepts_maximum_symptom_count() -> None:
    payload = CatalogMatchRequest(
        symptom_ids=[f"SYM_{index}" for index in range(20)]
    )
    assert len(payload.symptom_ids) == 20


def test_catalog_match_request_rejects_more_than_maximum_symptom_count() -> None:
    with pytest.raises(ValueError):
        CatalogMatchRequest(
            symptom_ids=[f"SYM_{index}" for index in range(21)]
        )
