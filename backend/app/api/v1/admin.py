"""Administrator-only operational governance overview."""

from datetime import datetime, timezone
from uuid import UUID

from fastapi import APIRouter, HTTPException, Query
from sqlalchemy import func, select

from app.api.dependencies import Administrator, DbSession
from app.models.catalog import CatalogReviewEvent, Disease, DiseaseSymptom, Symptom
from app.models.prediction import SkinImageAnalysis, SkinImageReviewEvent
from app.models.skin_image_storage_event import SkinImageStorageEvent
from app.services.prediction_history import has_active_skin_image_consent
from app.services.skin_image_storage import DisabledSkinImageStorage, SkinImageStorageIntegrityError
from app.services.skin_image_storage_factory import build_skin_image_storage
from app.models.user import RoleProvisioningEvent, User
from app.models.reviewer_scope import CatalogReviewerScope, CatalogReviewerScopeEvent
from app.models.knowledge import MedicalReference, MedicalReferenceEvent
from app.schemas.knowledge import (
    MedicalReferenceCreate,
    MedicalReferenceRead,
    MedicalReferenceReviewRequest,
)
from app.schemas.admin import (
    ReviewerScopeCreate,
    ReviewerScopeEventRead,
    ReviewerScopeRead,
    ReviewerScopeRevoke,
)

router = APIRouter(prefix="/admin", tags=["Administration"])


def _status_counts(db: DbSession, model) -> dict[str, int]:
    """Count records by review lifecycle state without exposing clinical content."""
    rows = db.execute(
        select(model.review_status, func.count())
        .group_by(model.review_status)
    ).all()
    return {status: count for status, count in rows}


@router.get("/skin-image-storage/unresolved")
def list_unresolved_skin_image_storage(
    administrator: Administrator,
    db: DbSession,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0, le=100000),
) -> list[dict]:
    """List ambiguous image uploads for operator investigation without mutating them.

    This is intentionally read-only: age alone cannot prove an upload has stopped,
    and the storage adapter does not expose a provider-neutral fencing primitive.
    Object keys, hashes, image bytes and patient identifiers are never returned.
    """
    now = datetime.now(timezone.utc)
    records = db.scalars(
        select(SkinImageAnalysis)
        .where(SkinImageAnalysis.storage_status.in_(("pending_upload", "unknown")))
        .order_by(SkinImageAnalysis.created_at.asc(), SkinImageAnalysis.id.asc())
        .offset(offset)
        .limit(limit)
    ).all()
    return [
        {
            "image_record_id": str(record.id),
            "storage_status": record.storage_status,
            "created_at": record.created_at,
            "retention_expires_at": record.retention_expires_at,
            "age_seconds": max(
                0,
                int((now - (
                    record.created_at
                    if record.created_at.tzinfo is not None
                    else record.created_at.replace(tzinfo=timezone.utc)
                )).total_seconds()),
            ),
            "automatic_cleanup_blocked": True,
        }
        for record in records
    ]




@router.post("/skin-image-storage/{image_record_id}/verify")
def verify_unresolved_skin_image_storage(
    image_record_id: UUID,
    administrator: Administrator,
    db: DbSession,
    reason: str = Query(min_length=8, max_length=500),
) -> dict:
    """Reconcile an ambiguous upload only when private object metadata matches.

    A not-found observation never marks an upload failed: an earlier PUT may
    still complete after the HEAD request. Only a positive digest/type/size
    match can transition the record to stored.
    """
    reason = reason.strip()
    if len(reason) < 8:
        raise HTTPException(
            status_code=422,
            detail="Reconciliation reason must contain at least 8 non-whitespace characters.",
        )
    image_record = db.scalar(
        select(SkinImageAnalysis)
        .where(
            SkinImageAnalysis.id == image_record_id,
            SkinImageAnalysis.storage_status.in_(("pending_upload", "unknown")),
        )
        .with_for_update()
    )
    if image_record is None:
        raise HTTPException(status_code=404, detail="Unresolved image upload not found.")

    try:
        storage = build_skin_image_storage()
        if isinstance(storage, DisabledSkinImageStorage):
            raise RuntimeError("Private image storage is not configured.")
        present = storage.verify_private(
            image_record.object_key,
            expected_sha256=image_record.image_sha256,
            expected_content_type=image_record.content_type,
        )
    except SkinImageStorageIntegrityError as exc:
        db.rollback()
        raise HTTPException(
            status_code=409,
            detail="Stored object metadata failed integrity verification; upload remains unresolved.",
        ) from exc
    except Exception as exc:
        db.rollback()
        raise HTTPException(
            status_code=503,
            detail="Private storage verification is unavailable; upload remains unresolved.",
        ) from exc

    previous_status = image_record.storage_status
    if present:
        image_record.storage_status = "stored"
        event_type = "verified_present"
        resulting_status = "stored"
        evidence_type = "s3_head_sha256_content_type_size_encryption"
        message = "Private image object verified and marked stored."
    else:
        event_type = "verified_absent"
        resulting_status = previous_status
        evidence_type = "s3_head_not_found_observation"
        message = (
            "Object was not visible during verification. Upload remains unresolved "
            "because a delayed storage write cannot be ruled out."
        )

    db.add(SkinImageStorageEvent(
        image_analysis_id=image_record.id,
        operator_identity=str(administrator.id),
        event_type=event_type,
        previous_status=previous_status,
        resulting_status=resulting_status,
        evidence_type=evidence_type,
        reason=reason.strip(),
    ))
    db.commit()
    return {
        "image_record_id": str(image_record.id),
        "storage_status": resulting_status,
        "verified_present": present,
        "automatic_cleanup_blocked": not present,
        "message": message,
    }


