import logging
import uuid
from datetime import datetime, timedelta

from fastapi import APIRouter, Body, Depends, HTTPException, Query
from sqlalchemy import exists, func, or_
from sqlalchemy.orm import Session, joinedload

from app.api import deps
from app.api.booking_helpers import parse_uuid
from app.core.config import settings
from app.models.booking import Booking, BookingStatus
from app.models.contractor_profile import ContractorProfile
from app.models.musician_profile import MusicianProfile
from app.services.musician_profiles import profile_summary
from app.services.profile_identity import (
    IDENTITY_APPROVED,
    IDENTITY_PENDING,
    IDENTITY_REJECTED,
    approve_identity,
    identity_queue_filters,
    is_identity_verified,
    reject_identity,
)
from app.models.payment import Payment, PaymentStatus
from app.models.payout_request import PayoutRequest, PayoutRequestBooking
from app.models.profile_status import ProfileStatus
from app.models.support_ticket import SupportTicket, SupportTicketStatus
from app.models.user import User, UserRole
from app.schemas.admin import (
    AdminActivityItem,
    AdminApproveRefund,
    AdminAuditLogOut,
    AdminBookingCancel,
    AdminBookingDetailOut,
    AdminBookingOut,
    AdminCancellationRefundSent,
    AdminManualRefundAction,
    AdminPaymentOut,
    AdminPayoutRequestAction,
    AdminPayoutRequestOut,
    AdminProfileStatusUpdate,
    AdminSettleBooking,
    AdminStatsOut,
    AdminUserOut,
    AdminUserUpdate,
    AdminVerifyPaymentOut,
)
from app.services.admin_audit import record_admin_audit
from app.services.booking_lifecycle import assert_musician_payout_due
from app.schemas.contract import ContractOut
from app.schemas.payment import PaymentOut
from app.schemas.support import AdminSupportTicketOut, SupportTicketRespond
from app.schemas.settlement import (
    AdminRefundTransfer,
    AdminReleaseSettlement,
    AdminSettlementOut,
    MusicianPayoutInfoOut,
    PlatformPaymentInstructionsOut,
    PlatformPaymentInstructionsUpdate,
)
from app.schemas.assistant import (
    AdminMusicianAssistantOverrideIn,
    AdminMusicianAssistantRowOut,
    AssistantLimitsOut,
    AssistantLimitsUpdate,
)

from app.schemas.profiles import (
    ContractorProfileAdminOut,
    MusicianProfileAdminOut,
    MusicianProfileSummaryOut,
    ProfileReviewAction,
)
from app.services.booking_notifications import (
    notify_cancellation_refund_decision,
    notify_cancellation_refund_sent,
    notify_profile_approved,
    notify_profile_needs_resubmit,
    notify_profile_rejected,
    notify_profile_unpublished,
    notify_user_unverified,
    notify_user,
)
from app.services.cancellation_policy import (
    approve_cancellation_refund,
    complete_manual_cancellation_refund,
    quote_cancellation,
    record_cancellation,
)
from app.services.payment_evidence import payment_evidence_list
from app.services.support_replies import deliver_support_reply, support_reply_delivery
from app.services.settlement import (
    chargeback_deducted_for_booking,
    musician_net_payable,
    musician_released_amount,
    outstanding_musician_chargeback_debt,
)

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/admin", tags=["Admin"])

ACTIVE_BOOKING_STATUSES = {
    BookingStatus.requested,
    BookingStatus.accepted,
    BookingStatus.contract_pending,
    BookingStatus.contract_signed,
    BookingStatus.payment_retained,
    BookingStatus.change_pending,
    BookingStatus.in_progress,
}

# Finalizadas, canceladas tarde con parte del pago retenido, o eventos ya culminados
# pendientes de reseña donde el administrador autoriza manualmente la liquidación (A2).
SETTLEABLE_BOOKING_STATUSES = {
    BookingStatus.completed,
    BookingStatus.cancelled,
    BookingStatus.payment_retained,
    BookingStatus.in_progress,
    BookingStatus.change_pending,
}


def _musician_admin_out(profile: MusicianProfile) -> MusicianProfileAdminOut:
    out = MusicianProfileAdminOut.model_validate(profile, from_attributes=True)
    if profile.user:
        out.user_email = profile.user.email
        out.user_fullname = profile.user.fullname
        out.user_phone = profile.user.phone
        others = [p for p in profile.user.musician_profiles if p.id != profile.id]
        out.other_profiles = [MusicianProfileSummaryOut(**profile_summary(p)) for p in others]
        out.identity_already_verified = is_identity_verified(profile)
    return out


def _contractor_admin_out(profile: ContractorProfile) -> ContractorProfileAdminOut:
    out = ContractorProfileAdminOut.model_validate(profile, from_attributes=True)
    if profile.user:
        out.user_email = profile.user.email
        out.user_fullname = profile.user.fullname
        out.user_phone = profile.user.phone
    return out


def _booking_admin_out(booking: Booking) -> AdminBookingOut:
    musician = booking.musician
    contractor = booking.contractor
    return AdminBookingOut(
        id=booking.id,
        status=booking.status.value if hasattr(booking.status, "value") else str(booking.status),
        event_type=booking.event_type,
        event_date=booking.event_date,
        original_event_date=booking.original_event_date,
        start_time=booking.start_time,
        location_address=booking.location_address,
        location_city=booking.location_city,
        price_agreed=booking.price_agreed,
        payment_mode=getattr(booking, "payment_mode", "platform") or "platform",
        share_enabled=bool(booking.share_enabled),
        change_requested_by=booking.change_requested_by,
        musician_id=booking.musician_id,
        contractor_id=booking.contractor_id,
        musician_name=(
            musician.stage_name
            if musician and musician.stage_name
            else (musician.user.fullname if musician and musician.user else None)
        ),
        contractor_name=contractor.user.fullname if contractor and contractor.user else None,
        musician_email=musician.user.email if musician and musician.user else None,
        contractor_email=contractor.user.email if contractor and contractor.user else None,
        cancelled_by=booking.cancelled_by,
        rejection_reason=booking.rejection_reason,
        cancellation_refund_percent=booking.cancellation_refund_percent,
        cancellation_refund_amount=booking.cancellation_refund_amount,
        cancellation_refund_status=booking.cancellation_refund_status,
        cancellation_refund_error=booking.cancellation_refund_error,
        created_at=booking.created_at,
        updated_at=booking.updated_at,
    )


def _payment_admin_out(payment: Payment) -> AdminPaymentOut:
    booking = payment.booking
    musician = booking.musician if booking else None
    contractor = booking.contractor if booking else None
    meta = payment.gateway_metadata if isinstance(payment.gateway_metadata, dict) else {}
    return AdminPaymentOut(
        id=payment.id,
        booking_id=payment.booking_id,
        amount=payment.amount,
        currency=payment.currency or "PEN",
        payment_type=payment.payment_type,
        evidence_url=payment.evidence_url,
        evidence_urls=payment_evidence_list(payment),
        status=payment.status.value if hasattr(payment.status, "value") else str(payment.status),
        retained_at=payment.retained_at,
        released_at=payment.released_at,
        reviewed_by_user_id=payment.reviewed_by_user_id,
        reviewed_at=payment.reviewed_at,
        rejection_reason=payment.rejection_reason,
        created_at=payment.created_at,
        event_type=booking.event_type if booking else None,
        event_date=booking.event_date if booking else None,
        musician_name=(
            musician.stage_name
            if musician and musician.stage_name
            else (musician.user.fullname if musician and musician.user else None)
        ),
        contractor_name=contractor.user.fullname if contractor and contractor.user else None,
        needs_refund=bool(meta.get("needs_refund")),
        needs_refund_reason=(
            str(meta.get("needs_refund_reason"))
            if meta.get("needs_refund_reason") is not None
            else None
        ),
    )


# ── Dashboard ───────────────────────────────────────────────────────────────


@router.get("/stats", response_model=AdminStatsOut)
def get_admin_stats(
    _: User = Depends(deps.get_current_admin),
    db: Session = Depends(deps.get_db),
):
    total_users = db.query(User).count()
    total_musicians = db.query(User).filter(User.role == UserRole.musician).count()
    total_contractors = db.query(User).filter(User.role == UserRole.contractor).count()
    pending_musician_profiles = (
        db.query(MusicianProfile)
        .filter(*identity_queue_filters())
        .count()
    )
    pending_contractor_profiles = (
        db.query(ContractorProfile)
        .filter(ContractorProfile.status == ProfileStatus.pending_review)
        .count()
    )
    published_musicians = (
        db.query(MusicianProfile)
        .filter(MusicianProfile.status == ProfileStatus.published)
        .count()
    )
    published_contractors = (
        db.query(ContractorProfile)
        .filter(ContractorProfile.status == ProfileStatus.published)
        .count()
    )

    total_bookings = db.query(Booking).count()
    active_bookings = (
        db.query(Booking).filter(Booking.status.in_(ACTIVE_BOOKING_STATUSES)).count()
    )
    change_pending_bookings = (
        db.query(Booking).filter(Booking.status == BookingStatus.change_pending).count()
    )
    # Reservas sin pago confirmado que ya tienen un intento de pago en Mercado Pago (por verificar).
    payment_review_bookings = (
        db.query(Booking)
        .filter(
            Booking.status.in_(_UNPAID_STATUSES),
            exists().where(
                Payment.booking_id == Booking.id,
                Payment.payment_type.is_distinct_from("refund"),
                Payment.status == PaymentStatus.initiated,
            ),
        )
        .count()
    )
    completed_bookings = (
        db.query(Booking).filter(Booking.status == BookingStatus.completed).count()
    )
    cancelled_bookings = (
        db.query(Booking).filter(Booking.status == BookingStatus.cancelled).count()
    )
    share_enabled_bookings = (
        db.query(Booking).filter(Booking.share_enabled.is_(True)).count()
    )

    total_payments = db.query(Payment).count()
    retained_sum = (
        db.query(func.coalesce(func.sum(Payment.amount), 0))
        .filter(Payment.status == PaymentStatus.retained)
        .scalar()
    )
    released_sum = (
        db.query(func.coalesce(func.sum(Payment.amount), 0))
        .filter(Payment.status == PaymentStatus.released)
        .scalar()
    )

    return AdminStatsOut(
        total_users=total_users,
        total_musicians=total_musicians,
        total_contractors=total_contractors,
        pending_musician_profiles=pending_musician_profiles,
        pending_contractor_profiles=pending_contractor_profiles,
        published_musicians=published_musicians,
        published_contractors=published_contractors,
        total_bookings=total_bookings,
        active_bookings=active_bookings,
        change_pending_bookings=change_pending_bookings,
        payment_review_bookings=payment_review_bookings,
        completed_bookings=completed_bookings,
        cancelled_bookings=cancelled_bookings,
        total_payments=total_payments,
        retained_payments_amount=float(retained_sum or 0),
        released_payments_amount=float(released_sum or 0),
        share_enabled_bookings=share_enabled_bookings,
    )


# ── Users ───────────────────────────────────────────────────────────────────


def _escape_like_term(raw: str) -> str:
    cleaned = raw.strip().lower().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{cleaned}%"


@router.get("/users", response_model=list[AdminUserOut])
def list_users(
    _: User = Depends(deps.get_current_admin),
    db: Session = Depends(deps.get_db),
    skip: int = Query(default=0, ge=0),
    limit: int = Query(default=50, le=200),
    role: str | None = None,
    q: str | None = None,
    is_verified: bool | None = None,
    is_active: bool | None = None,
):
    query = db.query(User).options(joinedload(User.oauth_accounts))
    if role:
        try:
            query = query.filter(User.role == UserRole(role))
        except ValueError as exc:
            raise HTTPException(400, "Rol inválido") from exc
    if q and q.strip():
        term = _escape_like_term(q)
        query = query.filter(
            or_(
                func.lower(User.email).like(term, escape="\\"),
                func.lower(User.fullname).like(term, escape="\\"),
                func.lower(User.phone).like(term, escape="\\"),
            )
        )
    if is_verified is not None:
        query = query.filter(User.is_verified.is_(is_verified))
    if is_active is not None:
        query = query.filter(User.is_active.is_(is_active))
    return query.order_by(User.created_at.desc(), User.id.asc()).offset(skip).limit(limit).all()


@router.patch("/users/{user_id}", response_model=AdminUserOut)
def update_user(
    user_id: str,
    payload: AdminUserUpdate,
    current_admin: User = Depends(deps.get_current_admin),
    db: Session = Depends(deps.get_db),
):
    user_uuid = parse_uuid(user_id, "user_id")
    user = (
        db.query(User)
        .options(joinedload(User.oauth_accounts))
        .filter(User.id == user_uuid)
        .first()
    )
    if not user:
        raise HTTPException(404, "Usuario no encontrado")
    if user.id == current_admin.id and payload.is_active is False:
        raise HTTPException(400, "No puedes desactivar tu propia cuenta")
    if user.role == UserRole.admin and payload.is_active is False:
        raise HTTPException(400, "No se pueden desactivar cuentas admin desde aquí")

    before = {"is_verified": bool(user.is_verified), "is_active": bool(user.is_active)}
    unverified_reason: str | None = None
    if payload.is_verified is not None:
        if payload.is_verified is False and bool(user.is_verified):
            clean_reason = (payload.reason or "").strip()
            if len(clean_reason) < 5:
                raise HTTPException(
                    status_code=400,
                    detail="Debes indicar un motivo (mínimo 5 caracteres) para desverificar esta cuenta.",
                )
            unverified_reason = clean_reason
            user.access_revoked_at = datetime.utcnow()
        elif payload.is_verified:
            user.access_revoked_at = None
        user.is_verified = payload.is_verified
    if payload.is_active is not None:
        user.is_active = payload.is_active

    if unverified_reason:
        notify_user_unverified(db, user=user, reason=unverified_reason)

    record_admin_audit(
        db,
        admin_user=current_admin,
        action="user.update",
        target_type="user",
        target_id=str(user.id),
        before_state=before,
        after_state={
            "is_verified": bool(user.is_verified),
            "is_active": bool(user.is_active),
            **({"reason": unverified_reason} if unverified_reason else {}),
        },
    )
    db.commit()
    db.refresh(user)
    from app.services.public_cache import invalidate_public_catalog_cache

    invalidate_public_catalog_cache()
    return user


# ── Profiles ────────────────────────────────────────────────────────────────


