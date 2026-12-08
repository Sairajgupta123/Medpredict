"""Focused regression tests for authentication rate-limit scopes and worker behavior."""

from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select, update
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import models  # noqa: F401 - register ORM metadata
from app.db.base import Base
from app.db.session import get_db
from app.main import app

engine = create_engine(
    "sqlite+pysqlite:///:memory:",
    connect_args={"check_same_thread": False},
    poolclass=StaticPool,
)
TestingSessionLocal = sessionmaker(
    bind=engine,
    autoflush=False,
    autocommit=False,
    expire_on_commit=False,
)


@pytest.fixture()
def client():
    """Create an isolated schema and override the request database dependency."""
    Base.metadata.create_all(bind=engine)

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
    Base.metadata.drop_all(bind=engine)


def test_email_verification_request_is_limited_after_three_attempts(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verification requests share the documented three-per-hour email bucket."""
    from app.api.v1 import auth

    monkeypatch.setattr(auth, "send_email_verification_email", lambda *_: None)
    registration = client.post(
        "/api/v1/auth/register",
        json={"email": "verify-limit@example.com", "password": "StrongPass123!"},
    )
    assert registration.status_code == 201

    for _ in range(3):
        response = client.post(
            "/api/v1/auth/email-verification/request",
            json={"email": "VERIFY-LIMIT@example.com"},
        )
        assert response.status_code == 202
        assert "instructions will be sent" in response.json()["message"]

    limited = client.post(
        "/api/v1/auth/email-verification/request",
        json={"email": "verify-limit@example.com"},
    )
    assert limited.status_code == 429
    assert limited.json()["detail"] == (
        "Too many authentication attempts. Please try again later."
    )
    assert 1 <= int(limited.headers["retry-after"]) <= 3600


def test_authentication_rate_limit_scopes_are_independent(
    client: TestClient,
) -> None:
    """Password-reset and verification requests do not consume each other's buckets."""
    email = "shared-identity@example.com"

    for _ in range(3):
        reset = client.post(
            "/api/v1/auth/password-reset/request", json={"email": email}
        )
        assert reset.status_code == 202

    for _ in range(3):
        verification = client.post(
            "/api/v1/auth/email-verification/request", json={"email": email}
        )
        assert verification.status_code == 202

    reset_limited = client.post(
        "/api/v1/auth/password-reset/request", json={"email": email}
    )
    verification_limited = client.post(
        "/api/v1/auth/email-verification/request", json={"email": email}
    )
    assert reset_limited.status_code == 429
    assert verification_limited.status_code == 429
    assert reset_limited.headers["retry-after"] == "3600"
    assert verification_limited.headers["retry-after"] == "3600"


def test_auth_rate_limit_worker_runs_a_bounded_cleanup_batch(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The scheduled worker uses the shared DB session and honors its batch bound."""
    from app.models.auth_rate_limit import AuthRateLimitBucket
    from app.workers import auth_rate_limit_cleanup

    monkeypatch.setattr(
        auth_rate_limit_cleanup, "SessionLocal", TestingSessionLocal
    )

    for email in (
        "cleanup-one@example.com",
        "cleanup-two@example.com",
        "cleanup-three@example.com",
    ):
        response = client.post(
            "/api/v1/auth/password-reset/request", json={"email": email}
        )
        assert response.status_code == 202

    db = TestingSessionLocal()
    try:
        db.execute(
            update(AuthRateLimitBucket).values(
                window_started_at=datetime.now(timezone.utc) - timedelta(days=3)
            )
        )
        db.commit()
    finally:
        db.close()

    deleted = auth_rate_limit_cleanup.run_cleanup_batch(limit=2)
    assert deleted == 2

    db = TestingSessionLocal()
    try:
        remaining = db.scalars(select(AuthRateLimitBucket)).all()
        assert len(remaining) == 1
    finally:
        db.close()


@pytest.mark.parametrize("limit", [0, -1, 1001])
def test_auth_rate_limit_worker_rejects_invalid_batch_sizes(
    limit: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Invalid cleanup limits fail before opening a database session."""
    from app.workers import auth_rate_limit_cleanup

    def unexpected_session():
        raise AssertionError("A session must not be opened for an invalid batch size.")

    monkeypatch.setattr(auth_rate_limit_cleanup, "SessionLocal", unexpected_session)
    with pytest.raises(ValueError, match="between 1 and 1000"):
        auth_rate_limit_cleanup.run_cleanup_batch(limit=limit)
