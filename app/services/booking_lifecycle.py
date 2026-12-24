from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from fastapi import HTTPException
from sqlalchemy.orm import Session, object_session

from app.core.timezone import clock_12h, PERU_TIMEZONE, combine_peru_datetime, now_peru
from app.models.booking import Booking, BookingStatus
from app.models.payment import Payment, PaymentStatus


CONFIRMED_LIKE = {
    BookingStatus.payment_retained,
    BookingStatus.change_pending,
    # Legacy (unreachable): kept so old rows behave like a confirmed booking.
    BookingStatus.in_progress,
    BookingStatus.payment_released,
    BookingStatus.completed,
}


DEFAULT_EVENT_DURATION_MINUTES = 120
REVIEW_GRACE_HOURS = 24


def booking_event_datetime(booking: Booking) -> datetime:
    return combine_peru_datetime(booking.event_date, booking.start_time)


def booking_event_end_datetime(booking: Booking) -> datetime:
    start_dt = booking_event_datetime(booking)
    if booking.end_time is not None:
        end_dt = combine_peru_datetime(booking.event_date, booking.end_time)
        if booking.end_time <= booking.start_time:
            end_dt += timedelta(days=1)
        return end_dt
    return start_dt + timedelta(minutes=DEFAULT_EVENT_DURATION_MINUTES)


def is_event_started(
    booking: Booking,
    *,
    now: datetime | None = None,
    tolerance_minutes: int = 0,
) -> bool:
    event_dt = booking_event_datetime(booking) - timedelta(minutes=tolerance_minutes)
    if now is None:
        current = now_peru()
    elif now.tzinfo is None:
        current = now.replace(tzinfo=PERU_TIMEZONE)
    else:
        current = now.astimezone(PERU_TIMEZONE)
    return current >= event_dt


def is_event_finished(
    booking: Booking,
    *,
    now: datetime | None = None,
) -> bool:
    if not is_event_started(booking, now=now):
        return False
    end_dt = booking_event_end_datetime(booking)
    if now is None:
        current = now_peru()
    elif now.tzinfo is None:
        current = now.replace(tzinfo=PERU_TIMEZONE)
    else:
        current = now.astimezone(PERU_TIMEZONE)
    return current >= end_dt


def is_review_grace_period_expired(
    booking: Booking,
    *,
    now: datetime | None = None,
    hours: int = REVIEW_GRACE_HOURS,
) -> bool:
    if not is_event_finished(booking, now=now):
        return False
    end_dt = booking_event_end_datetime(booking)
    if now is None:
        current = now_peru()
    elif now.tzinfo is None:
        current = now.replace(tzinfo=PERU_TIMEZONE)
    else:
        current = now.astimezone(PERU_TIMEZONE)
    return current >= (end_dt + timedelta(hours=hours))


def _peru_now(now: datetime | None = None) -> datetime:
    if now is None:
        return now_peru()
    if now.tzinfo is None:
        return now.replace(tzinfo=PERU_TIMEZONE)
    return now.astimezone(PERU_TIMEZONE)


# --- Reclamo del cliente (24 h desde el fin del show) y pago al músico ---

SUPPORT_CONTACT = "soporte@chiv.app"

# Con 3 estrellas o más la calificación final cuenta como conformidad: el pago al músico no espera el plazo.
CONFORMING_MIN_RATING = 3

CLAIMABLE_STATUSES = {
    BookingStatus.payment_retained,
    BookingStatus.change_pending,
    BookingStatus.in_progress,
    BookingStatus.payment_released,
    BookingStatus.completed,
}


def claim_deadline(booking: Booking) -> datetime:
    """Hasta cuándo el cliente puede reclamar: 24 h después del fin del show."""
    return booking_event_end_datetime(booking) + timedelta(hours=REVIEW_GRACE_HOURS)