@router.get("/musicians", response_model=list[MusicianProfileAdminOut])
def list_musicians(
    _: User = Depends(deps.get_current_admin),
    db: Session = Depends(deps.get_db),
    status_filter: str | None = Query(default=None, alias="status"),
    q: str | None = None,
    skip: int = Query(default=0, ge=0),
    limit: int = Query(default=50, le=200),
):
    query = db.query(MusicianProfile).options(joinedload(MusicianProfile.user)).join(User)
    query = query.filter(MusicianProfile.is_ensemble_only == False)
    # `pending_review` y `rejected` se refieren al documento; el perfil sigue publicado mientras tanto.
    if status_filter == ProfileStatus.pending_review.value:
        query = query.filter(*identity_queue_filters())
    elif status_filter == ProfileStatus.rejected.value:
        query = query.filter(MusicianProfile.identity_status == IDENTITY_REJECTED)
    elif status_filter:
        query = query.filter(MusicianProfile.status == status_filter)
    if q and q.strip():
        term = _escape_like_term(q)
        query = query.filter(
            or_(
                func.lower(MusicianProfile.stage_name).like(term, escape="\\"),
                func.lower(User.email).like(term, escape="\\"),
                func.lower(User.fullname).like(term, escape="\\"),
            )
        )
    if status_filter == ProfileStatus.pending_review.value:
        query = query.order_by(
            MusicianProfile.identity_submitted_at.asc().nulls_first(), MusicianProfile.id.asc()
        )
    else:
        query = query.order_by(MusicianProfile.updated_at.desc(), MusicianProfile.id.asc())
    profiles = query.offset(skip).limit(limit).all()
    return [_musician_admin_out(profile) for profile in profiles]


@router.get("/contractors", response_model=list[ContractorProfileAdminOut])
def list_contractors(
    _: User = Depends(deps.get_current_admin),
    db: Session = Depends(deps.get_db),
    status_filter: str | None = Query(default=None, alias="status"),
    q: str | None = None,
    skip: int = Query(default=0, ge=0),
    limit: int = Query(default=50, le=200),
):
    query = (
        db.query(ContractorProfile)
        .options(joinedload(ContractorProfile.user))
        .join(User)
    )
    if status_filter:
        query = query.filter(ContractorProfile.status == status_filter)
    if q and q.strip():
        term = _escape_like_term(q)
        query = query.filter(
            or_(
                func.lower(User.email).like(term, escape="\\"),
                func.lower(User.fullname).like(term, escape="\\"),
            )
        )
    if status_filter == ProfileStatus.pending_review.value:
        query = query.order_by(ContractorProfile.submitted_at.asc(), ContractorProfile.id.asc())
    else:
        query = query.order_by(ContractorProfile.updated_at.desc(), ContractorProfile.id.asc())
    profiles = query.offset(skip).limit(limit).all()
    return [_contractor_admin_out(profile) for profile in profiles]


@router.get("/musicians/pending", response_model=list[MusicianProfileAdminOut])
def list_pending_musicians(
    _: User = Depends(deps.get_current_admin),
    db: Session = Depends(deps.get_db),
):
    profiles = (
        db.query(MusicianProfile)
        .options(joinedload(MusicianProfile.user))
        .join(User)
        .filter(MusicianProfile.status == ProfileStatus.pending_review)
        .filter(MusicianProfile.is_ensemble_only == False)
        .order_by(MusicianProfile.submitted_at.desc())
        .all()
    )
    return [_musician_admin_out(profile) for profile in profiles]


@router.get("/contractors/pending", response_model=list[ContractorProfileAdminOut])
def list_pending_contractors(
    _: User = Depends(deps.get_current_admin),
    db: Session = Depends(deps.get_db),
):
    profiles = (
        db.query(ContractorProfile)
        .options(joinedload(ContractorProfile.user))
        .join(User)
        .filter(ContractorProfile.status == ProfileStatus.pending_review)
        .order_by(ContractorProfile.submitted_at.desc())
        .all()
    )
    return [_contractor_admin_out(profile) for profile in profiles]


@router.get("/musicians/{musician_id}", response_model=MusicianProfileAdminOut)
def get_musician_admin_detail(
    musician_id: str,
    _: User = Depends(deps.get_current_admin),
    db: Session = Depends(deps.get_db),
):
    musician_uuid = parse_uuid(musician_id, "musician_id")
    profile = (
        db.query(MusicianProfile)
        .options(joinedload(MusicianProfile.user))
        .filter(MusicianProfile.id == musician_uuid)
        .first()
    )
    if not profile:
        raise HTTPException(status_code=404, detail="Perfil de músico no encontrado")
    return _musician_admin_out(profile)


@router.get("/contractors/{contractor_id}", response_model=ContractorProfileAdminOut)
def get_contractor_admin_detail(
    contractor_id: str,
    _: User = Depends(deps.get_current_admin),
    db: Session = Depends(deps.get_db),
):
    contractor_uuid = parse_uuid(contractor_id, "contractor_id")
    profile = (
        db.query(ContractorProfile)
        .options(joinedload(ContractorProfile.user))
        .filter(ContractorProfile.id == contractor_uuid)
        .first()
    )
    if not profile:
        raise HTTPException(status_code=404, detail="Perfil de cliente no encontrado")
    return _contractor_admin_out(profile)


@router.post("/musicians/{musician_id}/approve", response_model=MusicianProfileAdminOut)
def approve_musician_profile(
    musician_id: str,
    current_admin: User = Depends(deps.get_current_admin),
    db: Session = Depends(deps.get_db),
):
    musician_uuid = parse_uuid(musician_id, "musician_id")
    profile = db.query(MusicianProfile).filter(MusicianProfile.id == musician_uuid).first()
    if not profile:
        raise HTTPException(status_code=404, detail="Perfil de músico no encontrado")
    if not profile.id_document_url:
        raise HTTPException(status_code=400, detail="Este músico todavía no subió su documento de identidad.")
    if profile.identity_status == IDENTITY_APPROVED:
        raise HTTPException(status_code=400, detail="La identidad de este músico ya está verificada.")

    prev_identity = profile.identity_status
    # Solo da la etiqueta «Verificado»: publicar el perfil depende del músico.
    approve_identity(db, profile)
    notify_profile_approved(
        db,
        user=profile.user,
        profile_role="musician",
        profile_id=str(profile.id),
    )
    from app.services.booking_notifications import mark_admin_notifications_read

    mark_admin_notifications_read(
        db,
        types=("profile_review_requested",),
        meta_key="profile_id",
        meta_value=profile.id,
    )
    record_admin_audit(
        db,
        admin_user=current_admin,
        action="musician_profile.approve",
        target_type="musician_profile",
        target_id=str(profile.id),
        before_state={"identity_status": prev_identity},
        after_state={"identity_status": profile.identity_status},
    )
    db.commit()
    db.refresh(profile)
    from app.services.public_cache import invalidate_public_catalog_cache

    invalidate_public_catalog_cache()
    return _musician_admin_out(profile)


@router.post("/musicians/{musician_id}/reject", response_model=MusicianProfileAdminOut)
def reject_musician_profile(
    musician_id: str,
    payload: ProfileReviewAction,
    current_admin: User = Depends(deps.get_current_admin),
    db: Session = Depends(deps.get_db),
):
    musician_uuid = parse_uuid(musician_id, "musician_id")
    profile = db.query(MusicianProfile).filter(MusicianProfile.id == musician_uuid).first()
    if not profile:
        raise HTTPException(status_code=404, detail="Perfil de músico no encontrado")
    if profile.identity_status not in {IDENTITY_PENDING, IDENTITY_APPROVED}:
        raise HTTPException(status_code=400, detail="No hay un documento por revisar en este perfil.")

    clean_reason = (payload.rejection_reason or "").strip()
    if len(clean_reason) < 5:
        raise HTTPException(
            status_code=400,
            detail="Debes indicar un motivo (mínimo 5 caracteres) para rechazar el documento.",
        )

    prev_identity = profile.identity_status
    # El perfil sigue publicado: solo pierde o no recibe la etiqueta «Verificado».
    reject_identity(db, profile, clean_reason)
    notify_profile_rejected(
        db,
        user=profile.user,
        profile_role="musician",
        profile_id=str(profile.id),
        reason=clean_reason,
    )
    from app.services.booking_notifications import mark_admin_notifications_read

    mark_admin_notifications_read(
        db,
        types=("profile_review_requested",),
        meta_key="profile_id",
        meta_value=profile.id,
    )
    record_admin_audit(
        db,
        admin_user=current_admin,
        action="musician_profile.reject",
        target_type="musician_profile",
        target_id=str(profile.id),
        before_state={"identity_status": prev_identity},
        after_state={"identity_status": profile.identity_status, "rejection_reason": clean_reason},
    )
    db.commit()
    db.refresh(profile)
    from app.services.public_cache import invalidate_public_catalog_cache

    invalidate_public_catalog_cache()
    return _musician_admin_out(profile)


@router.post("/musicians/{musician_id}/moderate", response_model=MusicianProfileAdminOut)
def moderate_musician_profile(
    musician_id: str,
    payload: AdminProfileStatusUpdate,
    current_admin: User = Depends(deps.get_current_admin),
    db: Session = Depends(deps.get_db),
):
    musician_uuid = parse_uuid(musician_id, "musician_id")
    profile = db.query(MusicianProfile).filter(MusicianProfile.id == musician_uuid).first()
    if not profile:
        raise HTTPException(404, "Perfil de músico no encontrado")

    clean_reason = (payload.reason or "").strip()
    if len(clean_reason) < 5:
        raise HTTPException(
            status_code=400,
            detail="Debes indicar un motivo (mínimo 5 caracteres) para moderar este perfil.",
        )

    prev_status = profile.status.value
    prev_identity = profile.identity_status
    if payload.action == "unpublish":
        if profile.status != ProfileStatus.published:
            raise HTTPException(400, "Solo se pueden despublicar perfiles publicados")
        profile.status = ProfileStatus.draft
        profile.published_at = None
        profile.rejection_reason = clean_reason
        notify_profile_unpublished(
            db,
            user=profile.user,
            profile_role="musician",
            profile_id=str(profile.id),
            reason=clean_reason,
        )
    elif payload.action == "request_resubmit":
        reject_identity(db, profile, clean_reason)
        notify_profile_needs_resubmit(
            db,
            user=profile.user,
            profile_role="musician",
            profile_id=str(profile.id),
            reason=clean_reason,
        )

    record_admin_audit(
        db,
        admin_user=current_admin,
        action=f"musician_profile.{payload.action}",
        target_type="musician_profile",
        target_id=str(profile.id),
        before_state={"status": prev_status, "identity_status": prev_identity},
        after_state={
            "status": profile.status.value,
            "identity_status": profile.identity_status,
            "reason": clean_reason,
        },
    )
    db.commit()
    db.refresh(profile)
    from app.services.public_cache import invalidate_public_catalog_cache

    invalidate_public_catalog_cache()
    return _musician_admin_out(profile)


@router.post("/contractors/{contractor_id}/approve", response_model=ContractorProfileAdminOut)
def approve_contractor_profile(
    contractor_id: str,
    current_admin: User = Depends(deps.get_current_admin),
    db: Session = Depends(deps.get_db),
):
    contractor_uuid = parse_uuid(contractor_id, "contractor_id")
    profile = db.query(ContractorProfile).filter(ContractorProfile.id == contractor_uuid).first()
    if not profile:
        raise HTTPException(status_code=404, detail="Perfil de cliente no encontrado")
    if profile.status not in {ProfileStatus.pending_review, ProfileStatus.rejected}:
        raise HTTPException(status_code=400, detail="El perfil no puede aprobarse en este estado")

    from app.services.profile_validation import validate_contractor_profile

    validation = validate_contractor_profile(profile)
    if not validation.can_submit:
        raise HTTPException(
            status_code=400,
            detail=f"El perfil está incompleto y no puede publicarse. Faltan: {', '.join(validation.missing_fields)}",
        )

    prev_status = profile.status.value
    profile.status = ProfileStatus.published
    profile.published_at = datetime.utcnow()
    profile.rejection_reason = None
    profile.user.access_revoked_at = None
    profile.user.is_verified = True
    notify_profile_approved(
        db,
        user=profile.user,
        profile_role="contractor",
        profile_id=str(profile.id),
    )
    from app.services.booking_notifications import mark_admin_notifications_read

    mark_admin_notifications_read(
        db,
        types=("profile_review_requested",),
        meta_key="profile_id",
        meta_value=profile.id,
    )
    record_admin_audit(
        db,
        admin_user=current_admin,
        action="contractor_profile.approve",
        target_type="contractor_profile",
        target_id=str(profile.id),
        before_state={"status": prev_status},
        after_state={"status": profile.status.value},
    )
    db.commit()
    db.refresh(profile)
    return _contractor_admin_out(profile)


@router.post("/contractors/{contractor_id}/reject", response_model=ContractorProfileAdminOut)
def reject_contractor_profile(
    contractor_id: str,
    payload: ProfileReviewAction,
    current_admin: User = Depends(deps.get_current_admin),
    db: Session = Depends(deps.get_db),
):
    contractor_uuid = parse_uuid(contractor_id, "contractor_id")
    profile = db.query(ContractorProfile).filter(ContractorProfile.id == contractor_uuid).first()
    if not profile:
        raise HTTPException(status_code=404, detail="Perfil de cliente no encontrado")
    if profile.status not in {
        ProfileStatus.pending_review,
        ProfileStatus.published,
    }:
        raise HTTPException(status_code=400, detail="El perfil no puede rechazarse en este estado")

    clean_reason = (payload.rejection_reason or "").strip()
    if len(clean_reason) < 5:
        raise HTTPException(
            status_code=400,
            detail="Debes indicar un motivo (mínimo 5 caracteres) para rechazar el perfil.",
        )

    prev_status = profile.status.value
    profile.status = ProfileStatus.rejected
    profile.rejection_reason = clean_reason
    notify_profile_rejected(
        db,
        user=profile.user,
        profile_role="contractor",
        profile_id=str(profile.id),
        reason=profile.rejection_reason,
    )
    from app.services.booking_notifications import mark_admin_notifications_read

    mark_admin_notifications_read(
        db,
        types=("profile_review_requested",),
        meta_key="profile_id",
        meta_value=profile.id,
    )
    record_admin_audit(
        db,
        admin_user=current_admin,
        action="contractor_profile.reject",
        target_type="contractor_profile",
        target_id=str(profile.id),
        before_state={"status": prev_status},
        after_state={"status": profile.status.value, "rejection_reason": profile.rejection_reason},
    )
    db.commit()
    db.refresh(profile)
    return _contractor_admin_out(profile)


