"""PostgreSQL concurrency regression for shared authentication throttling.

This test is exercised by the backend CI job, which provisions PostgreSQL and
applies Alembic migrations before running pytest. It skips on SQLite-only runs.
"""

from concurrent.futures import ThreadPoolExecutor
import os
import hashlib
import hmac
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import delete

from app.core.auth_rate_limit import enforce_auth_rate_limit
from app.core.config import get_settings
from app.db.session import SessionLocal, engine
from app.models.auth_rate_limit import AuthRateLimitBucket


def test_postgres_auth_rate_limit_upsert_is_race_safe_across_sessions() -> None:
    """Only the configured number of concurrent requests may pass one bucket."""
    if os.environ.get("CI", "").lower() != "true":
        pytest.skip("PostgreSQL concurrency test runs in the configured CI service.")
    if engine.dialect.name != "postgresql":
        pytest.skip("PostgreSQL concurrency test requires PostgreSQL.")

    identity = f"concurrency-{uuid4()}@example.invalid"
    scope = "concurrency_test"
    limit = 5
    settings = get_settings()
    message = f"{scope}:{identity.strip().lower()}".encode("utf-8")
    bucket_key = hmac.new(
        settings.app_secret_key.encode("utf-8"), message, hashlib.sha256
    ).hexdigest()

    def attempt() -> str:
        db = SessionLocal()
        try:
            enforce_auth_rate_limit(
                db,
                scope,
                identity,
                limit=limit,
                window_seconds=300,
            )
            return "allowed"
        except HTTPException as exc:
            if exc.status_code != 429:
                raise
            return "limited"
        finally:
            db.close()

    try:
        with ThreadPoolExecutor(max_workers=10) as executor:
            outcomes = list(executor.map(lambda _: attempt(), range(20)))

        assert outcomes.count("allowed") == limit
        assert outcomes.count("limited") == 20 - limit
    finally:
        db = SessionLocal()
        try:
            db.execute(
                delete(AuthRateLimitBucket).where(
                    AuthRateLimitBucket.bucket_key == bucket_key
                )
            )
            db.commit()
        finally:
            db.close()