def is_claim_window_open(booking: Booking, *, now: datetime | None = None) -> bool:
    """Abierta desde la hora de inicio del show hasta 24 h después de su fin, haya cerrado o no el músico."""
    if booking.status not in CLAIMABLE_STATUSES:
        return False
    return is_event_started(booking, now=now) and _peru_now(now) < claim_deadline(booking)


def format_peru_deadline(value: datetime) -> str:
    local = value.astimezone(PERU_TIMEZONE)
    return f"{local:%d/%m/%Y} a las {clock_12h(local)}"


def assert_can_open_claim(booking: Booking) -> None:
    """El cliente puede reclamar aunque la reserva ya esté cerrada, pero solo dentro del plazo."""
    if booking.status not in CLAIMABLE_STATUSES:
        raise HTTPException(400, "Solo puedes reclamar en una reserva confirmada.")
    assert_event_started(
        booking,
        detail="Podrás reclamar desde la hora de inicio del show.",
    )
    deadline = claim_deadline(booking)
    if _peru_now() >= deadline:
        raise HTTPException(
            400,
            f"El plazo para reclamar venció el {format_peru_deadline(deadline)} "
            f"(24 horas después del show). Si necesitas ayuda, escríbenos a {SUPPORT_CONTACT}.",
        )
    if booking_facts(booking).released > 0:
        raise HTTPException(
            400,
            "El pago de esta reserva ya se entregó al músico. "
            f"Si necesitas ayuda, escríbenos a {SUPPORT_CONTACT}.",
        )


@dataclass
class BookingFacts:
    """Datos de otras tablas que hacen falta para saber qué sigue en una reserva."""

    retained: Decimal = Decimal("0.00")
    released: Decimal = Decimal("0.00")
    refunded: bool = False
    in_mediation: bool = False
    has_final_review: bool = False
    client_conforming: bool = False
    has_musician_rating: bool = False
    complaint_status: str | None = None
    complaint_refund_status: str | None = None
    complaint_by_client: bool = False


def load_booking_facts(db: Session, bookings: list[Booking]) -> dict:
    """Carga en lote pagos, calificaciones y reclamos de varias reservas (sin una consulta por fila)."""
    from app.models.booking import BookingReview
    from app.models.booking_complaint import BookingComplaint
    from app.models.contractor_profile import ContractorProfile
    from app.models.contractor_recommendation import ContractorRecommendation

    facts = {b.id: BookingFacts() for b in bookings}
    if not facts:
        return facts
    ids = list(facts)
    by_id = {b.id: b for b in bookings}

    for payment in (
        db.query(Payment)
        .filter(Payment.booking_id.in_(ids), Payment.payment_type.is_distinct_from("refund"))
        .all()
    ):
        row = facts[payment.booking_id]
        amount = Decimal(str(payment.amount or 0))
        if payment.status == PaymentStatus.retained:
            row.retained += amount
        elif payment.status == PaymentStatus.released:
            row.released += amount
        elif payment.status == PaymentStatus.refunded:
            row.refunded = True
        meta = payment.gateway_metadata if isinstance(payment.gateway_metadata, dict) else {}
        if payment.status in (PaymentStatus.retained, PaymentStatus.released) and meta.get("in_mediation"):
            row.in_mediation = True

    for review in (
        db.query(BookingReview)
        .filter(BookingReview.booking_id.in_(ids), BookingReview.author_user_id.isnot(None))
        .all()
    ):
        # Las reacciones durante el show (con emoji o antes de que termine) no son la calificación de cierre.
        written_at = review.created_at
        if written_at is not None and written_at.tzinfo is None:
            written_at = written_at.replace(tzinfo=timezone.utc)
        counts = review.is_final or (
            review.emoji is None and is_event_finished(by_id[review.booking_id], now=written_at)
        )
        if not counts:
            continue
        row = facts[review.booking_id]
        row.has_final_review = True
        if (review.rating or 0) >= CONFORMING_MIN_RATING:
            row.client_conforming = True

    for (booking_id,) in (
        db.query(ContractorRecommendation.booking_id)
        .filter(ContractorRecommendation.booking_id.in_(ids))
        .all()
    ):
        facts[booking_id].has_musician_rating = True

    client_user_ids = dict(
        db.query(ContractorProfile.id, ContractorProfile.user_id)
        .filter(ContractorProfile.id.in_({b.contractor_id for b in bookings if b.contractor_id}))
        .all()
    )
    for complaint in db.query(BookingComplaint).filter(BookingComplaint.booking_id.in_(ids)).all():
        row = facts[complaint.booking_id]
        row.complaint_status = complaint.status.value if complaint.status else None
        row.complaint_refund_status = complaint.refund_status
        row.complaint_by_client = (
            client_user_ids.get(by_id[complaint.booking_id].contractor_id) == complaint.opened_by_user_id
        )
    return facts