@router.post(
    "/contractors/{contractor_id}/moderate",
    response_model=ContractorProfileAdminOut,
)
def moderate_contractor_profile(
    contractor_id: str,
    payload: AdminProfileStatusUpdate,
    current_admin: User = Depends(deps.get_current_admin),
    db: Session = Depends(deps.get_db),
):
    contractor_uuid = parse_uuid(contractor_id, "contractor_id")
    profile = db.query(ContractorProfile).filter(ContractorProfile.id == contractor_uuid).first()
    if not profile:
        raise HTTPException(404, "Perfil de cliente no encontrado")

    clean_reason = (payload.reason or "").strip()
    if len(clean_reason) < 5:
        raise HTTPException(
            status_code=400,
            detail="Debes indicar un motivo (mínimo 5 caracteres) para moderar este perfil.",
        )

    prev_status = profile.status.value
    if payload.action == "unpublish":
        if profile.status != ProfileStatus.published:
            raise HTTPException(400, "Solo se pueden despublicar perfiles publicados")
        profile.status = ProfileStatus.draft
        profile.published_at = None
        profile.rejection_reason = clean_reason
        notify_profile_unpublished(
            db,
            user=profile.user,
            profile_role="contractor",
            profile_id=str(profile.id),
            reason=clean_reason,
        )
    elif payload.action == "request_resubmit":
        profile.status = ProfileStatus.rejected
        profile.rejection_reason = clean_reason
        notify_profile_needs_resubmit(
            db,
            user=profile.user,
            profile_role="contractor",
            profile_id=str(profile.id),
            reason=clean_reason,
        )

    record_admin_audit(
        db,
        admin_user=current_admin,
        action=f"contractor_profile.{payload.action}",
        target_type="contractor_profile",
        target_id=str(profile.id),
        before_state={"status": prev_status},
        after_state={"status": profile.status.value, "reason": clean_reason},
    )
    db.commit()
    db.refresh(profile)
    return _contractor_admin_out(profile)


# ── Bookings ops ────────────────────────────────────────────────────────────


# Umbrales de "vencido" para la revisión manual del admin (ya no hay cron que cancele solo).
STALE_REQUESTED_HOURS = 72
STALE_UNPAID_DAYS = 7
UNCONFIRMED_PAYMENT_MINUTES = 30
_UNPAID_STATUSES = (
    BookingStatus.accepted,
    BookingStatus.contract_pending,
    BookingStatus.contract_signed,
)


def _apply_stale_filter(query, stale: str):
    """Filtra reservas que requieren revisión manual: sin respuesta, sin pago o pago sin confirmar."""
    now = datetime.utcnow()
    has_paid = exists().where(
        Payment.booking_id == Booking.id,
        Payment.payment_type.is_distinct_from("refund"),
        Payment.status.in_([PaymentStatus.retained, PaymentStatus.released]),
    )
    if stale == "requested_no_response":
        return query.filter(
            Booking.status == BookingStatus.requested,
            Booking.created_at <= now - timedelta(hours=STALE_REQUESTED_HOURS),
        )
    if stale == "unpaid_expired":
        reference = func.coalesce(Booking.quoted_at, Booking.updated_at, Booking.created_at)
        return query.filter(
            Booking.status.in_(_UNPAID_STATUSES),
            reference <= now - timedelta(days=STALE_UNPAID_DAYS),
            ~has_paid,
        )
    if stale == "unconfirmed_payment":
        attempted = exists().where(
            Payment.booking_id == Booking.id,
            Payment.payment_type.is_distinct_from("refund"),
            Payment.status == PaymentStatus.initiated,
            Payment.created_at <= now - timedelta(minutes=UNCONFIRMED_PAYMENT_MINUTES),
        )
        return query.filter(Booking.status.in_(_UNPAID_STATUSES), attempted, ~has_paid)
    raise HTTPException(400, "Filtro de vencidas inválido")


@router.get("/bookings", response_model=list[AdminBookingOut])
def list_bookings(
    _: User = Depends(deps.get_current_admin),
    db: Session = Depends(deps.get_db),
    status_filter: str | None = Query(default=None, alias="status"),
    refund_status: str | None = Query(default=None, max_length=40),
    stale: str | None = Query(
        default=None,
        max_length=40,
        description="requested_no_response | unpaid_expired | unconfirmed_payment",
    ),
    q: str | None = None,
    skip: int = Query(default=0, ge=0),
    limit: int = Query(default=50, le=200),
):
    query = db.query(Booking).options(
        joinedload(Booking.musician).joinedload(MusicianProfile.user),
        joinedload(Booking.contractor).joinedload(ContractorProfile.user),
    )
    if status_filter:
        try:
            query = query.filter(Booking.status == BookingStatus(status_filter))
        except ValueError as exc:
            raise HTTPException(400, "Estado de reserva inválido") from exc
    if refund_status:
        # p. ej. "pending_approval": cancelaciones con reembolso por aprobar.
        query = query.filter(Booking.cancellation_refund_status == refund_status)
    if stale:
        query = _apply_stale_filter(query, stale)
    if q and q.strip():
        term = _escape_like_term(q)
        query = (
            query.join(MusicianProfile, Booking.musician_id == MusicianProfile.id)
            .join(User, MusicianProfile.user_id == User.id)
            .filter(
                or_(
                    func.lower(Booking.event_type).like(term, escape="\\"),
                    func.lower(Booking.location_city).like(term, escape="\\"),
                    func.lower(Booking.location_address).like(term, escape="\\"),
                    func.lower(MusicianProfile.stage_name).like(term, escape="\\"),
                    func.lower(User.email).like(term, escape="\\"),
                )
            )
        )
    bookings = query.order_by(Booking.updated_at.desc(), Booking.id.asc()).offset(skip).limit(limit).all()
    return [_booking_admin_out(booking) for booking in bookings]


@router.get("/bookings/{booking_id}", response_model=AdminBookingOut)
def get_booking_admin(
    booking_id: str,
    _: User = Depends(deps.get_current_admin),
    db: Session = Depends(deps.get_db),
):
    booking = _load_booking_with_parties(db, booking_id)
    return _booking_admin_out(booking)


@router.get("/bookings/{booking_id}/detail", response_model=AdminBookingDetailOut)
def get_booking_admin_detail(
    booking_id: str,
    _: User = Depends(deps.get_current_admin),
    db: Session = Depends(deps.get_db),
):
    """Vista completa de una reserva: contrato, historial de pagos, mensajes, queja/reseña."""
    from app.models.booking import BookingMessage, BookingReview
    from app.models.booking_complaint import BookingComplaint
    from app.models.contract import Contract
    from app.schemas.booking import BookingMessageOut
    from app.services.booking_lifecycle import retained_paid_total
    from app.services.booking_share import serialize_review
    from app.services.settlement import serialize_complaint

    booking = _load_booking_with_parties(db, booking_id)
    base = _booking_admin_out(booking)

    musician = booking.musician
    contractor = booking.contractor

    paid = retained_paid_total(db, booking.id)

    contract = db.query(Contract).filter(Contract.booking_id == booking.id).first()

    payments = (
        db.query(Payment)
        .filter(Payment.booking_id == booking.id)
        .order_by(Payment.created_at.asc())
        .all()
    )

    message_rows = (
        db.query(BookingMessage)
        .filter(BookingMessage.booking_id == booking.id)
        .order_by(BookingMessage.created_at.asc())
        .all()
    )
    sender_ids = {row.sender_user_id for row in message_rows}
    senders = (
        {u.id: u for u in db.query(User).filter(User.id.in_(sender_ids)).all()}
        if sender_ids
        else {}
    )
    messages = [
        BookingMessageOut(
            id=row.id,
            booking_id=row.booking_id,
            sender_user_id=row.sender_user_id,
            sender_name=(
                senders[row.sender_user_id].fullname
                if row.sender_user_id in senders
                else None
            ),
            body=row.body,
            created_at=row.created_at,
        )
        for row in message_rows
    ]

    complaint = (
        db.query(BookingComplaint)
        .filter(BookingComplaint.booking_id == booking.id)
        .first()
    )

    review_rows = (
        db.query(BookingReview)
        .filter(BookingReview.booking_id == booking.id)
        .order_by(BookingReview.created_at.asc())
        .all()
    )

    return AdminBookingDetailOut(
        **base.model_dump(),
        musician_phone=musician.user.phone if musician and musician.user else None,
        contractor_phone=(
            contractor.user.phone if contractor and contractor.user else None
        ),
        amount_paid=float(paid),
        contract=ContractOut.model_validate(contract) if contract else None,
        payments=[PaymentOut.model_validate(p) for p in payments],
        messages=messages,
        complaint=serialize_complaint(complaint),
        reviews=[serialize_review(r) for r in review_rows],
    )


@router.get("/bookings/{booking_id}/contract-pdf")
def get_booking_admin_contract_pdf(
    booking_id: str,
    _: User = Depends(deps.get_current_admin),
    db: Session = Depends(deps.get_db),
):
    from app.api.v1.endpoints.contracts import render_booking_contract_pdf_response

    booking = _load_booking_with_parties(db, booking_id)
    return render_booking_contract_pdf_response(db, booking, booking_id)


@router.post("/bookings/{booking_id}/cancel", response_model=AdminBookingOut)
def cancel_booking_admin(
    booking_id: str,
    payload: AdminBookingCancel,
    current_admin: User = Depends(deps.get_current_admin),
    db: Session = Depends(deps.get_db),
):
    booking = _load_booking_with_parties(db, booking_id, for_update=True)
    if booking.status in {BookingStatus.completed, BookingStatus.cancelled}:
        raise HTTPException(400, "Esta reserva ya está cerrada")

    prev_status = booking.status.value
    quote = quote_cancellation(db, booking, "admin", admin_refund_percent=payload.refund_percent)
    record_cancellation(booking, quote, approved=True)
    if payload.reason:
        booking.rejection_reason = payload.reason
    from app.models.booking_link import BookingLink, BookingLinkStatus
    from app.services.booking_share import disable_booking_share
    disable_booking_share(booking)
    for link in (
        db.query(BookingLink)
        .filter(
            BookingLink.booking_id == booking.id,
            BookingLink.status == BookingLinkStatus.active,
        )
        .all()
    ):
        link.status = BookingLinkStatus.expired
    if getattr(booking, "calendar_event_id", None):
        from app.services.calendar_service import cancel_booking_calendar_event
        try:
            cancel_booking_calendar_event(
                db,
                booking,
                booking.musician.user if booking.musician else None,
            )
        except Exception:
            pass

    from app.services.booking_notifications import notify_booking_cancelled

    if booking.contractor and booking.contractor.user:
        notify_booking_cancelled(
            db,
            booking.contractor.user,
            str(booking.id),
            by_role="admin",
        )
    if booking.musician and booking.musician.user:
        notify_booking_cancelled(
            db,
            booking.musician.user,
            str(booking.id),
            by_role="admin",
        )

    record_admin_audit(
        db,
        admin_user=current_admin,
        action="booking.cancel",
        target_type="booking",
        target_id=str(booking.id),
        before_state={"status": prev_status},
        after_state={
            "status": booking.status.value,
            "refund_percent": payload.refund_percent,
            "reason": payload.reason,
        },
    )
    if booking.cancellation_refund_status == "processing" and booking.contractor and booking.contractor.user:
        # La decisión del admin ya es la aprobación: queda pendiente que transfiera y lo registre.
        notify_cancellation_refund_decision(
            db,
            contractor_user=booking.contractor.user,
            booking_id=str(booking.id),
            amount=float(booking.cancellation_refund_amount or 0),
        )
    db.commit()
    db.refresh(booking)
    return _booking_admin_out(booking)


@router.post("/bookings/{booking_id}/verify-payment", response_model=AdminVerifyPaymentOut)
def verify_booking_payment(
    booking_id: str,
    admin: User = Depends(deps.get_current_admin),
    db: Session = Depends(deps.get_db),
):
    """Consulta a Mercado Pago el pago de una reserva y lo registra si está aprobado.

    Reemplaza a la conciliación automática: el admin la usa cuando un aviso (webhook) no llegó.
    Usa el mismo camino idempotente que el webhook, así que repetirlo no duplica pagos.
    """
    from app.services import mercadopago_service

    booking = _load_booking_with_parties(db, booking_id)
    if not mercadopago_service.is_mercadopago_configured():
        raise HTTPException(400, "Mercado Pago no está configurado en este entorno")

    already_paid = booking.status in (
        BookingStatus.payment_retained,
        BookingStatus.change_pending,
        BookingStatus.in_progress,
        BookingStatus.payment_released,
        BookingStatus.completed,
    )
    status_before = booking.status.value
    try:
        payments = mercadopago_service.reconcile_booking_payments(db, booking)
    except ValueError as exc:
        logger.warning("Verificación manual de pago falló para reserva %s: %s", booking_id, exc)
        raise HTTPException(502, "No se pudo consultar a Mercado Pago. Intenta de nuevo en unos minutos.") from exc

    db.refresh(booking)
    confirmed_now = (not already_paid) and booking.status == BookingStatus.payment_retained
    if already_paid:
        result, message = "already_confirmed", "El pago de esta reserva ya estaba confirmado."
    elif confirmed_now:
        result, message = "confirmed", "Mercado Pago tiene el pago aprobado: la reserva quedó confirmada."
    elif payments:
        result = "pending"
        message = "Mercado Pago tiene pagos para esta reserva, pero ninguno está aprobado todavía."
    else:
        result, message = "no_payment_found", "Mercado Pago no tiene ningún pago asociado a esta reserva."

    record_admin_audit(
        db,
        admin_user=admin,
        action="payment.verify",
        target_type="booking",
        target_id=str(booking.id),
        before_state={"status": status_before},
        after_state={"status": booking.status.value, "result": result, "payments_found": len(payments)},
        commit=True,
    )
    return AdminVerifyPaymentOut(
        result=result,
        message=message,
        payments_found=len(payments),
        booking=_booking_admin_out(booking),
    )