@router.get("/skin-image-storage/history")
def list_skin_image_storage_history(
    administrator: Administrator,
    db: DbSession,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> list[dict]:
    """Return append-only storage reconciliation history to administrators.

    This endpoint exposes operational audit metadata only; it never returns
    object keys, hashes, image bytes, prediction IDs, or patient identifiers.
    """
    events = db.scalars(
        select(SkinImageStorageEvent)
        .order_by(
            SkinImageStorageEvent.created_at.desc(),
            SkinImageStorageEvent.id.desc(),
        )
        .offset(offset)
        .limit(limit)
    ).all()
    return [
        {
            "event_id": str(event.id),
            "image_record_id": str(event.image_analysis_id),
            "operator_identity": event.operator_identity,
            "event_type": event.event_type,
            "previous_status": event.previous_status,
            "resulting_status": event.resulting_status,
            "evidence_type": event.evidence_type,
            "reason": event.reason,
            "created_at": event.created_at,
        }
        for event in events
    ]


@router.get("/governance")
def read_governance_overview(
    administrator: Administrator,
    db: DbSession,
    history_limit: int = Query(default=20, ge=1, le=50),
) -> dict:
    """Return aggregate governance metrics and recent role-provisioning events."""
    role_rows = db.execute(
        select(User.role, User.is_active, func.count())
        .group_by(User.role, User.is_active)
    ).all()
    accounts = {
        role: {"active": 0, "inactive": 0}
        for role in ("patient", "reviewer", "admin")
    }
    for role, is_active, count in role_rows:
        accounts.setdefault(role, {"active": 0, "inactive": 0})[
            "active" if is_active else "inactive"
        ] = count

    provisioning_events = db.scalars(
        select(RoleProvisioningEvent)
        .order_by(
            RoleProvisioningEvent.created_at.desc(),
            RoleProvisioningEvent.id.desc(),
        )
        .limit(history_limit)
    ).all()
    image_storage_rows = db.execute(
        select(SkinImageAnalysis.storage_status, func.count())
        .group_by(SkinImageAnalysis.storage_status)
    ).all()
    image_storage = {state: count for state, count in image_storage_rows}

    return {
        "accounts": accounts,
        "skin_image_storage": image_storage,
        "catalog": {
            "diseases": _status_counts(db, Disease),
            "symptoms": _status_counts(db, Symptom),
            "disease_symptom_links": _status_counts(db, DiseaseSymptom),
        },
        "recent_role_changes": [
            {
                "id": event.id,
                "target_user_id": event.target_user_id,
                "previous_role": event.previous_role,
                "new_role": event.new_role,
                "operator_identity": event.operator_identity,
                "reason": event.reason,
                "created_at": event.created_at,
            }
            for event in provisioning_events
        ],
    }

def _scope_key_filter(scope_type: str, scope_key: str | None):
    statement = select(CatalogReviewerScope).where(
        CatalogReviewerScope.scope_type == scope_type
    )
    if scope_key is None:
        return statement.where(CatalogReviewerScope.scope_key.is_(None))
    return statement.where(CatalogReviewerScope.scope_key == scope_key)


def _validate_scope_target(db: DbSession, scope_type: str, scope_key: str | None) -> None:
    """Ensure exact assignments refer to existing catalog keys."""
    if scope_key is None:
        if scope_type == "skin_image":
            raise HTTPException(
                status_code=422,
                detail="Skin-image reviewer scopes must identify one prediction UUID.",
            )
        return
    if scope_type == "disease":
        exists = db.scalar(select(Disease.id).where(Disease.code == scope_key))
    elif scope_type == "symptom":
        exists = db.scalar(select(Symptom.id).where(Symptom.code == scope_key))
    elif scope_type == "skin_image":
        try:
            prediction_id = UUID(scope_key)
        except ValueError as exc:
            raise HTTPException(
                status_code=422,
                detail="Skin-image scopes must use a prediction UUID.",
            ) from exc
        exists = db.scalar(
            select(SkinImageAnalysis.id).where(
                SkinImageAnalysis.prediction_id == prediction_id
            )
        )
    else:
        parts = scope_key.split(":")
        if len(parts) != 2 or not all(parts):
            raise HTTPException(
                status_code=422,
                detail="Disease-symptom scopes must use DISEASE_CODE:SYMPTOM_CODE.",
            )
        disease_id = db.scalar(select(Disease.id).where(Disease.code == parts[0]))
        symptom_id = db.scalar(select(Symptom.id).where(Symptom.code == parts[1]))
        exists = disease_id and symptom_id
    if not exists:
        raise HTTPException(status_code=404, detail="The requested catalog scope was not found.")


@router.get("/reviewers")
def list_eligible_reviewers(
    administrator: Administrator,
    db: DbSession,
) -> list[dict]:
    """List active, verified reviewer accounts for scoped assignment."""
    reviewers = db.scalars(
        select(User)
        .where(
            User.role == "reviewer",
            User.is_active.is_(True),
            User.email_verified.is_(True),
        )
        .order_by(User.email.asc())
    ).all()
    return [
        {
            "id": str(user.id),
            "email": user.email,
            "display_name": user.display_name,
        }
        for user in reviewers
    ]


@router.post("/reviewers/{reviewer_id}/deactivate")
def deactivate_reviewer_account(
    reviewer_id: UUID,
    payload: ReviewerScopeRevoke,
    administrator: Administrator,
    db: DbSession,
) -> dict:
    """Disable a reviewer, invalidate sessions and revoke every active scope."""
    reviewer = db.scalar(
        select(User)
        .where(User.id == reviewer_id)
        .with_for_update()
    )
    if reviewer is None:
        raise HTTPException(status_code=404, detail="Reviewer account not found.")
    if reviewer.role != "reviewer":
        # A completed deactivation changes the account role to patient. Detect
        # that audited transition so retries remain a clear conflict rather
        # than looking like an unknown reviewer, without treating ordinary
        # patient accounts as previously deactivated reviewers.
        prior_deactivation = db.scalar(
            select(RoleProvisioningEvent.id)
            .where(
                RoleProvisioningEvent.target_user_id == reviewer.id,
                RoleProvisioningEvent.previous_role == "reviewer",
                RoleProvisioningEvent.new_role == "patient",
            )
            .limit(1)
        )
        if prior_deactivation is not None:
            raise HTTPException(status_code=409, detail="Reviewer account is already inactive.")
        raise HTTPException(status_code=404, detail="Reviewer account not found.")
    if not reviewer.is_active:
        raise HTTPException(status_code=409, detail="Reviewer account is already inactive.")

    # Lock order is reviewer account -> image rows -> reviewer scopes, matching
    # assignment and image access. Return unfinished assignments to the admin queue.
    assigned_images = db.scalars(
        select(SkinImageAnalysis)
        .where(
            SkinImageAnalysis.assigned_reviewer_id == reviewer.id,
            SkinImageAnalysis.review_status == "assigned",
        )
        .order_by(SkinImageAnalysis.id.asc())
        .with_for_update()
    ).all()
    reason = f"Reviewer account deactivated: {payload.reason}"
    for image_record in assigned_images:
        previous_assignment = image_record.assigned_reviewer_id
        image_record.assigned_reviewer_id = None
        image_record.assigned_by = None
        image_record.assigned_at = None
        image_record.review_status = "pending"
        db.add(SkinImageReviewEvent(
            prediction_id=image_record.prediction_id,
            image_analysis_id=image_record.id,
            event_type="unassigned",
            actor_id=administrator.id,
            assigned_reviewer_id=previous_assignment,
            reason="Assignment cleared because reviewer account was deactivated.",
        ))

    # Revoke scope rows after image rows to preserve the shared lock ordering.
    scopes = db.scalars(
        select(CatalogReviewerScope)
        .where(
            CatalogReviewerScope.reviewer_id == reviewer.id,
            CatalogReviewerScope.revoked_at.is_(None),
        )
        .with_for_update()
    ).all()
    revoked_at = datetime.now(timezone.utc)
    for scope in scopes:
        scope.revoked_by = administrator.id
        scope.revoked_at = revoked_at
        scope.revoke_reason = reason
        db.add(CatalogReviewerScopeEvent(
            scope_id=scope.id,
            reviewer_id=reviewer.id,
            event_type="revoked",
            scope_type=scope.scope_type,
            scope_key=scope.scope_key,
            operator_id=administrator.id,
            reason=reason,
        ))

    previous_role = reviewer.role
    reviewer.role = "patient"
    reviewer.is_active = False
    reviewer.token_version += 1
    db.add(RoleProvisioningEvent(
        target_user_id=reviewer.id,
        previous_role=previous_role,
        new_role="patient",
        operator_identity=administrator.email,
        reason=reason,
    ))
    db.commit()
    return {
        "reviewer_id": str(reviewer.id),
        "account_status": "inactive",
        "new_role": reviewer.role,
        "revoked_scope_count": len(scopes),
        "returned_assignment_count": len(assigned_images),
        "message": "Reviewer access, existing sessions and unfinished assignments have been revoked.",
    }


@router.get("/reviewer-scopes", response_model=list[ReviewerScopeRead])
def list_reviewer_scopes(
    administrator: Administrator,
    db: DbSession,
    include_revoked: bool = Query(default=True),
) -> list[dict]:
    """List current and historical reviewer scope grants for administrators."""
    statement = (
        select(CatalogReviewerScope, User.email)
        .join(User, User.id == CatalogReviewerScope.reviewer_id)
        .order_by(CatalogReviewerScope.granted_at.desc(), CatalogReviewerScope.id.desc())
    )
    if not include_revoked:
        statement = statement.where(CatalogReviewerScope.revoked_at.is_(None))
    rows = db.execute(statement).all()
    return [
        {
            **ReviewerScopeRead.model_validate(scope).model_dump(),
            "reviewer_email": email,
        }
        for scope, email in rows
    ]


@router.post("/reviewer-scopes", response_model=ReviewerScopeRead, status_code=201)
def grant_reviewer_scope(
    payload: ReviewerScopeCreate,
    administrator: Administrator,
    db: DbSession,
) -> dict:
    """Grant a reviewer a catalog scope or explicit skin-image review scope."""
    target = db.scalar(
        select(User)
        .where(User.id == payload.reviewer_id)
        .with_for_update()
    )
    if (
        target is None
        or not target.is_active
        or not target.email_verified
        or target.role != "reviewer"
    ):
        raise HTTPException(
            status_code=404,
            detail="An active reviewer account is required for scope assignment.",
        )
    _validate_scope_target(db, payload.scope_type, payload.scope_key)
    scope_key = (
        str(UUID(payload.scope_key))
        if payload.scope_type == "skin_image" and payload.scope_key is not None
        else payload.scope_key
    )

    # Serialize exact image-scope grants with consent withdrawal, assignment,
    # image reads and retention cleanup by taking the shared image-row lock.
    if payload.scope_type == "skin_image":
        image_prediction_id = UUID(scope_key)
        image_record = db.scalar(
            select(SkinImageAnalysis)
            .where(SkinImageAnalysis.prediction_id == image_prediction_id)
            .with_for_update()
        )
        if image_record is None or image_record.storage_status != "stored":
            raise HTTPException(
                status_code=409,
                detail="Only a stored image can receive reviewer access.",
            )
        if not has_active_skin_image_consent(
            db, image_prediction_id, purpose="skin_image_processing"
        ) or not has_active_skin_image_consent(
            db, image_prediction_id, purpose="skin_image_review"
        ):
            raise HTTPException(
                status_code=403,
                detail="Active image-processing and human-review consent are required.",
            )

    existing = db.scalar(
        _scope_key_filter(payload.scope_type, scope_key).where(
            CatalogReviewerScope.reviewer_id == target.id
        )
    )
    if existing is not None and existing.revoked_at is None:
        raise HTTPException(status_code=409, detail="This reviewer scope is already active.")

    if existing is None:
        scope = CatalogReviewerScope(
            reviewer_id=target.id,
            scope_type=payload.scope_type,
            scope_key=scope_key,
            granted_by=administrator.id,
            grant_reason=payload.reason,
        )
        db.add(scope)
        db.flush()
    else:
        scope = existing
        scope.granted_by = administrator.id
        scope.grant_reason = payload.reason
        scope.granted_at = datetime.now(timezone.utc)
        scope.revoked_by = None
        scope.revoked_at = None
        scope.revoke_reason = None

    db.add(
        CatalogReviewerScopeEvent(
            scope_id=scope.id,
            reviewer_id=target.id,
            event_type="granted",
            scope_type=payload.scope_type,
            scope_key=scope_key,
            operator_id=administrator.id,
            reason=payload.reason,
        )
    )
    db.commit()
    db.refresh(scope)
    return {
        **ReviewerScopeRead.model_validate(scope).model_dump(),
        "reviewer_email": target.email,
    }


@router.post(
    "/reviewer-scopes/{scope_id}/revoke",
    response_model=ReviewerScopeRead,
)
def revoke_reviewer_scope(
    scope_id: UUID,
    payload: ReviewerScopeRevoke,
    administrator: Administrator,
    db: DbSession,
) -> dict:
    """Revoke an active scope and append an immutable audit event atomically."""
    # For image scopes, take the shared image lock before the scope lock.
    # Assignment and consent withdrawal use this same lock order, preventing
    # an assignment from committing against a concurrently revoked grant.
    scope = db.scalar(
        select(CatalogReviewerScope).where(CatalogReviewerScope.id == scope_id)
    )
    if scope is not None and scope.scope_type == "skin_image":
        try:
            image_prediction_id = UUID(scope.scope_key)
        except (TypeError, ValueError):
            raise HTTPException(
                status_code=409,
                detail="The image reviewer scope has an invalid target.",
            )
        image_record = db.scalar(
            select(SkinImageAnalysis)
            .where(SkinImageAnalysis.prediction_id == image_prediction_id)
            .with_for_update()
        )
    scope = db.scalar(
        select(CatalogReviewerScope)
        .where(CatalogReviewerScope.id == scope_id)
        .with_for_update()
    )
    if scope is None:
        raise HTTPException(status_code=404, detail="Reviewer scope not found.")
    if scope.revoked_at is not None:
        raise HTTPException(status_code=409, detail="This reviewer scope is already revoked.")

    target = db.get(User, scope.reviewer_id)
    if (
        scope.scope_type == "skin_image"
        and image_record is not None
        and image_record.assigned_reviewer_id == scope.reviewer_id
        and image_record.review_status == "assigned"
    ):
        previous_reviewer_id = image_record.assigned_reviewer_id
        image_record.assigned_reviewer_id = None
        image_record.assigned_by = None
        image_record.assigned_at = None
        image_record.review_status = "pending"
        db.add(SkinImageReviewEvent(
            prediction_id=image_record.prediction_id,
            image_analysis_id=image_record.id,
            event_type="unassigned",
            actor_id=administrator.id,
            assigned_reviewer_id=previous_reviewer_id,
            reason="Assignment cleared because its image scope was revoked.",
        ))
    scope.revoked_by = administrator.id
    scope.revoked_at = datetime.now(timezone.utc)
    scope.revoke_reason = payload.reason
    db.add(
        CatalogReviewerScopeEvent(
            scope_id=scope.id,
            reviewer_id=scope.reviewer_id,
            event_type="revoked",
            scope_type=scope.scope_type,
            scope_key=scope.scope_key,
            operator_id=administrator.id,
            reason=payload.reason,
        )
    )
    db.commit()
    db.refresh(scope)
    return {
        **ReviewerScopeRead.model_validate(scope).model_dump(),
        "reviewer_email": target.email if target else "",
    }


@router.get(
    "/reviewer-scopes/history",
    response_model=list[ReviewerScopeEventRead],
)
def list_reviewer_scope_history(
    administrator: Administrator,
    db: DbSession,
    limit: int = Query(default=50, ge=1, le=100),
) -> list[ReviewerScopeEventRead]:
    """Return append-only scope grant/revocation events to administrators."""
    events = db.scalars(
        select(CatalogReviewerScopeEvent)
        .order_by(
            CatalogReviewerScopeEvent.created_at.desc(),
            CatalogReviewerScopeEvent.id.desc(),
        )
        .limit(limit)
    ).all()
    return [ReviewerScopeEventRead.model_validate(event) for event in events]



@router.get("/medical-references", response_model=list[MedicalReferenceRead])
def list_medical_references(
    administrator: Administrator,
    db: DbSession,
    q: str | None = Query(default=None, max_length=120),
    review_status: str | None = Query(
        default=None, pattern="^(draft|in_review|approved|retired)$"
    ),
    limit: int = Query(default=50, ge=1, le=100),
) -> list[MedicalReference]:
    """List source records for administrator governance and maintenance."""
    statement = select(MedicalReference)
    if q:
        pattern = f"%{q.strip()}%"
        statement = statement.where(
            MedicalReference.title.ilike(pattern)
            | MedicalReference.publisher.ilike(pattern)
            | MedicalReference.evidence_type.ilike(pattern)
        )
    if review_status:
        statement = statement.where(MedicalReference.review_status == review_status)
    return list(db.scalars(
        statement.order_by(MedicalReference.created_at.desc()).limit(limit)
    ).all())


@router.post(
    "/medical-references",
    response_model=MedicalReferenceRead,
    status_code=201,
)
def create_medical_reference(
    payload: MedicalReferenceCreate,
    administrator: Administrator,
    db: DbSession,
) -> MedicalReference:
    """Create a source record as a draft; creation never implies source approval."""
    duplicate = db.scalar(
        select(MedicalReference.id).where(
            MedicalReference.url == str(payload.url),
            MedicalReference.version == payload.version,
        )
    )
    if duplicate is not None:
        raise HTTPException(
            status_code=409,
            detail="A source with this URL and version already exists.",
        )
    source = MedicalReference(
        title=payload.title,
        publisher=payload.publisher,
        url=str(payload.url),
        evidence_type=payload.evidence_type,
        version=payload.version,
        published_on=payload.published_on,
        accessed_on=payload.accessed_on,
        license_name=payload.license_name,
        content_sha256=payload.content_sha256.lower() if payload.content_sha256 else None,
        next_review_due=payload.next_review_due,
        review_status="draft",
    )
    db.add(source)
    db.flush()
    db.add(MedicalReferenceEvent(
        reference_id=source.id,
        event_type="created",
        previous_status=None,
        new_status="draft",
        reason=payload.reason,
        actor_id=administrator.id,
    ))
    db.commit()
    db.refresh(source)
    return source


@router.post(
    "/medical-references/{reference_id}/review",
    response_model=MedicalReferenceRead,
)
def review_medical_reference(
    reference_id: UUID,
    payload: MedicalReferenceReviewRequest,
    administrator: Administrator,
    db: DbSession,
) -> MedicalReference:
    """Change a source lifecycle state with optimistic locking and immutable audit."""
    source = db.scalar(
        select(MedicalReference)
        .where(MedicalReference.id == reference_id)
        .with_for_update()
    )
    if source is None:
        raise HTTPException(status_code=404, detail="Medical reference not found.")
    if source.review_status != payload.expected_status:
        raise HTTPException(
            status_code=409,
            detail="This source changed after it was opened. Refresh before reviewing again.",
        )
    previous_status = source.review_status
    source.review_status = payload.status
    if payload.status == "approved":
        source.reviewed_by = str(administrator.id)
        source.reviewed_at = datetime.now(timezone.utc)
    else:
        source.reviewed_by = None
        source.reviewed_at = None
    db.add(MedicalReferenceEvent(
        reference_id=source.id,
        event_type="status_changed",
        previous_status=previous_status,
        new_status=payload.status,
        reason=payload.reason,
        actor_id=administrator.id,
    ))
    db.commit()
    db.refresh(source)
    return source


@router.get("/medical-references/{reference_id}/history")
def read_medical_reference_history(
    reference_id: UUID,
    administrator: Administrator,
    db: DbSession,
) -> list[dict]:
    """Return immutable registration and review events for one source record."""
    if db.get(MedicalReference, reference_id) is None:
        raise HTTPException(status_code=404, detail="Medical reference not found.")
    events = db.scalars(
        select(MedicalReferenceEvent)
        .where(MedicalReferenceEvent.reference_id == reference_id)
        .order_by(MedicalReferenceEvent.created_at.desc(), MedicalReferenceEvent.id.desc())
    ).all()
    return [
        {
            "id": str(event.id),
            "reference_id": str(event.reference_id),
            "event_type": event.event_type,
            "previous_status": event.previous_status,
            "new_status": event.new_status,
            "reason": event.reason,
            "actor_id": str(event.actor_id),
            "created_at": event.created_at,
        }
        for event in events
    ]
