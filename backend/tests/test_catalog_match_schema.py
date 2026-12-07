import pytest
from pydantic import ValidationError

from app.schemas.catalog_match import CatalogMatchRequest


def test_catalog_match_request_rejects_blank_symptom_id() -> None:
    with pytest.raises(ValidationError):
        CatalogMatchRequest(symptom_ids=["   "])


def test_catalog_match_request_rejects_duplicate_ids_after_trimming() -> None:
    with pytest.raises(ValidationError):
        CatalogMatchRequest(symptom_ids=["SYM_FEVER", " SYM_FEVER "])


def test_catalog_match_request_rejects_unexpected_fields() -> None:
    with pytest.raises(ValidationError):
        CatalogMatchRequest(symptom_ids=["SYM_FEVER"], extra_field="unexpected")