@router.post("/bookings/{booking_id}/approve-refund", response_model=AdminBookingOut)
def approve_refund(
    booking_id: str,
    payload: AdminApproveRefund,
    current_admin: User = Depends(deps.get_current_admin),
    db: Session = Depends(deps.get_db),
):
    """Aprueba el reembolso de una cancelación. Mercado Pago solo cobra: el admin transfiere
    por su cuenta y luego lo registra en `/refund-sent`. `amount` ajusta el monto; 0 lo rechaza."""
    booking = _load_booking_with_parties(db, booking_id, for_update=True)
    if booking.status != BookingStatus.cancelled or booking.cancellation_refund_status != "pending_approval":
        raise HTTPException(400, "Esta reserva no tiene un reembolso pendiente de aprobación")
    prev_refund_status = booking.cancellation_refund_status
    try:
        approve_cancellation_refund(db, booking, payload.amount)
    except ValueError as exc:
        raise HTTPException(400, detail=str(exc)) from exc
    if booking.contractor and booking.contractor.user:
        notify_cancellation_refund_decision(
            db,
            contractor_user=booking.contractor.user,
            booking_id=str(booking.id),
            amount=float(booking.cancellation_refund_amount or 0)
            if booking.cancellation_refund_status == "processing"
            else 0.0,
        )
    from app.services.booking_notifications import mark_admin_notifications_read

    mark_admin_notifications_read(
        db,
        types=("admin_refund_approval_requested",),
        meta_key="booking_id",
        meta_value=booking.id,
    )
    record_admin_audit(
        db,
        admin_user=current_admin,
        action="booking.approve_refund",
        target_type="booking",
        target_id=str(booking.id),
        before_state={"cancellation_refund_status": prev_refund_status},
        after_state={
            "cancellation_refund_status": booking.cancellation_refund_status,
            "cancellation_refund_amount": float(booking.cancellation_refund_amount or 0),
        },
    )
    db.commit()
    db.refresh(booking)
    return _booking_admin_out(booking)


@router.post("/bookings/{booking_id}/refund-sent", response_model=AdminBookingOut)
def register_cancellation_refund_sent(
    booking_id: str,
    payload: AdminCancellationRefundSent,
    current_admin: User = Depends(deps.get_current_admin),
    db: Session = Depends(deps.get_db),
):
    """Registra que el admin ya transfirió el reembolso aprobado de una cancelación.

    Mercado Pago solo cobra: no se llama a ninguna pasarela. Se guarda la referencia de la
    operación (y el comprobante si lo hay), se cierra la contabilidad y se avisa al contratante.
    """
    booking = _load_booking_with_parties(db, booking_id, for_update=True)
    if booking.status != BookingStatus.cancelled or booking.cancellation_refund_status not in {"processing", "failed"}:
        raise HTTPException(400, "Esta reserva no tiene un reembolso aprobado pendiente de transferir")
    if payload.evidence_url:
        from app.services.uploads import assert_private_upload_owned

        assert_private_upload_owned(db, payload.evidence_url, current_admin.id, label="comprobante de devolución")
    prev_refund_status = booking.cancellation_refund_status
    try:
        amount = complete_manual_cancellation_refund(
            db,
            booking,
            reference=payload.reference,
            evidence_url=payload.evidence_url,
            notes=payload.notes,
        )
    except ValueError as exc:
        raise HTTPException(400, detail=str(exc)) from exc
    if booking.contractor and booking.contractor.user:
        notify_cancellation_refund_sent(
            db,
            contractor_user=booking.contractor.user,
            booking_id=str(booking.id),
            amount=float(amount),
            reference=payload.reference.strip(),
        )
    record_admin_audit(
        db,
        admin_user=current_admin,
        action="booking.refund_sent",
        target_type="booking",
        target_id=str(booking.id),
        before_state={"cancellation_refund_status": prev_refund_status},
        after_state={
            "cancellation_refund_status": booking.cancellation_refund_status,
            "amount": float(amount),
            "reference": payload.reference.strip(),
        },
    )
    db.commit()
    db.refresh(booking)
    return _booking_admin_out(booking)


@router.post("/bookings/{booking_id}/disable-share", response_model=AdminBookingOut)
def disable_booking_share(
    booking_id: str,
    current_admin: User = Depends(deps.get_current_admin),
    db: Session = Depends(deps.get_db),
):
    booking = _load_booking_with_parties(db, booking_id)
    booking.share_enabled = False
    booking.share_enabled_at = None
    record_admin_audit(
        db,
        admin_user=current_admin,
        action="booking.disable_share",
        target_type="booking",
        target_id=str(booking.id),
        after_state={"share_enabled": False},
    )
    db.commit()
    db.refresh(booking)
    return _booking_admin_out(booking)


@router.post("/bookings/{booking_id}/force-complete", response_model=AdminBookingOut)
def force_complete_booking_admin(
    booking_id: str,
    current_admin: User = Depends(deps.get_current_admin),
    db: Session = Depends(deps.get_db),
):
    """Permite al administrador cerrar reservas con evento pasado (>=48h) sin queja abierta (BUG5-08 / SEC5-12)."""
    from app.core.timezone import now_peru
    from app.models.booking_complaint import BookingComplaint, BookingComplaintStatus
    from app.services.booking_lifecycle import booking_event_end_datetime, is_event_finished
    from app.services.booking_share import disable_booking_share as _disable_share

    booking = _load_booking_with_parties(db, booking_id, for_update=True)
    if booking.status == BookingStatus.completed:
        return _booking_admin_out(booking)
    if booking.status not in {
        BookingStatus.payment_retained,
        BookingStatus.in_progress,
        BookingStatus.payment_released,
    }:
        raise HTTPException(400, "Solo se pueden cerrar administrativamente reservas en fase de evento o con pago retenido")
    if not is_event_finished(booking):
        raise HTTPException(400, "El horario del evento aún no ha terminado")

    end_dt = booking_event_end_datetime(booking)
    if end_dt is None or now_peru() < end_dt + timedelta(hours=48):
        raise HTTPException(
            400,
            "Debes esperar al menos 48 horas desde el fin del evento antes de forzar el cierre.",
        )

    open_complaint = (
        db.query(BookingComplaint)
        .filter(
            BookingComplaint.booking_id == booking.id,
            BookingComplaint.status != BookingComplaintStatus.settled,
        )
        .first()
    )
    if open_complaint is not None:
        raise HTTPException(
            400,
            "No se puede forzar el cierre mientras exista un reclamo abierto sobre la reserva.",
        )

    prev_status = booking.status.value
    booking.status = BookingStatus.completed
    _disable_share(booking)
    record_admin_audit(
        db,
        admin_user=current_admin,
        action="booking.force_complete",
        target_type="booking",
        target_id=str(booking.id),
        before_state={"status": prev_status},
        after_state={"status": booking.status.value},
    )
    db.commit()
    db.refresh(booking)
    return _booking_admin_out(booking)


# ── Payments ops ────────────────────────────────────────────────────────────


@router.get("/payments", response_model=list[AdminPaymentOut])
def list_payments(
    _: User = Depends(deps.get_current_admin),
    db: Session = Depends(deps.get_db),
    status_filter: str | None = Query(default=None, alias="status"),
    skip: int = Query(default=0, ge=0),
    limit: int = Query(default=50, le=200),
):
    query = db.query(Payment).options(
        joinedload(Payment.booking)
        .joinedload(Booking.musician)
        .joinedload(MusicianProfile.user),
        joinedload(Payment.booking)
        .joinedload(Booking.contractor)
        .joinedload(ContractorProfile.user),
    )
    if status_filter:
        try:
            query = query.filter(Payment.status == PaymentStatus(status_filter))
        except ValueError as exc:
            raise HTTPException(400, "Estado de pago inválido") from exc
    payments = query.order_by(Payment.created_at.desc(), Payment.id.asc()).offset(skip).limit(limit).all()
    return [_payment_admin_out(payment) for payment in payments]


@router.post("/payments/{payment_id}/refund", response_model=AdminPaymentOut)
def refund_flagged_payment_admin(
    payment_id: str,
    payload: AdminManualRefundAction | None = Body(default=None),
    current_admin: User = Depends(deps.get_current_admin),
    db: Session = Depends(deps.get_db),
):
    """Registra el reembolso manual de un pago marcado con needs_refund (SEC4-06 / BUG5-06).

    Mercado Pago solo cobra: el admin devuelve el dinero por su cuenta y aquí deja la referencia
    de la transferencia en `manual_reason`.
    """
    payment_uuid = parse_uuid(payment_id, "payment_id")
    payment = db.get(Payment, payment_uuid, with_for_update=True)
    if not payment:
        raise HTTPException(404, "Pago no encontrado")
    if payment.status == PaymentStatus.refunded:
        raise HTTPException(400, "Este pago ya fue reembolsado")
    meta = dict(payment.gateway_metadata or {}) if isinstance(payment.gateway_metadata, dict) else {}
    if not meta.get("needs_refund"):
        raise HTTPException(400, "Este pago no está marcado para reembolso directo")

    reference = (payload.manual_reason or "").strip() if payload else ""
    if not reference:
        raise HTTPException(
            400,
            "Indica la referencia de la transferencia con la que devolviste el dinero.",
        )

    prev_status = payment.status.value
    meta["manual_refund"] = True
    meta["manual_reason"] = reference
    payment.status = PaymentStatus.refunded
    payment.released_at = datetime.utcnow()
    meta["needs_refund"] = False
    meta["refunded_by_admin"] = current_admin.email
    meta["refunded_at"] = datetime.utcnow().isoformat()
    payment.gateway_metadata = meta
    record_admin_audit(
        db,
        admin_user=current_admin,
        action="payment.refund_flagged",
        target_type="payment",
        target_id=str(payment.id),
        before_state={"status": prev_status},
        after_state={"status": payment.status.value, "amount": float(payment.amount), "reference": reference},
    )
    db.commit()
    db.refresh(payment)
    return _payment_admin_out(payment)


def _load_booking_with_parties(
    db: Session,
    booking_id: str,
    *,
    for_update: bool = False,
) -> Booking:
    booking_uuid = parse_uuid(booking_id, "booking_id")
    if for_update:
        locked = db.get(Booking, booking_uuid, with_for_update=True)
        if not locked:
            raise HTTPException(404, "Reserva no encontrada")
    booking = (
        db.query(Booking)
        .options(
            joinedload(Booking.musician).joinedload(MusicianProfile.user),
            joinedload(Booking.contractor).joinedload(ContractorProfile.user),
        )
        .filter(Booking.id == booking_uuid)
        .first()
    )
    if not booking:
        raise HTTPException(404, "Reserva no encontrada")
    return booking


@router.get("/payment-instructions", response_model=PlatformPaymentInstructionsOut)
def get_admin_payment_instructions(
    _: User = Depends(deps.get_current_admin),
    db: Session = Depends(deps.get_db),
):
    from app.services.platform_payment import get_or_create_platform_payment_settings

    row = get_or_create_platform_payment_settings(db)
    if row.phone_number is None:
        row.phone_number = ""
    if row.phone_label is None:
        row.phone_label = "Yape / Plin"
    db.commit()
    return PlatformPaymentInstructionsOut.model_validate(row)


@router.put("/payment-instructions", response_model=PlatformPaymentInstructionsOut)
def update_admin_payment_instructions(
    payload: PlatformPaymentInstructionsUpdate,
    current_admin: User = Depends(deps.get_current_admin),
    db: Session = Depends(deps.get_db),
):
    from app.services.platform_payment import (
        get_or_create_platform_payment_settings,
        invalidate_platform_payment_cache,
    )

    row = get_or_create_platform_payment_settings(db)
    prev_fee = float(row.platform_fee_percent or 0)
    row.phone_number = payload.phone_number.strip()
    row.phone_label = (payload.phone_label or "Yape / Plin").strip()
    row.account_name = (payload.account_name or "").strip() or None
    row.qr_image_url = payload.qr_image_url
    row.instructions = payload.instructions
    row.platform_fee_percent = payload.platform_fee_percent
    record_admin_audit(
        db,
        admin_user=current_admin,
        action="payment_instructions.update",
        target_type="platform_payment_settings",
        target_id=str(row.id),
        before_state={"platform_fee_percent": prev_fee},
        after_state={"platform_fee_percent": float(row.platform_fee_percent or 0)},
    )
    db.commit()
    invalidate_platform_payment_cache()
    db.refresh(row)
    return PlatformPaymentInstructionsOut.model_validate(row)


@router.get("/assistant-limits", response_model=AssistantLimitsOut)
def get_admin_assistant_limits(
    _: User = Depends(deps.get_current_admin),
    db: Session = Depends(deps.get_db),
):
    """Topes de uso del modelo de IA del asistente (los paga Chivapp) y lo gastado hoy en toda la plataforma."""
    from app.services.assistant_usage import get_global_calls_today, get_limits

    limits = get_limits(db)
    return AssistantLimitsOut(
        monthly_ai_calls_per_musician=limits.monthly_ai_calls_per_musician,
        monthly_audio_per_musician=limits.monthly_audio_per_musician,
        monthly_sim_calls_per_musician=limits.monthly_sim_calls_per_musician,
        max_messages_per_contact_per_hour=limits.max_messages_per_contact_per_hour,
        daily_ai_calls_global=limits.daily_ai_calls_global,
        global_calls_today=get_global_calls_today(db),
    )


@router.put("/assistant-limits", response_model=AssistantLimitsOut)
def update_admin_assistant_limits(
    payload: AssistantLimitsUpdate,
    current_admin: User = Depends(deps.get_current_admin),
    db: Session = Depends(deps.get_db),
):
    from app.services.assistant_usage import get_global_calls_today, get_limits, get_or_create_settings_row

    before = get_limits(db)
    row = get_or_create_settings_row(db)
    row.monthly_ai_calls_per_musician = payload.monthly_ai_calls_per_musician
    row.monthly_audio_per_musician = payload.monthly_audio_per_musician
    row.monthly_sim_calls_per_musician = payload.monthly_sim_calls_per_musician
    row.max_messages_per_contact_per_hour = payload.max_messages_per_contact_per_hour
    row.daily_ai_calls_global = payload.daily_ai_calls_global
    record_admin_audit(
        db,
        admin_user=current_admin,
        action="assistant_limits.update",
        target_type="assistant_platform_settings",
        target_id=str(row.id),
        before_state={
            "monthly_ai_calls_per_musician": before.monthly_ai_calls_per_musician,
            "monthly_audio_per_musician": before.monthly_audio_per_musician,
            "monthly_sim_calls_per_musician": before.monthly_sim_calls_per_musician,
            "max_messages_per_contact_per_hour": before.max_messages_per_contact_per_hour,
            "daily_ai_calls_global": before.daily_ai_calls_global,
        },
        after_state=payload.model_dump(),
    )
    db.commit()
    return AssistantLimitsOut(
        **payload.model_dump(),
        global_calls_today=get_global_calls_today(db),
    )


