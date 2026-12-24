"""Cola «Por pagar»: un solo pago por músico, con todos sus shows listos.

Chivapp transfiere por fuera (Yape, banco); aquí solo se calcula cuánto y a dónde, y se registra
la operación. Todas las formas de registrar un pago pasan por `release_retained_payments`, que
bloquea las filas y rechaza pagar un show que ya está en otro retiro abierto.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy.orm import Session, joinedload

from app.models.booking import Booking, BookingStatus
from app.models.booking_complaint import BookingComplaint, BookingComplaintStatus
from app.models.contractor_profile import ContractorProfile
from app.models.musician_profile import MusicianProfile
from app.models.notification import Notification
from app.models.payment import Payment, PaymentStatus
from app.models.payout_request import PayoutRequest, PayoutRequestBooking
from app.models.user import User
from app.services.platform_payment import musician_portion_of_paid
from app.services.settlement import (
    booking_ids_of_payout_request,
    effective_booking_statuses,
    outstanding_musician_chargeback_debt,
    refund_in_review_amount,
    release_retained_payments,
    settlement_state_for_booking,
)

CENT = Decimal("0.01")
ACCOUNT_REQUEST_TYPE = "payout_account_requested"
# Un aviso al día basta para pedir la cuenta de cobro.
ACCOUNT_REQUEST_COOLDOWN = timedelta(hours=24)

# Reservas que pueden tener dinero retenido a favor del músico.
_MONEY_STATUSES = (
    BookingStatus.payment_retained,
    BookingStatus.change_pending,
    BookingStatus.in_progress,
    BookingStatus.payment_released,
    BookingStatus.completed,
    BookingStatus.cancelled,
)


def _money(value) -> Decimal:
    return Decimal(str(value or 0)).quantize(CENT, rounding=ROUND_HALF_UP)


def payout_destination(musician: MusicianProfile | None) -> str | None:
    """Cuenta de cobro en una línea, o None si falta el dato con el que se transfiere."""
    if musician is None:
        return None

    def clean(value) -> str:
        return (value or "").strip()

    method = clean(musician.payout_method)
    if method == "yape_plin" and clean(musician.payout_phone):
        return f"Yape / Plin {clean(musician.payout_phone)}"
    if method == "bank_transfer":
        bank = clean(musician.payout_bank_name) or "Cuenta bancaria"
        if clean(musician.payout_account_number):
            return f"{bank} · cuenta {clean(musician.payout_account_number)}"
        if clean(musician.payout_cci):
            return f"{bank} · CCI {clean(musician.payout_cci)}"
    if method == "mercadopago" and clean(musician.payout_mp_email):
        return f"Mercado Pago {clean(musician.payout_mp_email)}"
    return None


@dataclass
class PayoutShow:
    booking: Booking
    amount: Decimal
    gross: Decimal
    reason: str | None = None  # None = se puede pagar
    complaint: BookingComplaint | None = None
    available_at: datetime | None = None


@dataclass
class PayoutRow:
    musician: MusicianProfile
    shows: list[PayoutShow] = field(default_factory=list)
    held: list[PayoutShow] = field(default_factory=list)
    debt: Decimal = Decimal("0.00")
    pending_request: PayoutRequest | None = None
    account_requested_at: datetime | None = None

    @property
    def gross(self) -> Decimal:
        return sum((s.amount for s in self.shows), Decimal("0.00"))

    @property
    def net(self) -> Decimal:
        return max(self.gross - self.debt, Decimal("0.00")).quantize(CENT)


def _held_reason(state: str, complaint: BookingComplaint | None) -> str | None:
    if state == "payable":
        return None
    if state == "refund_review":
        return "refund_review"
    if state == "awaiting_reviews":
        return "claim_window"
    if complaint is not None and (
        complaint.status != BookingComplaintStatus.settled or state == "needs_attention"
    ):
        return "complaint"
    return "mediation"


def build_payout_queue(db: Session, *, musician_id: UUID | None = None) -> list[PayoutRow]:
    """Una fila por músico: lo que se le puede pagar y lo que sigue retenido."""
    from app.services.booking_lifecycle import (
        REVIEW_GRACE_HOURS,
        booking_event_end_datetime,
        is_event_finished,
    )

    query = (
        db.query(Payment)
        .join(Booking, Booking.id == Payment.booking_id)
        .filter(
            Payment.status == PaymentStatus.retained,
            Payment.payment_type.is_distinct_from("refund"),
            Booking.status.in_(_MONEY_STATUSES),
            Booking.musician_id.isnot(None),
        )
    )
    if musician_id is not None:
        query = query.filter(Booking.musician_id == musician_id)
    gross_by_booking: dict = {}
    for payment in query.all():
        gross_by_booking[payment.booking_id] = (
            gross_by_booking.get(payment.booking_id, Decimal("0.00")) + _money(payment.amount)
        )
    if not gross_by_booking:
        return []

    bookings = [
        b
        for b in db.query(Booking)
        .options(
            joinedload(Booking.musician).joinedload(MusicianProfile.user),
            joinedload(Booking.contractor).joinedload(ContractorProfile.user),
        )
        .filter(Booking.id.in_(gross_by_booking.keys()))
        .order_by(Booking.event_date.asc(), Booking.start_time.asc(), Booking.id.asc())
        .all()
        # Un show por realizarse todavía no es un pago pendiente.
        if b.status in {BookingStatus.completed, BookingStatus.cancelled} or is_event_finished(b)
    ]
    booking_ids = [b.id for b in bookings]
    complaints = {
        c.booking_id: c
        for c in (
            db.query(BookingComplaint).filter(BookingComplaint.booking_id.in_(booking_ids)).all()
            if booking_ids
            else []
        )
    }
    effective = effective_booking_statuses(db, bookings, complaints).status_by_id

    rows: dict = {}
    for booking in bookings:
        gross = gross_by_booking[booking.id]
        portion = musician_portion_of_paid(booking, gross)
        amount = _money(portion - refund_in_review_amount(booking, portion))
        if amount <= 0:
            continue
        complaint = complaints.get(booking.id)
        state = settlement_state_for_booking(
            booking, complaint, float(portion), 0.0, effective_status=effective[booking.id]
        )
        if state in {"none", "in_progress", "settled"}:
            continue
        show = PayoutShow(
            booking=booking,
            amount=amount,
            gross=gross,
            reason=_held_reason(state, complaint),
            complaint=complaint,
        )
        if show.reason == "claim_window":
            show.available_at = booking_event_end_datetime(booking) + timedelta(
                hours=REVIEW_GRACE_HOURS
            )
        row = rows.setdefault(booking.musician_id, PayoutRow(musician=booking.musician))
        (row.held if show.reason else row.shows).append(show)

    if not rows:
        return []
    for request in (
        db.query(PayoutRequest)
        .filter(PayoutRequest.musician_id.in_(rows.keys()), PayoutRequest.status == "pending")
        .order_by(PayoutRequest.created_at.asc())
        .all()
    ):
        rows[request.musician_id].pending_request = request
    asked_at = {
        user_id: created_at
        for user_id, created_at in db.query(Notification.user_id, Notification.created_at)
        .filter(
            Notification.type == ACCOUNT_REQUEST_TYPE,
            Notification.user_id.in_([r.musician.user_id for r in rows.values()]),
        )
        .order_by(Notification.created_at.asc())
        .all()
    }
    for key, row in rows.items():
        row.debt = _money(outstanding_musician_chargeback_debt(db, key))
        row.account_requested_at = asked_at.get(row.musician.user_id)
    # Primero lo que se puede pagar; dentro, el show más antiguo.
    return sorted(
        rows.values(),
        key=lambda r: (
            not r.shows,
            (r.shows or r.held)[0].booking.event_date,
            str(r.musician.id),
        ),
    )


def request_payout_account(db: Session, musician: MusicianProfile) -> tuple[datetime, bool]:
    """Pide al músico su cuenta de cobro. Devuelve (cuándo se pidió, si se envió ahora)."""
    from app.services.booking_notifications import notify_user

    last = (
        db.query(Notification)
        .filter(
            Notification.user_id == musician.user_id,
            Notification.type == ACCOUNT_REQUEST_TYPE,
        )
        .order_by(Notification.created_at.desc())
        .first()
    )
    now = datetime.utcnow()
    if last is not None and last.created_at is not None:
        created = last.created_at.replace(tzinfo=None)
        if now - created < ACCOUNT_REQUEST_COOLDOWN:
            return last.created_at, False
    notify_user(
        db,
        user=musician.user,
        type=ACCOUNT_REQUEST_TYPE,
        title="Falta tu cuenta de cobro",
        message=(
            "Tienes un pago listo, pero no sabemos a dónde enviarlo. "
            "Agrega tu Yape, Plin o cuenta bancaria en tu perfil."
        ),
        meta={"musician_id": str(musician.id)},
    )
    return now, True


def record_paid_payout(
    db: Session,
    *,
    musician: MusicianProfile,
    booking_ids: list,
    amount: Decimal,
    reference: str | None,
    evidence_url: str | None,
    notes: str | None,
    request: PayoutRequest | None = None,
) -> PayoutRequest | None:
    """Deja el pago en el historial de retiros: cierra el retiro abierto o crea uno ya pagado."""
    if request is None:
        if amount <= 0:
            return None
        request = PayoutRequest(musician_id=musician.id, amount=amount, status="processed")
        db.add(request)
        db.flush()
    elif amount > 0:
        request.amount = amount
    request.status = "processed"
    request.processed_at = datetime.utcnow()
    request.payout_reference = (reference or "")[:100] or None
    request.payout_evidence_url = evidence_url
    request.destination = payout_destination(musician)
    request.rejection_reason = None
    if notes:
        request.notes = f"{request.notes} | {notes}" if request.notes else notes
    db.query(PayoutRequestBooking).filter(
        PayoutRequestBooking.payout_request_id == request.id
    ).delete(synchronize_session=False)
    for booking_id in booking_ids:
        db.add(PayoutRequestBooking(payout_request_id=request.id, booking_id=booking_id))
    db.flush()
    return request


@dataclass
class PayoutResult:
    request: PayoutRequest | None
    amount: Decimal
    booking_ids: list
    already_registered: bool = False


def _already_paid_result(
    db: Session, musician_id, booking_ids: list, reference: str
) -> PayoutResult | None:
    """El mismo pago enviado dos veces: mismos shows y mismo número de operación."""
    requests = (
        db.query(PayoutRequest)
        .filter(
            PayoutRequest.musician_id == musician_id,
            PayoutRequest.status == "processed",
            PayoutRequest.payout_reference == reference,
        )
        .all()
    )
    for request in requests:
        if set(booking_ids_of_payout_request(db, request)) == set(booking_ids):
            return PayoutResult(
                request=request,
                amount=_money(request.amount),
                booking_ids=booking_ids,
                already_registered=True,
            )
    return None


def register_musician_payout(
    db: Session,
    *,
    musician_id: UUID,
    booking_ids: list,
    expected_amount: Decimal,
    reference: str,
    evidence_url: str | None = None,
    notes: str | None = None,
    require_account: bool = True,
) -> PayoutResult:
    """Registra una transferencia ya hecha: libera todos sus shows y cierra su retiro abierto.

    Atómico (no hace commit) y seguro ante doble envío: bloquea reservas, músico y retiros en ese
    orden, y vuelve a calcular el monto después de tener los candados.
    """
    from app.services.booking_lifecycle import clear_pending_changes
    from app.services.booking_share import disable_booking_share

    ids = sorted({UUID(str(b)) for b in booking_ids}, key=str)
    if not ids:
        raise HTTPException(400, "Elige al menos un show para pagar.")
    locked = (
        db.query(Booking)
        .filter(Booking.id.in_(ids))
        .order_by(Booking.id.asc())
        .populate_existing()
        .with_for_update()
        .all()
    )
    if len(locked) != len(ids) or any(b.musician_id != musician_id for b in locked):
        raise HTTPException(400, "Hay shows que no son de este músico. Actualiza la lista.")
    musician = (
        db.query(MusicianProfile)
        .filter(MusicianProfile.id == musician_id)
        .populate_existing()
        .with_for_update()
        .one()
    )
    pending = (
        db.query(PayoutRequest)
        .filter(PayoutRequest.musician_id == musician_id, PayoutRequest.status == "pending")
        .populate_existing()
        .with_for_update()
        .all()
    )

    repeated = _already_paid_result(db, musician_id, ids, reference)
    if repeated is not None:
        return repeated

    queue = build_payout_queue(db, musician_id=musician_id)
    row = queue[0] if queue else PayoutRow(musician=musician)
    payable = {s.booking.id: s for s in row.shows}
    blocked = [b for b in ids if b not in payable]
    if blocked:
        held = {s.booking.id for s in row.held}
        detail = (
            "Un show quedó retenido (reclamo, reembolso o plazo de reclamo) y no se puede pagar."
            if any(b in held for b in blocked)
            else "Uno de estos shows ya fue pagado o ya no tiene saldo."
        )
        raise HTTPException(
            409, f"{detail} Si aún no transferiste, no lo hagas: actualiza la lista y revisa el monto."
        )
    gross = sum((payable[b].amount for b in ids), Decimal("0.00"))
    net = max(gross - row.debt, Decimal("0.00")).quantize(CENT)
    if abs(net - _money(expected_amount)) >= CENT:
        raise HTTPException(
            409,
            f"El monto por pagar cambió: ahora es S/ {net:.2f}. "
            "Si aún no transferiste, actualiza la lista antes de hacerlo.",
        )
    if require_account and net > 0 and payout_destination(musician) is None:
        raise HTTPException(
            409, "Este músico no tiene cuenta de cobro. Pídesela antes de registrar el pago."
        )

    request = next(
        (r for r in pending if set(booking_ids_of_payout_request(db, r)) & set(ids)), None
    )
    for booking in locked:
        if booking.status not in {BookingStatus.completed, BookingStatus.cancelled}:
            clear_pending_changes(booking)
            booking.status = BookingStatus.completed
            disable_booking_share(booking)
    db.flush()
    for booking_id in ids:
        try:
            release_retained_payments(
                db,
                booking_id,
                payout_reference=reference,
                payout_evidence_url=evidence_url,
                payout_notes=notes,
                payout_request_id=request.id if request else None,
            )
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
    record = record_paid_payout(
        db,
        musician=musician,
        booking_ids=ids,
        amount=net,
        reference=reference,
        evidence_url=evidence_url,
        notes=notes,
        request=request,
    )
    return PayoutResult(request=record, amount=net, booking_ids=ids)


def notify_musician_paid(
    db: Session,
    *,
    user: User,
    amount: Decimal,
    shows: int,
    reference: str,
    request: PayoutRequest | None,
) -> None:
    """Aviso en la app y correo. Un fallo del correo nunca deshace el pago registrado."""
    import logging

    from app.core.config import settings
    from app.core.timezone import now_peru_naive
    from app.services.booking_notifications import notify_user
    from app.services.email.defaults import APP_NAME
    from app.services.email.service import send_templated_email

    plural = "1 show" if shows == 1 else f"{shows} shows"
    message = (
        f"Te transferimos S/ {amount:.2f} por {plural}. Número de operación: {reference}."
        if amount > 0
        else f"El saldo de {plural} cubrió un descuento pendiente por contracargo."
    )
    notify_user(
        db,
        user=user,
        type="payout_processed",
        title="Pago enviado" if amount > 0 else "Descuento aplicado",
        message=message,
        meta={"payout_request_id": str(request.id) if request else None, "status": "processed"},
    )
    if amount <= 0 or not user.email or user.email.endswith("@guest.local"):
        return
    try:
        send_templated_email(
            db,
            slug="musician_payout_completed",
            to=user.email,
            context={
                "user_name": user.fullname or "Músico",
                "amount": f"{amount:.2f}",
                "paid_date": now_peru_naive().strftime("%d/%m/%Y"),
                "booking_id": reference,
                "action_url": f"{settings.FRONTEND_URL.rstrip('/')}/musician/earnings",
                "app_name": APP_NAME,
            },
            user_id=user.id,
            meta={
                "payout_request_id": str(request.id) if request else None,
                "amount": float(amount),
            },
        )
    except Exception as exc:  # noqa: BLE001
        logging.getLogger(__name__).warning("Error enviando correo de pago al músico: %s", exc)