def attach_booking_facts(db: Session, bookings: list[Booking]) -> None:
    """Deja los datos listos en cada reserva para listar sin repetir consultas."""
    facts = load_booking_facts(db, bookings)
    for booking in bookings:
        booking.__dict__["_facts"] = facts[booking.id]


def booking_facts(booking: Booking) -> BookingFacts:
    cached = getattr(booking, "__dict__", {}).get("_facts")
    if cached is not None:
        return cached
    try:
        session = object_session(booking)
    except Exception:  # noqa: BLE001 - objetos que no son del ORM
        session = None
    if session is None or getattr(booking, "id", None) is None:
        return BookingFacts()
    return load_booking_facts(session, [booking])[booking.id]


def can_client_claim(booking: Booking) -> bool:
    facts = booking_facts(booking)
    if facts.complaint_status is not None and (
        facts.complaint_by_client or facts.complaint_status == "settled"
    ):
        return False
    return facts.released <= 0 and is_claim_window_open(booking)


def _has_open_complaint(facts: BookingFacts) -> bool:
    return facts.complaint_status is not None and facts.complaint_status != "settled"


def is_musician_payout_due(booking: Booking, *, now: datetime | None = None) -> bool:
    """Si el dinero retenido de un show ya realizado se puede pagar al músico.

    Se paga cuando venció el plazo de reclamo del cliente o cuando el cliente calificó conforme.
    El reclamo abierto se revisa aparte (settlement).
    """
    if not is_event_finished(booking, now=now):
        return False
    if _peru_now(now) >= claim_deadline(booking):
        return True
    return booking_facts(booking).client_conforming


def assert_musician_payout_due(booking: Booking) -> None:
    """Bloquea liquidar un show dentro del plazo de reclamo. Un reclamo del cliente ya presentado sí se liquida."""
    if booking.status == BookingStatus.cancelled:
        return
    facts = booking_facts(booking)
    if facts.complaint_status is not None and facts.complaint_by_client:
        return
    if is_musician_payout_due(booking):
        return
    raise HTTPException(
        400,
        "Todavía no se puede pagar al músico: el cliente puede reclamar hasta el "
        f"{format_peru_deadline(claim_deadline(booking))}. Se habilita antes si el cliente califica conforme.",
    )


def booking_money_state(booking: Booking) -> str | None:
    """Dónde está el dinero de la reserva, dicho tal cual es. None = no hay dinero en Chivapp."""
    facts = booking_facts(booking)
    if facts.retained <= 0 and facts.released <= 0:
        return "refunded" if facts.refunded else None

    if facts.in_mediation:
        return "in_review"
    if booking.status == BookingStatus.cancelled:
        from app.services.cancellation_policy import REFUND_UNRESOLVED

        if booking.cancellation_refund_status in REFUND_UNRESOLVED:
            return "refund_pending"
        return "payout_pending" if facts.retained > 0 else "paid_to_artist"
    if facts.retained <= 0:
        refund_in_transit = facts.complaint_status == "settled" and facts.complaint_refund_status not in (
            None,
            "none",
            "completed",
        )
        return "refund_pending" if refund_in_transit else "paid_to_artist"
    if _has_open_complaint(facts) or facts.complaint_refund_status == "needs_attention":
        return "in_review"
    if facts.complaint_status == "settled":
        return "payout_pending"
    if is_event_finished(booking):
        return "payout_pending" if is_musician_payout_due(booking) else "claim_window"
    return "protected"