@router.get("/assistant-musicians", response_model=list[AdminMusicianAssistantRowOut])
def list_admin_assistant_musicians(
    q: str | None = Query(default=None),
    limit: int = Query(default=100, ge=1, le=200),
    _: User = Depends(deps.get_current_admin),
    db: Session = Depends(deps.get_db),
):
    """Listado de músicos con su consumo mensual de IA (WhatsApp, audios, simulador) y overrides."""
    from app.models.musician_assistant import AssistantUsageCounter, MusicianWhatsAppChannel
    from app.services.assistant_usage import current_month_key, get_limits

    limits = get_limits(db)
    month = current_month_key()

    users_q = db.query(User).filter(User.role == UserRole.musician)
    if q and q.strip():
        like = f"%{q.strip()}%"
        users_q = users_q.filter(
            (User.fullname.ilike(like)) | (User.email.ilike(like))
        )
    musicians = users_q.order_by(User.created_at.desc()).limit(limit).all()
    if not musicians:
        return []

    user_ids = [u.id for u in musicians]
    profiles = (
        db.query(MusicianProfile)
        .filter(MusicianProfile.user_id.in_(user_ids))
        .order_by(MusicianProfile.is_primary.desc(), MusicianProfile.created_at.asc())
        .all()
    )
    stage_by_user: dict[uuid.UUID, str] = {}
    for p in profiles:
        if p.user_id not in stage_by_user:
            stage_by_user[p.user_id] = p.stage_name

    channels = (
        db.query(MusicianWhatsAppChannel)
        .filter(MusicianWhatsAppChannel.user_id.in_(user_ids))
        .all()
    )
    channel_by_user = {c.user_id: c for c in channels}

    counter_keys: list[str] = []
    for uid in user_ids:
        counter_keys.append(f"ai:user:{uid}:{month}")
        counter_keys.append(f"audio:user:{uid}:{month}")
        counter_keys.append(f"sim:user:{uid}:{month}")
    counters = (
        db.query(AssistantUsageCounter)
        .filter(AssistantUsageCounter.key.in_(counter_keys))
        .all()
    )
    count_map = {c.key: int(c.count or 0) for c in counters}

    rows: list[AdminMusicianAssistantRowOut] = []
    for u in musicians:
        ch = channel_by_user.get(u.id)
        rows.append(
            AdminMusicianAssistantRowOut(
                user_id=u.id,
                fullname=u.fullname,
                email=u.email,
                stage_name=stage_by_user.get(u.id),
                whatsapp_connected=bool(ch and ch.phone_number_id),
                ai_calls_used=count_map.get(f"ai:user:{u.id}:{month}", 0),
                ai_calls_limit=(
                    int(ch.ai_calls_limit_override)
                    if ch and ch.ai_calls_limit_override is not None
                    else limits.monthly_ai_calls_per_musician
                ),
                audio_used=count_map.get(f"audio:user:{u.id}:{month}", 0),
                audio_limit=(
                    int(ch.audio_limit_override)
                    if ch and ch.audio_limit_override is not None
                    else limits.monthly_audio_per_musician
                ),
                sim_calls_used=count_map.get(f"sim:user:{u.id}:{month}", 0),
                sim_calls_limit=(
                    int(ch.sim_calls_limit_override)
                    if ch and ch.sim_calls_limit_override is not None
                    else limits.monthly_sim_calls_per_musician
                ),
                ai_calls_limit_override=ch.ai_calls_limit_override if ch else None,
                audio_limit_override=ch.audio_limit_override if ch else None,
                sim_calls_limit_override=ch.sim_calls_limit_override if ch else None,
                admin_paused=bool(ch.admin_paused) if ch else False,
                admin_pause_reason=ch.admin_pause_reason if ch else None,
            )
        )

    rows.sort(
        key=lambda r: (
            r.admin_paused,
            r.ai_calls_used + r.sim_calls_used + r.audio_used,
            r.whatsapp_connected,
        ),
        reverse=True,
    )
    return rows


@router.put("/assistant-musicians/{user_id}", response_model=AdminMusicianAssistantRowOut)
def update_admin_assistant_musician(
    user_id: uuid.UUID,
    payload: AdminMusicianAssistantOverrideIn,
    current_admin: User = Depends(deps.get_current_admin),
    db: Session = Depends(deps.get_db),
):
    """Ajusta cupos individuales o pausa/reactiva la IA de un músico específico."""
    from app.services.assistant_usage import get_user_usage
    from app.services.musician_assistant import get_or_create_whatsapp_channel

    musician = db.query(User).filter(User.id == user_id, User.role == UserRole.musician).first()
    if not musician:
        raise HTTPException(status_code=404, detail="Músico no encontrado.")

    ch = get_or_create_whatsapp_channel(db, musician)
    before = {
        "ai_calls_limit_override": ch.ai_calls_limit_override,
        "audio_limit_override": ch.audio_limit_override,
        "sim_calls_limit_override": ch.sim_calls_limit_override,
        "admin_paused": bool(ch.admin_paused),
        "admin_pause_reason": ch.admin_pause_reason,
    }
    fields = payload.model_fields_set
    if "ai_calls_limit_override" in fields:
        ch.ai_calls_limit_override = payload.ai_calls_limit_override
    if "audio_limit_override" in fields:
        ch.audio_limit_override = payload.audio_limit_override
    if "sim_calls_limit_override" in fields:
        ch.sim_calls_limit_override = payload.sim_calls_limit_override
    if "admin_paused" in fields and payload.admin_paused is not None:
        ch.admin_paused = payload.admin_paused
        if not payload.admin_paused:
            ch.admin_pause_reason = None
    if "admin_pause_reason" in fields:
        ch.admin_pause_reason = (payload.admin_pause_reason or "").strip() or None

    after = {
        "ai_calls_limit_override": ch.ai_calls_limit_override,
        "audio_limit_override": ch.audio_limit_override,
        "sim_calls_limit_override": ch.sim_calls_limit_override,
        "admin_paused": bool(ch.admin_paused),
        "admin_pause_reason": ch.admin_pause_reason,
    }
    record_admin_audit(
        db,
        admin_user=current_admin,
        action="assistant_musician.override",
        target_type="musician_whatsapp_channel",
        target_id=str(ch.id),
        before_state=before,
        after_state=after,
    )
    db.commit()
    db.refresh(ch)

    usage = get_user_usage(db, musician.id)
    profile = (
        db.query(MusicianProfile)
        .filter(MusicianProfile.user_id == musician.id)
        .order_by(MusicianProfile.is_primary.desc(), MusicianProfile.created_at.asc())
        .first()
    )
    return AdminMusicianAssistantRowOut(
        user_id=musician.id,
        fullname=musician.fullname,
        email=musician.email,
        stage_name=profile.stage_name if profile else None,
        whatsapp_connected=bool(ch.phone_number_id),
        ai_calls_used=usage.ai_calls_used,
        ai_calls_limit=usage.ai_calls_limit,
        audio_used=usage.audio_used,
        audio_limit=usage.audio_limit,
        sim_calls_used=usage.sim_calls_used,
        sim_calls_limit=usage.sim_calls_limit,
        ai_calls_limit_override=ch.ai_calls_limit_override,
        audio_limit_override=ch.audio_limit_override,
        sim_calls_limit_override=ch.sim_calls_limit_override,
        admin_paused=bool(ch.admin_paused),
        admin_pause_reason=ch.admin_pause_reason,
    )


@router.get("/settlements")
def list_admin_settlements(
    _: User = Depends(deps.get_current_admin),
    db: Session = Depends(deps.get_db),
    state: str | None = Query(default=None),
    skip: int = Query(default=0, ge=0),
    limit: int = Query(default=50, ge=1, le=200),
):
    from decimal import Decimal

    from app.models.booking_complaint import BookingComplaint
    from app.schemas.settlement import AdminSettlementOut, MusicianPayoutInfoOut
    from app.services.platform_payment import musician_portion_of_paid
    from app.services.settlement import (
        effective_booking_statuses,
        fee_portion_from_gross,
        released_total_for_booking,
        retained_total_for_booking,
        serialize_complaint,
        settlement_state_for_booking,
    )

    bookings = (
        db.query(Booking)
        .options(
            joinedload(Booking.musician).joinedload(MusicianProfile.user),
            joinedload(Booking.contractor).joinedload(ContractorProfile.user),
        )
        .filter(Booking.status.in_(SETTLEABLE_BOOKING_STATUSES))
        .order_by(Booking.updated_at.desc())
        .limit((skip + limit) * 3)
        .all()
    )
    complaints = (
        db.query(BookingComplaint)
        .filter(BookingComplaint.booking_id.in_([b.id for b in bookings]) if bookings else False)
        .all()
        if bookings
        else []
    )
    complaint_by_id = {c.booking_id: c for c in complaints}
    effective = effective_booking_statuses(db, bookings, complaint_by_id).status_by_id

    items: list[AdminSettlementOut] = []
    matched_skipped = 0
    chargeback_debt_cache: dict = {}
    for booking in bookings:
        retained_gross = retained_total_for_booking(db, booking.id)
        released_gross = released_total_for_booking(db, booking.id)
        retained = float(
            musician_portion_of_paid(booking, Decimal(str(retained_gross)))
        )
        released = float(
            musician_released_amount(booking, released_gross, complaint_by_id.get(booking.id))
        )
        complaint = complaint_by_id.get(booking.id)
        settlement_state = settlement_state_for_booking(
            booking, complaint, retained, released, effective_status=effective[booking.id]
        )
        if settlement_state in {"none", "in_progress"}:
            continue
        if state and settlement_state != state:
            continue
        if matched_skipped < skip:
            matched_skipped += 1
            continue
        musician = booking.musician
        contractor = booking.contractor

        payout_info = None
        if musician:
            payout_info = MusicianPayoutInfoOut(
                payout_method=musician.payout_method,
                payout_bank_name=musician.payout_bank_name,
                payout_account_number=musician.payout_account_number,
                payout_cci=musician.payout_cci,
                payout_phone=musician.payout_phone,
                payout_beneficiary_name=musician.payout_beneficiary_name,
                payout_beneficiary_document=musician.payout_beneficiary_document,
                payout_mp_email=musician.payout_mp_email,
            )

        latest_payment = (
            db.query(Payment)
            .filter(Payment.booking_id == booking.id)
            .order_by(Payment.created_at.desc())
            .first()
        )

        if booking.musician_id not in chargeback_debt_cache:
            chargeback_debt_cache[booking.musician_id] = outstanding_musician_chargeback_debt(
                db, booking.musician_id
            )
        chargeback_debt = chargeback_debt_cache[booking.musician_id]
        items.append(
            AdminSettlementOut(
                musician_chargeback_debt=float(chargeback_debt),
                musician_net_payable=musician_net_payable(retained, chargeback_debt),
                booking_id=booking.id,
                event_type=booking.event_type,
                event_date=booking.event_date,
                location_city=booking.location_city,
                price_agreed=(
                    float(booking.price_agreed) if booking.price_agreed is not None else None
                ),
                retained_total=retained,
                released_total=released,
                is_direct=booking.payment_mode == "direct",
                retained_gross=retained_gross,
                released_gross=released_gross,
                platform_fee_on_retained=fee_portion_from_gross(
                    booking, retained_gross
                ),
                musician_name=(
                    musician.stage_name
                    if musician and musician.stage_name
                    else (musician.user.fullname if musician and musician.user else None)
                ),
                musician_id=musician.id if musician else None,
                contractor_name=(
                    contractor.user.fullname if contractor and contractor.user else None
                ),
                booking_status=booking.status.value,
                settlement_state=settlement_state,
                complaint=serialize_complaint(complaint),
                musician_payout_info=payout_info,
                payout_reference=latest_payment.payout_reference if latest_payment else None,
                payout_evidence_url=latest_payment.payout_evidence_url if latest_payment else None,
                payout_notes=latest_payment.payout_notes if latest_payment else None,
            )
        )
        if len(items) >= limit:
            break

    return items


@router.get("/settlements/export")
def export_admin_settlements(
    _: User = Depends(deps.get_current_admin),
    db: Session = Depends(deps.get_db),
):
    """Archivo para hacer transferencias: solo lo que está listo para pagar.

    Lo ya pagado y lo retenido (queja, mediación, reembolso o plazo de reclamo) no se exporta.
    """
    import csv
    import io
    from decimal import Decimal
    from fastapi.responses import Response
    from app.core.timezone import now_peru_naive
    from app.services.musician_payouts import build_payout_queue

    output = io.StringIO()
    writer = csv.writer(output, dialect="excel")
    writer.writerow([
        "ID Reserva",
        "Fecha Evento",
        "Tipo Evento",
        "Ciudad",
        "Músico / Agrupación",
        "Monto a Desembolsar (S/)",
        "Descuento por contracargo (S/)",
        "Método de Desembolso",
        "Banco",
        "Número de Cuenta",
        "CCI",
        "Celular Yape/Plin",
        "Titular Cuenta",
        "Documento Titular (DNI/RUC)",
        "Email Mercado Pago",
        "Cliente",
        "Retiro solicitado",
    ])

    def _csv_safe(val):
        s = "" if val is None else str(val)
        if s.lstrip().startswith(("=", "+", "-", "@", "\t", "\r")):
            return f"'{s}"
        return s

    for row in build_payout_queue(db):
        musician = row.musician
        musician_name = musician.stage_name or (musician.user.fullname if musician.user else "")
        method = {
            "bank_transfer": "Transferencia Bancaria",
            "yape_plin": "Yape / Plin",
            "mercadopago": "Mercado Pago",
        }.get(musician.payout_method or "", musician.payout_method or "No registrado")
        # La deuda por contracargo se descuenta show por show hasta agotarse, como al registrar el pago.
        debt_left = row.debt
        for show in row.shows:
            booking = show.booking
            discount = min(debt_left, show.amount)
            debt_left -= discount
            contractor_user = booking.contractor.user if booking.contractor else None
            writer.writerow([
                _csv_safe(booking.id),
                _csv_safe(booking.event_date),
                _csv_safe(booking.event_type or ""),
                _csv_safe(booking.location_city or ""),
                _csv_safe(musician_name),
                f"{show.amount - discount:.2f}",
                f"{discount:.2f}",
                _csv_safe(method),
                _csv_safe(musician.payout_bank_name),
                _csv_safe(musician.payout_account_number),
                _csv_safe(musician.payout_cci),
                _csv_safe(musician.payout_phone),
                _csv_safe(musician.payout_beneficiary_name),
                _csv_safe(musician.payout_beneficiary_document),
                _csv_safe(musician.payout_mp_email),
                _csv_safe(contractor_user.fullname if contractor_user else ""),
                "Sí" if row.pending_request else "No",
            ])

    csv_data = output.getvalue().encode("utf-8-sig")
    date_str = now_peru_naive().strftime("%Y%m%d_%H%M")
    headers = {
        "Content-Disposition": f'attachment; filename="por_pagar_chivapp_{date_str}.csv"',
        "Content-Type": "text/csv; charset=utf-8",
    }
    return Response(content=csv_data, headers=headers, media_type="text/csv")


