"""Dinero del administrador: «Por hacer», «Por pagar» y reembolsos por transferir."""

from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session, joinedload

from app.api import deps
from app.api.booking_helpers import parse_uuid
from app.models.musician_profile import MusicianProfile
from app.models.user import User
from app.schemas.admin_treasury import (
    AdminTodoOut,
    PayableMusicianOut,
    PayablePendingRequestOut,
    PayableShowOut,
    RefundTaskOut,
    RegisterPayoutIn,
    RegisterPayoutOut,
    RequestAccountOut,
)
from app.schemas.settlement import MusicianPayoutInfoOut
from app.services.admin_audit import record_admin_audit
from app.services.admin_todo import build_admin_todo, list_refund_tasks, musician_display_name
from app.services.musician_payouts import (
    PayoutRow,
    PayoutShow,
    build_payout_queue,
    notify_musician_paid,
    payout_destination,
    register_musician_payout,
    request_payout_account,
)
from app.services.settlement import refund_in_review_amount

router = APIRouter(prefix="/admin", tags=["Admin"])


def _show_out(show: PayoutShow) -> PayableShowOut:
    booking = show.booking
    detail = None
    if show.reason == "complaint" and show.complaint is not None:
        detail = show.complaint.reason
    elif show.reason == "refund_review":
        refund = refund_in_review_amount(booking, booking.cancellation_refund_amount or 0)
        detail = f"Se devolverán S/ {refund:.2f} al cliente"
    return PayableShowOut(
        booking_id=booking.id,
        event_type=booking.event_type or "Evento",
        event_date=booking.event_date,
        location_city=booking.location_city,
        contractor_name=(
            booking.contractor.user.fullname
            if booking.contractor and booking.contractor.user
            else None
        ),
        amount=float(show.amount),
        gross=float(show.gross),
        held_reason=show.reason,
        held_detail=detail,
        available_at=show.available_at,
    )


def _row_out(row: PayoutRow) -> PayableMusicianOut:
    musician = row.musician
    user = musician.user
    return PayableMusicianOut(
        musician_id=musician.id,
        musician_name=musician_display_name(musician) or "Músico",
        musician_email=user.email if user else None,
        musician_phone=user.phone if user else None,
        shows=[_show_out(s) for s in row.shows],
        held=[_show_out(s) for s in row.held],
        gross_amount=float(row.gross),
        chargeback_debt=float(row.debt),
        net_amount=float(row.net),
        destination=payout_destination(musician),
        payout_info=MusicianPayoutInfoOut(
            **{name: getattr(musician, name) for name in MusicianPayoutInfoOut.model_fields}
        ),
        account_requested_at=row.account_requested_at,
        pending_request=(
            PayablePendingRequestOut(
                id=row.pending_request.id,
                amount=float(row.pending_request.amount),
                created_at=row.pending_request.created_at,
            )
            if row.pending_request
            else None
        ),
    )


@router.get("/todo", response_model=AdminTodoOut)
def get_admin_todo(
    _: User = Depends(deps.get_current_admin),
    db: Session = Depends(deps.get_db),
):
    return build_admin_todo(db)


@router.get("/refunds", response_model=list[RefundTaskOut])
def get_admin_refunds(
    _: User = Depends(deps.get_current_admin),
    db: Session = Depends(deps.get_db),
):
    return list_refund_tasks(db)


@router.get("/payables", response_model=list[PayableMusicianOut])
def get_admin_payables(
    _: User = Depends(deps.get_current_admin),
    db: Session = Depends(deps.get_db),
):
    return [_row_out(row) for row in build_payout_queue(db)]


@router.post("/payables/{musician_id}/request-account", response_model=RequestAccountOut)
def request_musician_account(
    musician_id: str,
    current_admin: User = Depends(deps.get_current_admin),
    db: Session = Depends(deps.get_db),
):
    # El candado evita dos avisos iguales con un doble clic.
    musician = db.get(
        MusicianProfile, parse_uuid(musician_id, "musician_id"), with_for_update=True
    )
    if musician is None or musician.user is None:
        raise HTTPException(404, "Músico no encontrado")
    if payout_destination(musician) is not None:
        raise HTTPException(400, "Este músico ya registró su cuenta de cobro. Actualiza la lista.")
    requested_at, sent_now = request_payout_account(db, musician)
    if sent_now:
        record_admin_audit(
            db,
            admin_user=current_admin,
            action="payout.request_account",
            target_type="musician_profile",
            target_id=str(musician.id),
        )
    db.commit()
    return RequestAccountOut(requested_at=requested_at, sent_now=sent_now)


@router.post("/payables/{musician_id}/pay", response_model=RegisterPayoutOut)
def pay_musician(
    musician_id: str,
    payload: RegisterPayoutIn,
    current_admin: User = Depends(deps.get_current_admin),
    db: Session = Depends(deps.get_db),
):
    """Registra una transferencia ya hecha: todos los shows elegidos quedan pagados a la vez."""
    from app.services.booking_notifications import mark_admin_notifications_read

    musician_uuid = parse_uuid(musician_id, "musician_id")
    musician = (
        db.query(MusicianProfile)
        .options(joinedload(MusicianProfile.user))
        .filter(MusicianProfile.id == musician_uuid)
        .first()
    )
    if musician is None:
        raise HTTPException(404, "Músico no encontrado")
    reference = payload.reference
    if payload.expected_amount > 0:
        if not reference or len(reference) < 3:
            raise HTTPException(400, "Escribe el número de operación de la transferencia.")
    else:
        reference = reference or "Descuento por contracargo"
    if payload.evidence_url:
        from app.services.uploads import assert_private_upload_owned

        assert_private_upload_owned(
            db, payload.evidence_url, current_admin.id, label="comprobante de pago"
        )

    try:
        result = register_musician_payout(
            db,
            musician_id=musician_uuid,
            booking_ids=payload.booking_ids,
            expected_amount=Decimal(payload.expected_amount),
            reference=reference,
            evidence_url=payload.evidence_url,
            notes=payload.notes,
        )
    except HTTPException:
        db.rollback()
        raise
    if not result.already_registered:
        if musician.user:
            notify_musician_paid(
                db,
                user=musician.user,
                amount=result.amount,
                shows=len(result.booking_ids),
                reference=reference,
                request=result.request,
            )
        mark_admin_notifications_read(
            db, types=("payout_requested",), meta_key="musician_id", meta_value=musician_uuid
        )
        record_admin_audit(
            db,
            admin_user=current_admin,
            action="musician.payout",
            target_type="musician_profile",
            target_id=str(musician_uuid),
            after_state={
                "amount": float(result.amount),
                "booking_ids": [str(b) for b in result.booking_ids],
                "payout_reference": reference,
            },
        )
    db.commit()
    return RegisterPayoutOut(
        payout_request_id=result.request.id if result.request else None,
        amount=float(result.amount),
        booking_ids=result.booking_ids,
        reference=reference,
        already_registered=result.already_registered,
    )