# --- «Por atender»: un solo cálculo para el resumen, las listas y las operaciones ---

_CONFIRMED_OPEN = {
    BookingStatus.payment_retained,
    BookingStatus.change_pending,
    BookingStatus.in_progress,
    BookingStatus.payment_released,
}


def needs_client_action(booking: Booking) -> bool:
    status = booking.status
    if status == BookingStatus.requested:
        return False
    if status in {BookingStatus.accepted, BookingStatus.contract_pending, BookingStatus.contract_signed}:
        return is_pre_event(booking)
    facts = booking_facts(booking)
    if facts.complaint_refund_status == "awaiting_validation":
        return True
    if status == BookingStatus.cancelled or _has_open_complaint(facts):
        return False
    if status == BookingStatus.change_pending and booking.change_requested_by == "musician":
        return True
    if status == BookingStatus.completed:
        # El músico ya cerró: al cliente le queda calificar o reclamar mientras dure el plazo.
        return not facts.has_final_review and is_claim_window_open(booking)
    return is_event_finished(booking) and not facts.has_final_review


def needs_musician_action(booking: Booking) -> bool:
    status = booking.status
    if status == BookingStatus.requested:
        return is_pre_event(booking)
    if status == BookingStatus.cancelled:
        return False
    facts = booking_facts(booking)
    if facts.complaint_status == "open":
        return True
    if _has_open_complaint(facts):
        return False
    if status not in _CONFIRMED_OPEN:
        return False
    if status == BookingStatus.change_pending and booking.change_requested_by != "musician":
        return True
    return is_event_finished(booking) and not facts.has_musician_rating


def booking_sort_key(booking: Booking, attention: bool) -> tuple:
    """Orden de las listas: por atender, próximas (la más cercana primero), pasadas y canceladas."""
    start = booking_event_datetime(booking).timestamp()
    if attention:
        return (0, start, str(booking.id))
    if booking.status == BookingStatus.cancelled:
        return (3, -start, str(booking.id))
    if booking.status == BookingStatus.completed or is_event_finished(booking):
        return (2, -start, str(booking.id))
    return (1, start, str(booking.id))


def assert_event_started(
    booking: Booking,
    *,
    tolerance_minutes: int = 0,
    detail: str = "Esta acción solo está disponible cuando inicia la fecha y hora del evento.",
) -> None:
    if not is_event_started(booking, tolerance_minutes=tolerance_minutes):
        raise HTTPException(status_code=400, detail=detail)


def assert_event_finished(
    booking: Booking,
    *,
    detail: str = "Esta acción solo está disponible cuando haya finalizado el evento.",
) -> None:
    if not is_event_finished(booking):
        raise HTTPException(status_code=400, detail=detail)


def is_pre_event(booking: Booking, *, now: datetime | None = None) -> bool:
    return not is_event_started(booking, now=now)


def retained_paid_total(db: Session, booking_id) -> Decimal:
    payments = (
        db.query(Payment)
        .filter(
            Payment.booking_id == booking_id,
            Payment.status.in_([PaymentStatus.retained, PaymentStatus.released]),
        )
        .all()
    )
    total = Decimal("0")
    for payment in payments:
        total += Decimal(str(payment.amount))
    return total


# --- Propuesta de nueva fecha (reprogramación) ---

DATE_PROPOSAL_HOURS = 48