def _record_single_payout(
    db: Session,
    *,
    musician: MusicianProfile | None,
    booking: Booking,
    amount,
    reference: str | None,
    evidence_url: str | None,
) -> None:
    """Deja en el historial de retiros lo que se pagó por un solo show (queja o liquidación)."""
    from app.services.musician_payouts import record_paid_payout

    if musician is None:
        return
    db.flush()
    record_paid_payout(
        db,
        musician=musician,
        booking_ids=[booking.id],
        amount=amount - chargeback_deducted_for_booking(db, booking.id),
        reference=reference,
        evidence_url=evidence_url,
        notes=None,
    )


def _close_direct_complaint(db: Session, booking: Booking, complaint, body: AdminSettleBooking, admin: User):
    """Cierra un reclamo de pago directo: Chivapp nunca tuvo ese dinero, así que no hay nada que repartir."""
    from datetime import datetime

    from app.models.booking_complaint import REFUND_STATUS_NONE, BookingComplaintStatus
    from app.schemas.settlement import AdminSettlementOut
    from app.services.booking_notifications import notify_user
    from app.services.settlement import serialize_complaint, settlement_state_for_booking

    if body.musician_amount > 0 or body.contractor_refund > 0:
        raise HTTPException(400, "El pago fue directo entre el cliente y el músico: no hay montos que repartir.")
    if not (body.notes or "").strip():
        raise HTTPException(400, "Escribe cómo se resolvió el caso antes de cerrarlo.")
    complaint.admin_musician_amount = 0
    complaint.admin_contractor_refund = 0
    complaint.admin_notes = body.notes.strip()
    complaint.settled_by_admin_id = admin.id
    complaint.refund_status = REFUND_STATUS_NONE
    complaint.settled_at = datetime.utcnow()
    complaint.status = BookingComplaintStatus.settled

    musician = db.get(MusicianProfile, booking.musician_id)
    contractor = db.get(ContractorProfile, booking.contractor_id)
    for profile in (musician, contractor):
        user = db.get(User, profile.user_id) if profile else None
        if user is not None:
            notify_user(
                db,
                user=user,
                type="booking_settled",
                title="Reclamo cerrado",
                message=(
                    "Revisamos el caso y lo cerramos. El pago fue directo entre el cliente y el músico, "
                    "así que cualquier devolución la coordinan ustedes."
                ),
                booking_id=str(booking.id),
            )
    record_admin_audit(
        db,
        admin_user=admin,
        action="settlement.close_direct_complaint",
        target_type="booking",
        target_id=str(booking.id),
        after_state={"notes": complaint.admin_notes},
    )
    db.commit()
    return AdminSettlementOut(
        booking_id=booking.id,
        event_type=booking.event_type,
        event_date=booking.event_date,
        location_city=booking.location_city,
        price_agreed=float(booking.price_agreed) if booking.price_agreed is not None else None,
        retained_total=0,
        released_total=0,
        is_direct=True,
        musician_id=booking.musician_id,
        booking_status=booking.status.value,
        settlement_state=settlement_state_for_booking(booking, complaint, 0, 0),
        complaint=serialize_complaint(complaint),
    )


@router.post("/settlements/{booking_id}/settle")
def settle_admin_booking(
    booking_id: str,
    payload: AdminSettleBooking,
    current_user: User = Depends(deps.get_current_admin),
    db: Session = Depends(deps.get_db),
):
    from datetime import datetime
    from decimal import Decimal
    from uuid import UUID

    from app.models.booking_complaint import (
        REFUND_STATUS_AWAITING_TRANSFER,
        REFUND_STATUS_COMPLETED,
        REFUND_STATUS_NEEDS_ATTENTION,
        REFUND_STATUS_NONE,
        REFUND_STATUS_PROCESSING,
        BookingComplaint,
        BookingComplaintStatus,
    )
    from app.schemas.settlement import AdminSettlementOut
    from app.services.booking_notifications import notify_admins, notify_settlement_completed
    from app.services.cancellation_policy import REFUND_UNRESOLVED
    from app.services.platform_payment import musician_portion_of_paid
    from app.services.settlement import (
        PayoutConflictError,
        booking_has_gateway_mediation,
        detach_booking_from_payout_request,
        fee_portion_from_gross,
        release_retained_payments,
        released_total_for_booking,
        retained_total_for_booking,
        serialize_complaint,
        settlement_state_for_booking,
    )

    body = payload
    if body.payout_evidence_url:
        from app.services.uploads import assert_private_upload_owned
        assert_private_upload_owned(
            db,
            body.payout_evidence_url,
            current_user.id,
            label="comprobante de desembolso",
        )
    booking = db.get(Booking, parse_uuid(booking_id, "booking_id"), with_for_update=True)
    if not booking:
        raise HTTPException(404, "Reserva no encontrada")
    if booking.status not in SETTLEABLE_BOOKING_STATUSES:
        raise HTTPException(400, "Solo se liquidan reservas finalizadas o canceladas con fondos retenidos")
    if booking.status in {
        BookingStatus.payment_retained,
        BookingStatus.in_progress,
        BookingStatus.change_pending,
    }:
        from app.services.booking_lifecycle import clear_pending_changes, is_event_finished
        from app.services.booking_share import disable_booking_share

        if not is_event_finished(booking):
            raise HTTPException(
                400,
                "Solo se liquidan reservas cuyo evento ya haya finalizado o canceladas con fondos retenidos",
            )
        clear_pending_changes(booking)
        booking.status = BookingStatus.completed
        disable_booking_share(booking)
    assert_musician_payout_due(booking)
    if (
        booking.status == BookingStatus.cancelled
        and booking.cancellation_refund_status in REFUND_UNRESOLVED
    ):
        raise HTTPException(
            400,
            "No se puede liquidar una reserva cancelada mientras tenga un reembolso pendiente de resolución",
        )
    # P-03: Validar mediación activa ANTES de ejecutar cualquier reembolso externo.
    if booking_has_gateway_mediation(booking, db):
        raise HTTPException(
            400,
            "No se puede liquidar ni reembolsar mientras exista una mediación activa en la pasarela.",
        )

    complaint = (
        db.query(BookingComplaint)
        .filter(BookingComplaint.booking_id == booking.id)
        .with_for_update()
        .first()
    )
    retained_gross = retained_total_for_booking(db, booking.id)
    if retained_gross <= 0:
        if complaint is None or complaint.status == BookingComplaintStatus.settled or booking.payment_mode != "direct":
            raise HTTPException(400, "No hay fondos retenidos para liquidar")
        return _close_direct_complaint(db, booking, complaint, body, current_user)

    musician_pool = float(
        musician_portion_of_paid(booking, Decimal(str(retained_gross)))
    )
    total = round(body.musician_amount + body.contractor_refund, 2)
    if abs(total - round(musician_pool, 2)) > 0.01:
        raise HTTPException(
            400,
            "La suma de montos (S/ "
            f"{total:.2f}) debe igualar la deuda al músico "
            f"(S/ {musician_pool:.2f}). La comisión de plataforma no se reparte.",
        )

    if complaint:
        # El admin puede resolver la queja aunque el músico no haya respondido (decisión de negocio).
        if (
            complaint.status == BookingComplaintStatus.settled
            and complaint.refund_status != REFUND_STATUS_NEEDS_ATTENTION
        ):
            raise HTTPException(400, "El reclamo ya fue liquidado")

        complaint.admin_musician_amount = body.musician_amount
        complaint.admin_contractor_refund = body.contractor_refund
        complaint.admin_notes = body.notes
        complaint.settled_by_admin_id = current_user.id

        if body.contractor_refund > 0:
            # Mercado Pago solo cobra: la devolución al contratante la transfiere el admin a mano
            # (`/settlements/{id}/refund-transfer`) y el contratante la confirma.
            complaint.refund_status = REFUND_STATUS_AWAITING_TRANSFER
            complaint.refund_rejection_reason = None
        else:
            complaint.refund_status = REFUND_STATUS_NONE
    elif body.contractor_refund > 0:
        raise HTTPException(
            400,
            "Sin reclamo no aplica reembolso al cliente. Desembolsa el total al músico.",
        )

    try:
        if complaint:
            # La queja cambia el reparto: ese show sale del retiro abierto y se paga aquí.
            detach_booking_from_payout_request(db, booking)
        release_retained_payments(
            db,
            booking.id,
            payout_reference=body.payout_reference,
            payout_evidence_url=body.payout_evidence_url,
            payout_notes=body.notes,
            musician_amount=Decimal(str(body.musician_amount)),
            contractor_refund=Decimal(str(body.contractor_refund)),
        )
        if complaint:
            complaint.settled_at = datetime.utcnow()
            complaint.status = BookingComplaintStatus.settled
    except PayoutConflictError as exc:
        db.rollback()
        raise HTTPException(409, str(exc)) from exc
    except ValueError as exc:
        db.rollback()
        raise HTTPException(400, str(exc)) from exc
    except Exception:
        db.rollback()
        raise

    musician = (
        db.query(MusicianProfile)
        .options(joinedload(MusicianProfile.user))
        .filter(MusicianProfile.id == booking.musician_id)
        .first()
    )
    contractor = (
        db.query(ContractorProfile)
        .options(joinedload(ContractorProfile.user))
        .filter(ContractorProfile.id == booking.contractor_id)
        .first()
    )
    _record_single_payout(
        db,
        musician=musician,
        booking=booking,
        amount=Decimal(str(body.musician_amount)),
        reference=body.payout_reference,
        evidence_url=body.payout_evidence_url,
    )
    if musician and musician.user and contractor and contractor.user:
        notify_settlement_completed(
            db,
            musician_user=musician.user,
            contractor_user=contractor.user,
            booking_id=str(booking.id),
            musician_amount=body.musician_amount,
            contractor_refund=body.contractor_refund,
        )

    record_admin_audit(
        db,
        admin_user=current_user,
        action="settlement.settle",
        target_type="booking",
        target_id=str(booking.id),
        after_state={
            "musician_amount": float(body.musician_amount),
            "contractor_refund": float(body.contractor_refund),
            "payout_reference": body.payout_reference,
        },
    )
    db.commit()

    released_gross = released_total_for_booking(db, booking.id)
    released = float(
        musician_released_amount(booking, released_gross, complaint)
    )
    complaint_out = serialize_complaint(complaint)
    deducted_debt = chargeback_deducted_for_booking(db, booking.id)
    remaining_debt = outstanding_musician_chargeback_debt(db, booking.musician_id)

    payout_info = None
    if musician:
        from app.schemas.settlement import MusicianPayoutInfoOut
        payout_info = MusicianPayoutInfoOut(
            payout_method=musician.payout_method,
            payout_bank_name=musician.payout_bank_name,
            payout_account_number=musician.payout_account_number,
            payout_cci=musician.payout_cci,
            payout_phone=musician.payout_phone,
            payout_beneficiary_name=musician.payout_beneficiary_name,
            payout_beneficiary_document=musician.payout_beneficiary_document,
            payout_mp_email=musician.payout_mp_email,
        )

    return AdminSettlementOut(
        booking_id=booking.id,
        event_type=booking.event_type,
        event_date=booking.event_date,
        location_city=booking.location_city,
        price_agreed=(
            float(booking.price_agreed) if booking.price_agreed is not None else None
        ),
        retained_total=0,
        released_total=released,
        retained_gross=0,
        released_gross=released_gross,
        platform_fee_on_retained=0,
        musician_name=(
            musician.stage_name
            if musician and musician.stage_name
            else (musician.user.fullname if musician and musician.user else None)
        ),
        musician_id=musician.id if musician else None,
        contractor_name=(
            contractor.user.fullname if contractor and contractor.user else None
        ),
        booking_status=booking.status.value,
        settlement_state=settlement_state_for_booking(booking, complaint, 0, released),
        musician_chargeback_debt=float(remaining_debt),
        musician_net_payable=musician_net_payable(body.musician_amount, deducted_debt),
        complaint=complaint_out,
        musician_payout_info=payout_info,
        payout_reference=body.payout_reference,
        payout_evidence_url=body.payout_evidence_url,
        payout_notes=body.notes,
    )


