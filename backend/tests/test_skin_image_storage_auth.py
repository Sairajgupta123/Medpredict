"""Authorization boundary tests for skin-image storage reconciliation."""

from uuid import uuid4

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import models  # noqa: F401
from app.core.security import create_access_token
from app.db.base import Base
from app.db.session import get_db
from app.main import app
from app.models.prediction import Prediction, SkinImageAnalysis
from app.models.user import User

_engine = create_engine(
    "sqlite+pysqlite:///:memory:",
    connect_args={"check_same_thread": False},
    poolclass=StaticPool,
)
_Session = sessionmaker(bind=_engine, autoflush=False, autocommit=False, expire_on_commit=False)


def test_non_admin_cannot_verify_skin_image_storage():
    Base.metadata.create_all(bind=_engine)

    def override_get_db():
        db = _Session()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_get_db
    try:
        with _Session() as db:
            user = User(
                email="patient-storage-auth@example.com",
                password_hash="test-only-not-used",
                role="patient",
            )
            prediction = Prediction(modality="skin_image", status="pending")
            db.add_all([user, prediction])
            db.flush()
            image = SkinImageAnalysis(
                prediction_id=prediction.id,
                object_key=f"skin-images/{uuid4()}.jpg",
                content_type="image/jpeg",
                image_sha256="f" * 64,
                storage_status="unknown",
            )
            db.add(image)
            db.commit()
            image_id = image.id
            token = create_access_token(user.id)

        with TestClient(app) as client:
            response = client.post(
                f"/api/v1/admin/skin-image-storage/{image_id}/verify",
                params={"reason": "Unauthorized verification attempt."},
                headers={"Authorization": f"Bearer {token}"},
            )
        assert response.status_code == 403

        with _Session() as db:
            image = db.get(SkinImageAnalysis, image_id)
            assert image.storage_status == "unknown"
    finally:
        app.dependency_overrides.clear()
        Base.metadata.drop_all(bind=_engine)