def date_proposal_expires_at(booking: Booking) -> datetime | None:
    """Hasta cuándo se puede responder: 48 h, o la hora del show vigente o del propuesto si llega antes."""
    if booking.status != BookingStatus.change_pending or getattr(booking, "pending_event_date", None) is None:
        return None
    requested = booking.change_requested_at or datetime.utcnow()
    if requested.tzinfo is None:
        requested = requested.replace(tzinfo=timezone.utc)
    return min(
        requested + timedelta(hours=DATE_PROPOSAL_HOURS),
        booking_event_datetime(booking).astimezone(timezone.utc),
        combine_peru_datetime(booking.pending_event_date, booking.pending_start_time).astimezone(timezone.utc),
    )


def is_date_proposal_expired(booking: Booking) -> bool:
    limit = date_proposal_expires_at(booking)
    return limit is not None and datetime.now(timezone.utc) >= limit


def _close_date_proposal(booking: Booking, outcome: str) -> None:
    """Pasa la propuesta abierta al historial. outcome: accepted | rejected | withdrawn | expired | cancelled."""

    def _utc(value: datetime) -> str:
        return (value if value.tzinfo else value.replace(tzinfo=timezone.utc)).isoformat()

    def _iso(value) -> str | None:
        return value.isoformat() if value is not None else None

    now = datetime.utcnow()
    booking.date_changes = [
        *(booking.date_changes or []),
        {
            "requested_by": booking.change_requested_by,
            "requested_at": _utc(booking.change_requested_at or now),
            "decided_at": _utc(now),
            "outcome": outcome,
            "notes": booking.pending_change_notes,
            "from_date": _iso(booking.event_date),
            "from_start": _iso(booking.start_time),
            "from_end": _iso(booking.end_time),
            "to_date": _iso(booking.pending_event_date),
            "to_start": _iso(booking.pending_start_time),
            "to_end": _iso(booking.pending_end_time),
        },
    ]


def clear_pending_changes(booking: Booking, *, outcome: str = "expired") -> None:
    if getattr(booking, "pending_event_date", None) is not None:
        _close_date_proposal(booking, outcome)
    booking.pending_event_date = None
    booking.pending_start_time = None
    booking.pending_end_time = None
    booking.pending_location_address = None
    booking.pending_location_city = None
    booking.pending_location_reference = None
    booking.pending_event_description = None
    booking.pending_change_notes = None
    booking.pending_price_agreed = None
    booking.change_requested_by = None
    booking.change_requested_at = None


def apply_pending_changes(booking: Booking) -> None:
    if getattr(booking, "pending_event_date", None) is not None:
        _close_date_proposal(booking, "accepted")
        if booking.original_event_date is None:
            booking.original_event_date = booking.event_date
            booking.original_start_time = booking.start_time
            booking.original_end_time = booking.end_time
        booking.event_date = booking.pending_event_date
        booking.start_time = booking.pending_start_time
        booking.end_time = booking.pending_end_time
        booking.pending_event_date = None
    if booking.pending_location_address:
        booking.location_address = booking.pending_location_address
    if booking.pending_location_city is not None:
        booking.location_city = booking.pending_location_city
    if booking.pending_location_reference is not None:
        booking.location_reference = booking.pending_location_reference
    if booking.pending_event_description is not None:
        booking.event_description = booking.pending_event_description
    price_changed = booking.pending_price_agreed is not None
    if booking.pending_price_agreed is not None:
        booking.price_agreed = booking.pending_price_agreed
    clear_pending_changes(booking)
    if price_changed:
        from app.services.platform_payment import sync_booking_platform_fee

        # Keep existing percent snapshot; only recompute absolute fee.
        sync_booking_platform_fee(None, booking, use_current_settings=False)