@router.post("/settlements/{booking_id}/release", response_model=AdminSettlementOut)
def release_admin_settlement(
    booking_id: str,
    payload: AdminReleaseSettlement = None,
    current_user: User = Depends(deps.get_current_admin),
    db: Session = Depends(deps.get_db),
):
    from decimal import Decimal
    from uuid import UUID

    from app.models.booking_complaint import BookingComplaint, BookingComplaintStatus
    from app.schemas.settlement import AdminSettlementOut, MusicianPayoutInfoOut
    from app.services.booking_notifications import notify_settlement_completed
    from app.services.cancellation_policy import REFUND_UNRESOLVED
    from app.services.platform_payment import musician_portion_of_paid
    from app.services.settlement import (
        PayoutConflictError,
        release_retained_payments,
        released_total_for_booking,
        retained_total_for_booking,
        serialize_complaint,
        settlement_state_for_booking,
    )

    body = payload or AdminReleaseSettlement()
    if body.payout_evidence_url:
        from app.services.uploads import assert_private_upload_owned
        assert_private_upload_owned(
            db,
            body.payout_evidence_url,
            current_user.id,
            label="comprobante de desembolso",
        )
    booking = db.get(Booking, parse_uuid(booking_id, "booking_id"), with_for_update=True)
    if not booking:
        raise HTTPException(404, "Reserva no encontrada")
    if booking.status not in SETTLEABLE_BOOKING_STATUSES:
        raise HTTPException(400, "Solo se liquidan reservas finalizadas o canceladas con fondos retenidos")
    if booking.status in {
        BookingStatus.payment_retained,
        BookingStatus.in_progress,
        BookingStatus.change_pending,
    }:
        from app.services.booking_lifecycle import clear_pending_changes, is_event_finished
        from app.services.booking_share import disable_booking_share

        if not is_event_finished(booking):
            raise HTTPException(
                400,
                "Solo se liquidan reservas cuyo evento ya haya finalizado o canceladas con fondos retenidos",
            )
        clear_pending_changes(booking)
        booking.status = BookingStatus.completed
        disable_booking_share(booking)
    assert_musician_payout_due(booking)
    if (
        booking.status == BookingStatus.cancelled
        and booking.cancellation_refund_status in REFUND_UNRESOLVED
    ):
        raise HTTPException(
            400,
            "No se puede liberar el pago de una reserva cancelada mientras tenga un reembolso pendiente de resolución",
        )

    complaint = (
        db.query(BookingComplaint)
        .filter(BookingComplaint.booking_id == booking.id)
        .first()
    )
    if complaint and complaint.status != BookingComplaintStatus.settled:
        raise HTTPException(
            400,
            "Esta reserva tiene un reclamo activo. Liquídala a través del flujo de reclamos.",
        )

    retained_gross = retained_total_for_booking(db, booking.id)
    if retained_gross <= 0:
        raise HTTPException(400, "No hay fondos retenidos para liquidar")

    musician_amount = float(
        musician_portion_of_paid(booking, Decimal(str(retained_gross)))
    )

    try:
        release_retained_payments(
            db,
            booking.id,
            payout_reference=body.payout_reference,
            payout_evidence_url=body.payout_evidence_url,
            payout_notes=body.payout_notes,
        )
    except PayoutConflictError as exc:
        db.rollback()
        raise HTTPException(409, str(exc)) from exc
    except ValueError as exc:
        db.rollback()
        raise HTTPException(400, str(exc)) from exc

    musician = (
        db.query(MusicianProfile)
        .options(joinedload(MusicianProfile.user))
        .filter(MusicianProfile.id == booking.musician_id)
        .first()
    )
    contractor = (
        db.query(ContractorProfile)
        .options(joinedload(ContractorProfile.user))
        .filter(ContractorProfile.id == booking.contractor_id)
        .first()
    )
    _record_single_payout(
        db,
        musician=musician,
        booking=booking,
        amount=Decimal(str(musician_amount)),
        reference=body.payout_reference,
        evidence_url=body.payout_evidence_url,
    )
    if musician and musician.user and contractor and contractor.user:
        notify_settlement_completed(
            db,
            musician_user=musician.user,
            contractor_user=contractor.user,
            booking_id=str(booking.id),
            musician_amount=musician_amount,
            contractor_refund=0.0,
        )

    record_admin_audit(
        db,
        admin_user=current_user,
        action="settlement.release",
        target_type="booking",
        target_id=str(booking.id),
        after_state={
            "musician_amount": float(musician_amount),
            "payout_reference": body.payout_reference,
        },
    )
    db.commit()

    released_gross = released_total_for_booking(db, booking.id)
    released = float(
        musician_released_amount(booking, released_gross, complaint)
    )
    deducted_debt = chargeback_deducted_for_booking(db, booking.id)
    remaining_debt = outstanding_musician_chargeback_debt(db, booking.musician_id)

    payout_info = None
    if musician:
        payout_info = MusicianPayoutInfoOut(
            payout_method=musician.payout_method,
            payout_bank_name=musician.payout_bank_name,
            payout_account_number=musician.payout_account_number,
            payout_cci=musician.payout_cci,
            payout_phone=musician.payout_phone,
            payout_beneficiary_name=musician.payout_beneficiary_name,
            payout_beneficiary_document=musician.payout_beneficiary_document,
            payout_mp_email=musician.payout_mp_email,
        )

    return AdminSettlementOut(
        booking_id=booking.id,
        event_type=booking.event_type,
        event_date=booking.event_date,
        location_city=booking.location_city,
        price_agreed=(
            float(booking.price_agreed) if booking.price_agreed is not None else None
        ),
        retained_total=0,
        released_total=released,
        retained_gross=0,
        released_gross=released_gross,
        platform_fee_on_retained=0,
        musician_name=(
            musician.stage_name
            if musician and musician.stage_name
            else (musician.user.fullname if musician and musician.user else None)
        ),
        musician_id=musician.id if musician else None,
        contractor_name=(
            contractor.user.fullname if contractor and contractor.user else None
        ),
        booking_status=booking.status.value,
        settlement_state=settlement_state_for_booking(booking, complaint, 0, released),
        musician_chargeback_debt=float(remaining_debt),
        musician_net_payable=musician_net_payable(released, deducted_debt),
        complaint=serialize_complaint(complaint),
        musician_payout_info=payout_info,
        payout_reference=body.payout_reference,
        payout_evidence_url=body.payout_evidence_url,
        payout_notes=body.payout_notes,
    )



@router.post("/settlements/{booking_id}/refund-transfer")
def send_admin_refund_transfer(
    booking_id: str,
    payload: AdminRefundTransfer,
    current_user: User = Depends(deps.get_current_admin),
    db: Session = Depends(deps.get_db),
):
    from datetime import datetime
    from decimal import Decimal
    from uuid import UUID

    from app.models.booking_complaint import (
        REFUND_STATUS_AWAITING_TRANSFER,
        REFUND_STATUS_AWAITING_VALIDATION,
        REFUND_STATUS_REJECTED,
        BookingComplaint,
        BookingComplaintStatus,
    )
    from app.schemas.settlement import AdminSettlementOut
    from app.services.booking_notifications import notify_refund_transfer_sent
    from app.services.platform_payment import musician_portion_of_paid
    from app.services.settlement import (
        complaint_refund_amount,
        fee_portion_from_gross,
        released_total_for_booking,
        retained_total_for_booking,
        serialize_complaint,
        settlement_state_for_booking,
    )

    body = payload
    if body.evidence_url:
        from app.services.uploads import assert_private_upload_owned
        assert_private_upload_owned(
            db,
            body.evidence_url,
            current_user.id,
            label="comprobante de devolución",
        )
    booking = db.get(Booking, parse_uuid(booking_id, "booking_id"))
    if not booking:
        raise HTTPException(404, "Reserva no encontrada")

    # Bloqueo de fila: un doble clic no registra dos devoluciones (el segundo espera y ve el estado nuevo).
    complaint = (
        db.query(BookingComplaint)
        .filter(BookingComplaint.booking_id == booking.id)
        .with_for_update()
        .first()
    )
    if not complaint or complaint.status != BookingComplaintStatus.settled:
        raise HTTPException(400, "El reclamo debe estar liquidado primero")

    refund_amount = complaint_refund_amount(complaint)
    if refund_amount <= 0:
        raise HTTPException(400, "Esta liquidación no incluye devolución al cliente")

    rs = complaint.refund_status or REFUND_STATUS_AWAITING_TRANSFER
    if rs not in {
        REFUND_STATUS_AWAITING_TRANSFER,
        REFUND_STATUS_REJECTED,
        "none",
    }:
        raise HTTPException(
            400,
            "La devolución ya fue enviada o completada. Espera la validación del cliente.",
        )

    evidence = (body.evidence_url or "").strip()
    if not evidence:
        raise HTTPException(400, "Debes adjuntar el comprobante de la transferencia")

    payment = None
    if complaint.refund_payment_id:
        payment = db.get(Payment, complaint.refund_payment_id)
    if payment is None:
        payment = Payment(
            booking_id=booking.id,
            amount=refund_amount,
            currency="PEN",
            payment_type="refund",
            evidence_url=evidence,
            status=PaymentStatus.initiated,
        )
        db.add(payment)
        db.flush()
        complaint.refund_payment_id = payment.id
    else:
        payment.amount = refund_amount
        payment.payment_type = "refund"
        payment.evidence_url = evidence
        payment.status = PaymentStatus.initiated

    complaint.refund_evidence_url = evidence
    complaint.refund_sent_at = datetime.utcnow()
    complaint.refund_sent_by_admin_id = current_user.id
    complaint.refund_status = REFUND_STATUS_AWAITING_VALIDATION
    complaint.refund_rejection_reason = None
    if body.notes:
        note = (complaint.admin_notes or "").strip()
        extra = body.notes.strip()
        complaint.admin_notes = f"{note}\n{extra}".strip() if note else extra

    contractor = (
        db.query(ContractorProfile)
        .options(joinedload(ContractorProfile.user))
        .filter(ContractorProfile.id == booking.contractor_id)
        .first()
    )
    if contractor and contractor.user:
        notify_refund_transfer_sent(
            db,
            contractor_user=contractor.user,
            booking_id=str(booking.id),
            amount=refund_amount,
        )

    record_admin_audit(
        db,
        admin_user=current_user,
        action="settlement.refund_transfer",
        target_type="booking",
        target_id=str(booking.id),
        after_state={
            "refund_amount": float(refund_amount),
            "evidence_url": evidence,
        },
    )
    db.commit()
    db.refresh(complaint)

    retained_gross = retained_total_for_booking(db, booking.id)
    released_gross = released_total_for_booking(db, booking.id)
    retained = float(
        musician_portion_of_paid(booking, Decimal(str(retained_gross)))
    )
    released = float(
        musician_released_amount(booking, released_gross, complaint)
    )
    musician = (
        db.query(MusicianProfile)
        .options(joinedload(MusicianProfile.user))
        .filter(MusicianProfile.id == booking.musician_id)
        .first()
    )
    return AdminSettlementOut(
        booking_id=booking.id,
        event_type=booking.event_type,
        event_date=booking.event_date,
        location_city=booking.location_city,
        price_agreed=(
            float(booking.price_agreed) if booking.price_agreed is not None else None
        ),
        retained_total=retained,
        released_total=released,
        retained_gross=retained_gross,
        released_gross=released_gross,
        platform_fee_on_retained=fee_portion_from_gross(booking, retained_gross),
        musician_name=(
            musician.stage_name
            if musician and musician.stage_name
            else (musician.user.fullname if musician and musician.user else None)
        ),
        contractor_name=(
            contractor.user.fullname if contractor and contractor.user else None
        ),
        booking_status=booking.status.value,
        settlement_state=settlement_state_for_booking(
            booking, complaint, retained, released
        ),
        complaint=serialize_complaint(complaint),
    )


# ── Activity ────────────────────────────────────────────────────────────────


@router.get("/activity", response_model=list[AdminActivityItem])
def get_admin_activity(
    _: User = Depends(deps.get_current_admin),
    db: Session = Depends(deps.get_db),
    skip: int = Query(default=0, ge=0),
    limit: int = Query(default=30, ge=1, le=500),
):
    fetch_window = min(skip + limit, 1000)
    activity: list[AdminActivityItem] = []

    role_labels = {
        UserRole.musician: "Músico",
        UserRole.contractor: "Cliente",
        UserRole.admin: "Administrador",
    }
    recent_users = db.query(User).order_by(User.created_at.desc()).limit(fetch_window).all()
    for user in recent_users:
        activity.append(
            AdminActivityItem(
                id=str(user.id),
                type="user_registered",
                title=f"Nuevo usuario: {user.fullname}",
                subtitle=f"{role_labels.get(user.role, 'Usuario')} · {user.email}",
                href="/admin/users",
                created_at=user.created_at,
            )
        )

    pending_musicians = (
        db.query(MusicianProfile)
        .join(User)
        .filter(MusicianProfile.status == ProfileStatus.pending_review)
        .order_by(MusicianProfile.submitted_at.desc())
        .limit(fetch_window)
        .all()
    )
    for profile in pending_musicians:
        if profile.submitted_at:
            activity.append(
                AdminActivityItem(
                    id=str(profile.id),
                    type="musician_submitted",
                    title=f"Perfil músico enviado: {profile.stage_name}",
                    subtitle=profile.user.email,
                    href="/admin/musicians?status=pending_review",
                    created_at=profile.submitted_at,
                )
            )

    pending_contractors = (
        db.query(ContractorProfile)
        .join(User)
        .filter(ContractorProfile.status == ProfileStatus.pending_review)
        .order_by(ContractorProfile.submitted_at.desc())
        .limit(fetch_window)
        .all()
    )
    for profile in pending_contractors:
        if profile.submitted_at:
            activity.append(
                AdminActivityItem(
                    id=str(profile.id),
                    type="contractor_submitted",
                    title=f"Perfil cliente enviado: {profile.user.fullname}",
                    subtitle=profile.user.email,
                    href="/admin/contractors?status=pending_review",
                    created_at=profile.submitted_at,
                )
            )

    recent_bookings = (
        db.query(Booking).order_by(Booking.updated_at.desc()).limit(fetch_window).all()
    )
    for booking in recent_bookings:
        activity.append(
            AdminActivityItem(
                id=str(booking.id),
                type="booking_updated",
                title=f"Reserva {booking.event_type}",
                subtitle=f"{booking.status.value} · {booking.location_city or booking.location_address}",
                href="/admin/bookings",
                created_at=booking.updated_at or booking.created_at,
            )
        )

    recent_payments = (
        db.query(Payment).order_by(Payment.created_at.desc()).limit(fetch_window).all()
    )
    for payment in recent_payments:
        activity.append(
            AdminActivityItem(
                id=str(payment.id),
                type="payment_event",
                title=(
                    f"{'Reembolso' if payment.payment_type == 'refund' else 'Pago'} · "
                    f"S/ {float(payment.amount or 0):.2f}"
                ),
                subtitle=str(payment.status.value if hasattr(payment.status, 'value') else payment.status),
                href="/admin/payments",
                created_at=payment.created_at,
            )
        )

    activity.sort(key=lambda item: item.created_at, reverse=True)
    return activity[skip : skip + limit]


def _support_ticket_admin_out(
    ticket: SupportTicket,
    *,
    email_status: str | None = None,
    notified_in_app: bool = False,
) -> AdminSupportTicketOut:
    return AdminSupportTicketOut(
        id=ticket.id,
        user_id=ticket.user_id,
        submitter_name=ticket.user.fullname if ticket.user else ticket.guest_name,
        submitter_email=ticket.user.email if ticket.user else ticket.guest_email,
        message=ticket.message,
        status=ticket.status.value,
        admin_response=ticket.admin_response,
        responded_at=ticket.responded_at,
        created_at=ticket.created_at,
        submitted_ip=ticket.submitted_ip,
        submitted_user_agent=ticket.submitted_user_agent,
        submitted_path=ticket.submitted_path,
        email_status=email_status,
        notified_in_app=notified_in_app,
    )


