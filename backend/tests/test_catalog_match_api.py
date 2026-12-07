"""API regression tests for the research-only catalog-match endpoint."""

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.db.base import Base
from app.db.session import get_db
from app.main import app

_engine = create_engine(
    "sqlite+pysqlite:///:memory:",
    connect_args={"check_same_thread": False},
    poolclass=StaticPool,
)
_Session = sessionmaker(bind=_engine, autoflush=False, autocommit=False)


@pytest.fixture()
def client():
    Base.metadata.create_all(bind=_engine)

    def override_get_db():
        db = _Session()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_get_db
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()
    Base.metadata.drop_all(bind=_engine)


def test_catalog_match_rejects_unknown_symptom_id(client: TestClient) -> None:
    response = client.post(
        "/api/v1/symptoms/catalog-match",
        json={"symptom_ids": ["SYM_NOT_APPROVED"]},
    )

    assert response.status_code == 422
    assert response.json()["detail"] == (
        "One or more symptom IDs are not in the approved catalog."
    )


@pytest.mark.parametrize(
    "payload",
    [
        {"symptom_ids": []},
        {"symptom_ids": ["  "]},
        {"symptom_ids": ["SYM_A", " SYM_A "]},
        {"symptom_ids": ["SYM_A"], "unexpected": True},
    ],
)
def test_catalog_match_rejects_invalid_request(
    client: TestClient, payload: dict
) -> None:
    response = client.post("/api/v1/symptoms/catalog-match", json=payload)
    assert response.status_code == 422