def apply_commitment_fields(
    booking: Booking,
    db: Session | None = None,
    *,
    location_address: str | None = None,
    location_city: str | None = None,
    location_reference: str | None = None,
    event_description: str | None = None,
    price_agreed: Decimal | None = None,
) -> None:
    """Aplica campos del compromiso de inmediato (sin flujo de validación)."""
    if location_address is not None:
        booking.location_address = location_address
    if location_city is not None:
        booking.location_city = location_city
    if location_reference is not None:
        booking.location_reference = location_reference
    if event_description is not None:
        booking.event_description = event_description
    price_changed = price_agreed is not None
    if price_agreed is not None:
        booking.price_agreed = price_agreed
    if price_changed:
        from app.services.platform_payment import sync_booking_platform_fee

        sync_booking_platform_fee(
            db,
            booking,
            use_current_settings=db is not None,
        )


QUOTE_EXPIRATION_HOURS = 48
# Mientras no haya pago la cotización sigue venciendo, aunque el cliente ya haya aceptado el acuerdo.
QUOTE_STAGE_STATUSES = {
    BookingStatus.accepted,
    BookingStatus.contract_pending,
    BookingStatus.contract_signed,
}


def _quote_reference_utc(booking: Booking) -> datetime | None:
    ref_dt = booking.quoted_at or booking.updated_at or booking.created_at
    if ref_dt is None:
        return None
    if ref_dt.tzinfo is not None:
        return ref_dt.astimezone(timezone.utc).replace(tzinfo=None)
    return ref_dt


def quote_expires_at(booking: Booking) -> datetime | None:
    """«Válida hasta»: 48 h desde la cotización, o la hora del show si llega antes."""
    if booking.status not in QUOTE_STAGE_STATUSES:
        return None
    ref_dt = _quote_reference_utc(booking)
    if ref_dt is None:
        return None
    limit = (ref_dt + timedelta(hours=QUOTE_EXPIRATION_HOURS)).replace(tzinfo=timezone.utc)
    if booking.event_date is None or booking.start_time is None:
        return limit
    return min(limit, booking_event_datetime(booking).astimezone(timezone.utc))


def can_requote(booking: Booking) -> bool:
    """Una cotización que venció sola se puede volver a cotizar mientras el show no haya llegado."""
    return (
        booking.status == BookingStatus.cancelled
        and booking.cancelled_by == "system"
        and is_pre_event(booking)
    )


def is_quote_stage_expired(
    booking: Booking,
    *,
    now_utc: datetime | None = None,
    hours: int = QUOTE_EXPIRATION_HOURS,
) -> bool:
    if booking.status not in QUOTE_STAGE_STATUSES:
        return False
    ref_dt = _quote_reference_utc(booking)
    if ref_dt is None:
        return False
    current_utc = now_utc or datetime.utcnow()
    if current_utc.tzinfo is not None:
        current_utc = current_utc.astimezone(timezone.utc).replace(tzinfo=None)
    if current_utc >= (ref_dt + timedelta(hours=hours)):
        return True
    # También vence al llegar la hora del show, igual que la fecha «Válida hasta» que ven ambos.
    limit = quote_expires_at(booking)
    return limit is not None and current_utc >= limit.replace(tzinfo=None)


def clear_quote_expiration(booking: Booking) -> None:
    """Deja sin efecto la cancelación automática para volver a cotizar la misma reserva."""
    booking.cancelled_by = None
    booking.cancelled_at = None
    booking.rejection_reason = None
    booking.cancellation_refund_percent = None
    booking.cancellation_refund_amount = None
    booking.cancellation_refund_status = None