@router.get("/support/tickets", response_model=list[AdminSupportTicketOut])
def list_support_tickets(
    _: User = Depends(deps.get_current_admin),
    db: Session = Depends(deps.get_db),
    status_filter: str | None = Query(default=None, alias="status"),
    skip: int = Query(default=0, ge=0),
    limit: int = Query(default=50, le=200),
):
    query = db.query(SupportTicket).options(joinedload(SupportTicket.user))
    if status_filter:
        try:
            query = query.filter(SupportTicket.status == SupportTicketStatus(status_filter))
        except ValueError as exc:
            raise HTTPException(400, "Estado inválido") from exc
    tickets = (
        query.order_by(SupportTicket.created_at.desc()).offset(skip).limit(limit).all()
    )
    delivery = support_reply_delivery(db, tickets)
    return [_support_ticket_admin_out(ticket, **delivery.get(ticket.id, {})) for ticket in tickets]


@router.get("/support/tickets/{ticket_id}", response_model=AdminSupportTicketOut)
def get_support_ticket(
    ticket_id: str,
    _: User = Depends(deps.get_current_admin),
    db: Session = Depends(deps.get_db),
):
    ticket = db.get(SupportTicket, parse_uuid(ticket_id, "ticket_id"))
    if not ticket:
        raise HTTPException(404, "Ticket no encontrado")
    delivery = support_reply_delivery(db, [ticket])
    return _support_ticket_admin_out(ticket, **delivery.get(ticket.id, {}))


@router.post("/support/tickets/{ticket_id}/respond", response_model=AdminSupportTicketOut)
def respond_support_ticket(
    ticket_id: str,
    payload: SupportTicketRespond,
    current_admin: User = Depends(deps.get_current_admin),
    db: Session = Depends(deps.get_db),
):
    ticket = db.get(SupportTicket, parse_uuid(ticket_id, "ticket_id"))
    if not ticket:
        raise HTTPException(404, "Ticket no encontrado")

    try:
        new_status = SupportTicketStatus(payload.status)
    except ValueError as exc:
        raise HTTPException(400, "Estado inválido") from exc

    ticket.admin_response = payload.response
    ticket.status = new_status
    ticket.responded_by_admin_id = current_admin.id
    ticket.responded_at = datetime.utcnow()
    record_admin_audit(
        db,
        admin_user=current_admin,
        action="support_ticket.respond",
        target_type="support_ticket",
        target_id=str(ticket.id),
        after_state={"status": new_status.value},
    )
    # Primero se guarda la respuesta; si el correo falla, no se pierde y el admin lo ve en pantalla.
    db.commit()
    db.refresh(ticket)
    delivery = deliver_support_reply(db, ticket)
    return _support_ticket_admin_out(ticket, **delivery)


def _serialize_admin_payout_request(
    req: PayoutRequest, musician: MusicianProfile | None
) -> AdminPayoutRequestOut:
    payout_info = None
    if musician:
        payout_info = MusicianPayoutInfoOut(
            payout_method=musician.payout_method,
            payout_bank_name=musician.payout_bank_name,
            payout_account_number=musician.payout_account_number,
            payout_cci=musician.payout_cci,
            payout_phone=musician.payout_phone,
            payout_beneficiary_name=musician.payout_beneficiary_name,
            payout_beneficiary_document=musician.payout_beneficiary_document,
            payout_mp_email=musician.payout_mp_email,
        )

    return AdminPayoutRequestOut(
        id=req.id,
        musician_id=req.musician_id,
        musician_name=(
            musician.stage_name
            if musician and musician.stage_name
            else (musician.user.fullname if musician and musician.user else None)
        ),
        musician_email=musician.user.email if musician and musician.user else None,
        musician_phone=musician.user.phone if musician and musician.user else None,
        amount=float(req.amount or 0),
        status=req.status,
        notes=req.notes,
        created_at=req.created_at,
        processed_at=req.processed_at,
        musician_payout_info=payout_info,
        destination=req.destination,
        payout_reference=req.payout_reference,
        payout_evidence_url=req.payout_evidence_url,
        rejection_reason=req.rejection_reason,
    )


@router.get("/payout-requests")
def list_admin_payout_requests(
    status: str | None = Query(default=None),
    skip: int = Query(default=0, ge=0),
    limit: int = Query(default=100, ge=1, le=500),
    _: User = Depends(deps.get_current_admin),
    db: Session = Depends(deps.get_db),
):
    query = db.query(PayoutRequest)
    if status and status != "all":
        query = query.filter(PayoutRequest.status == status)
    rows = query.order_by(PayoutRequest.created_at.desc()).offset(skip).limit(limit).all()

    musician_ids = {r.musician_id for r in rows if r.musician_id}
    musicians = (
        db.query(MusicianProfile)
        .options(joinedload(MusicianProfile.user))
        .filter(MusicianProfile.id.in_(musician_ids))
        .all()
        if musician_ids
        else []
    )
    musician_by_id = {m.id: m for m in musicians}

    return [_serialize_admin_payout_request(r, musician_by_id.get(r.musician_id)) for r in rows]


@router.post("/payout-requests/{request_id}/process")
def process_admin_payout_request(
    request_id: str,
    payload: AdminPayoutRequestAction | None = None,
    current_admin: User = Depends(deps.get_current_admin),
    db: Session = Depends(deps.get_db),
):
    """Registra el pago de un retiro concreto. Usa el mismo camino que «Por pagar»."""
    from decimal import Decimal

    from app.services.booking_notifications import mark_admin_notifications_read
    from app.services.musician_payouts import (
        build_payout_queue,
        notify_musician_paid,
        register_musician_payout,
    )
    from app.services.settlement import booking_ids_of_payout_request

    # Sin candado aquí: el orden canónico es reservas -> músico -> retiro (lo toma el servicio).
    req = db.get(PayoutRequest, parse_uuid(request_id, "request_id"))
    if not req:
        raise HTTPException(404, "Solicitud de retiro no encontrada")
    if req.status != "pending":
        raise HTTPException(400, f"La solicitud ya fue procesada ({req.status})")

    body = payload or AdminPayoutRequestAction()
    admin_note = body.notes.strip() if body.notes and body.notes.strip() else None

    # Solo se pagan las reservas vinculadas a la solicitud (SEC4-03 / BUG4-02 / BUG5-11).
    linked_booking_ids = booking_ids_of_payout_request(db, req) or list(body.booking_ids or [])
    if not linked_booking_ids:
        raise HTTPException(
            409,
            "Esta solicitud heredada no tiene reservas vinculadas. Indica explícitamente los booking_ids o recházala.",
        )
    if body.booking_ids and not booking_ids_of_payout_request(db, req):
        for b_id in dict.fromkeys(linked_booking_ids):
            db.add(PayoutRequestBooking(payout_request_id=req.id, booking_id=b_id))
        db.flush()

    queue = build_payout_queue(db, musician_id=req.musician_id)
    payable = {s.booking.id: s.amount for s in queue[0].shows} if queue else {}
    for b_id in linked_booking_ids:
        if b_id not in payable:
            db.rollback()
            raise HTTPException(
                409,
                f"La reserva vinculada {str(b_id)[:8]} ya no es elegible para retiro o ya fue liberada. "
                "No transfieras: recházala con un motivo para que el músico pida una nueva.",
            )
    target_total = sum((payable[b_id] for b_id in set(linked_booking_ids)), Decimal("0.00"))
    net_total = max(target_total - queue[0].debt, Decimal("0.00"))
    requested = Decimal(str(req.amount))
    if (
        abs(target_total - requested) > Decimal("0.05")
        and abs(net_total - requested) > Decimal("0.05")
    ):
        db.rollback()
        raise HTTPException(
            409,
            f"El monto elegible de las reservas vinculadas (S/ {net_total:.2f}) ya no coincide con el monto solicitado (S/ {requested:.2f}). Rechaza esta solicitud para que el músico genere una nueva.",
        )

    audit_suffix = f"Procesado por {current_admin.email}"
    if admin_note:
        audit_suffix = f"{audit_suffix}: {admin_note}"
    try:
        result = register_musician_payout(
            db,
            musician_id=req.musician_id,
            booking_ids=linked_booking_ids,
            expected_amount=net_total,
            reference=f"payout_request:{req.id}",
            notes=audit_suffix,
            require_account=False,
        )
    except HTTPException:
        db.rollback()
        raise
    if result.request is None or result.request.id != req.id:
        # Otro admin la rechazó o pagó mientras tanto.
        db.rollback()
        raise HTTPException(409, "Esta solicitud ya no está pendiente. Actualiza la lista.")

    musician = (
        db.query(MusicianProfile)
        .options(joinedload(MusicianProfile.user))
        .filter(MusicianProfile.id == req.musician_id)
        .first()
    )
    if not result.already_registered:
        if musician and musician.user:
            notify_musician_paid(
                db,
                user=musician.user,
                amount=result.amount,
                shows=len(result.booking_ids),
                reference=admin_note or str(req.id)[:8],
                request=req,
            )
        mark_admin_notifications_read(
            db, types=("payout_requested",), meta_key="musician_id", meta_value=req.musician_id
        )
        record_admin_audit(
            db,
            admin_user=current_admin,
            action="payout_request.process",
            target_type="payout_request",
            target_id=str(req.id),
            before_state={"status": "pending"},
            after_state={"status": "processed", "amount": float(req.amount or 0)},
        )
    db.commit()
    db.refresh(req)
    return _serialize_admin_payout_request(req, musician)


@router.post("/payout-requests/{request_id}/reject")
def reject_admin_payout_request(
    request_id: str,
    payload: AdminPayoutRequestAction | None = None,
    current_admin: User = Depends(deps.get_current_admin),
    db: Session = Depends(deps.get_db),
):
    req = db.get(PayoutRequest, parse_uuid(request_id, "request_id"), with_for_update=True)
    if not req:
        raise HTTPException(404, "Solicitud de retiro no encontrada")
    if req.status != "pending":
        raise HTTPException(400, f"La solicitud ya fue procesada ({req.status})")

    body = payload or AdminPayoutRequestAction()
    reason = (body.notes or "").strip() or "Revisa tus datos de cobro y vuelve a pedirlo."
    req.status = "rejected"
    req.processed_at = datetime.utcnow()
    req.rejection_reason = reason

    musician = (
        db.query(MusicianProfile)
        .options(joinedload(MusicianProfile.user))
        .filter(MusicianProfile.id == req.musician_id)
        .first()
    )
    if musician and musician.user:
        notify_user(
            db,
            user=musician.user,
            type="payout_rejected",
            title="No pudimos pagar tu retiro",
            message=f"Retiro de S/ {float(req.amount):.2f}. Motivo: {reason}",
            meta={"payout_request_id": str(req.id), "status": "rejected"},
        )

    from app.services.booking_notifications import mark_admin_notifications_read

    mark_admin_notifications_read(
        db, types=("payout_requested",), meta_key="musician_id", meta_value=req.musician_id
    )
    record_admin_audit(
        db,
        admin_user=current_admin,
        action="payout_request.reject",
        target_type="payout_request",
        target_id=str(req.id),
        before_state={"status": "pending"},
        after_state={"status": "rejected", "reason": reason},
    )
    db.commit()
    db.refresh(req)
    return _serialize_admin_payout_request(req, musician)


@router.get("/audit-logs", response_model=list[AdminAuditLogOut])
def list_admin_audit_logs(
    action: str | None = Query(default=None),
    target_type: str | None = Query(default=None),
    target_id: str | None = Query(default=None),
    skip: int = Query(default=0, ge=0),
    limit: int = Query(default=50, ge=1, le=200),
    _: User = Depends(deps.get_current_admin),
    db: Session = Depends(deps.get_db),
):
    from app.models.admin_audit_log import AdminAuditLog

    query = db.query(AdminAuditLog)
    if action:
        query = query.filter(AdminAuditLog.action == action)
    if target_type:
        query = query.filter(AdminAuditLog.target_type == target_type)
    if target_id:
        query = query.filter(AdminAuditLog.target_id == target_id)
    rows = (
        query.order_by(AdminAuditLog.created_at.desc(), AdminAuditLog.id.asc())
        .offset(skip)
        .limit(limit)
        .all()
    )
    return [AdminAuditLogOut.model_validate(row, from_attributes=True) for row in rows]


@router.post("/maintenance/sweep")
def run_maintenance_sweep(
    _: User = Depends(deps.get_current_admin),
    db: Session = Depends(deps.get_db),
):
    """Barrido idempotente de estados vencidos:
    1) Expira BookingLinks activos pasados de expires_at o con reserva cancelada.
    2) Cancela cotizaciones >48h sin confirmación ni pago retenido.
    3) Promueve a completed reservas cuyo periodo de gracia post-evento (>24h) venció sin reclamo pendiente.
    """
    from app.models.booking_complaint import BookingComplaint, BookingComplaintStatus
    from app.models.booking_link import BookingLink, BookingLinkStatus
    from app.services.booking_lifecycle import (
        expire_stale_booking_links,
        QUOTE_STAGE_STATUSES,
        expire_stale_quote_bookings,
        is_review_grace_period_expired,
    )
    from app.services.booking_share import disable_booking_share

    active_links = (
        db.query(BookingLink)
        .filter(BookingLink.status == BookingLinkStatus.active)
        .all()
    )
    expired_links = expire_stale_booking_links(db, active_links, commit=False)

    quote_candidates = (
        db.query(Booking)
        .filter(
            Booking.status.in_(
                QUOTE_STAGE_STATUSES
            )
        )
        .all()
    )
    expired_quotes = expire_stale_quote_bookings(db, quote_candidates, commit=False)

    post_event_candidates = (
        db.query(Booking)
        .filter(
            Booking.status.in_(
                [
                    BookingStatus.payment_retained,
                    BookingStatus.in_progress,
                    BookingStatus.payment_released,
                ]
            )
        )
        .all()
    )
    grace_expired = [
        b for b in post_event_candidates if is_review_grace_period_expired(b)
    ]
    completed_count = 0
    if grace_expired:
        grace_ids = [b.id for b in grace_expired]
        unsettled_ids = {
            row[0]
            for row in db.query(BookingComplaint.booking_id)
            .filter(
                BookingComplaint.booking_id.in_(grace_ids),
                BookingComplaint.status != BookingComplaintStatus.settled,
            )
            .all()
        }
        for booking in grace_expired:
            if booking.id in unsettled_ids:
                continue
            booking.status = BookingStatus.completed
            disable_booking_share(booking)
            completed_count += 1

    db.commit()
    return {
        "expired_links": len(expired_links),
        "expired_quotes": len(expired_quotes),
        "completed_bookings": completed_count,
    }