def expire_stale_quote_bookings(
    db: Session,
    bookings: list[Booking],
    *,
    commit: bool = True,
) -> list[Booking]:
    """Cancela automáticamente las reservas que llevan más de 48h en etapa de Cotización y acuerdo.

    De paso cierra las propuestas de nueva fecha sin respuesta: todas las lecturas de reservas pasan por aquí.
    Devuelve solo las cotizaciones vencidas.
    """
    from app.models.booking_link import BookingLink, BookingLinkStatus
    from app.services.booking_reschedule import expire_date_proposals
    from app.services.payment_guard import charge_in_progress

    expire_date_proposals(db, bookings, commit=commit)

    candidates = [b for b in bookings if is_quote_stage_expired(b)]
    if not candidates:
        return []

    candidate_ids = [b.id for b in candidates]
    # Se bloquean las filas y se relee su estado: dos pantallas abiertas a la vez no deben
    # vencer (ni avisar) dos veces, ni pisar un pago o una nueva cotización recién guardada.
    current = {
        row[0]: (row[1], row[2])
        for row in db.query(Booking.id, Booking.status, Booking.quoted_at)
        .filter(Booking.id.in_(candidate_ids))
        .order_by(Booking.id)
        .with_for_update()
        .all()
    }
    already_expired: list[Booking] = []
    still_stale: list[Booking] = []
    for b in candidates:
        fresh = current.get(b.id)
        if fresh is None or fresh == (b.status, b.quoted_at):
            still_stale.append(b)
            continue
        db.refresh(b)
        if b.status == BookingStatus.cancelled and b.cancelled_by == "system":
            already_expired.append(b)
    candidates = still_stale
    paid_booking_ids = {
        row[0]
        for row in db.query(Payment.booking_id)
        .filter(
            Payment.booking_id.in_(candidate_ids),
            Payment.payment_type.is_distinct_from("refund"),
            Payment.status.in_([PaymentStatus.retained, PaymentStatus.released]),
        )
        .all()
    }

    expired: list[Booking] = []
    for booking in candidates:
        if booking.id in paid_booking_ids or charge_in_progress(db, booking):
            continue
        booking.status = BookingStatus.cancelled
        booking.cancelled_by = "system"
        booking.rejection_reason = (
            "Cancelada automáticamente: la cotización venció sin que se confirmara."
        )
        booking.cancellation_refund_percent = 0
        booking.cancellation_refund_amount = Decimal("0.00")
        booking.cancellation_refund_status = "not_applicable"
        expired.append(booking)

    if expired:
        expired_ids = [b.id for b in expired]
        for bl in (
            db.query(BookingLink)
            .filter(BookingLink.booking_id.in_(expired_ids))
            .all()
        ):
            if bl.status != BookingLinkStatus.completed:
                bl.status = BookingLinkStatus.expired
        from app.services.booking_notifications import notify_quote_expired

        for b in expired:
            notify_quote_expired(db, b)
        if commit:
            db.commit()
            for b in expired:
                db.refresh(b)

    return [*expired, *already_expired]


def expire_stale_booking_links(
    db: Session,
    links: list,
    *,
    commit: bool = True,
) -> list:
    """Persiste status=expired en links activos cuyo expires_at ya pasó o cuya reserva fue cancelada."""
    from app.models.booking_link import BookingLinkStatus

    if not links:
        return []

    now = datetime.utcnow()
    linked_booking_ids = [bl.booking_id for bl in links if bl.booking_id is not None]
    cancelled_booking_ids: set = set()
    if linked_booking_ids:
        cancelled_booking_ids = {
            row[0]
            for row in db.query(Booking.id)
            .filter(
                Booking.id.in_(linked_booking_ids),
                Booking.status == BookingStatus.cancelled,
            )
            .all()
        }

    changed: list = []
    for bl in links:
        if bl.status == BookingLinkStatus.expired:
            continue
        is_time_expired = (
            bl.status == BookingLinkStatus.active
            and bl.expires_at is not None
            and bl.expires_at < now
        )
        is_cancelled_booking = bl.booking_id in cancelled_booking_ids
        if is_time_expired or is_cancelled_booking:
            bl.status = BookingLinkStatus.expired
            changed.append(bl)

    if changed and commit:
        db.commit()
        for bl in changed:
            db.refresh(bl)

    return changed
