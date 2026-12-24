"""Reglas únicas para saber si una reserva tiene un cobro en curso y si su dueño aún puede cambiar.

Mientras haya un cobro en curso no se cobra otra vez, no se cambia la forma de pago y la reserva no pasa a
otra persona.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy.orm import Session

from app.models.booking import Booking
from app.models.payment import Payment, PaymentStatus
from app.models.user import User

logger = logging.getLogger(__name__)

IN_FLIGHT_DIRECT_TTL_MINUTES = 10
# Mercado Pago puede tardar un poco en mostrar un cobro recién hecho en su buscador.
UNCERTAIN_CHARGE_MIN_WAIT = timedelta(minutes=2)
# Tiempo razonable para terminar de pagar en la web de Mercado Pago.
CHECKOUT_PRO_TTL = timedelta(minutes=30)

PLACEHOLDER_EMAIL_DOMAINS = ("@guest.local", "@guest.chivapp.local", "@walkin.chivapp.local")

CHARGE_IN_PROGRESS_MESSAGE = (
    "Hay un pago en proceso para esta reserva. Espera unos minutos a que se confirme e inténtalo de nuevo."
)


def _meta(payment: Payment) -> dict:
    return payment.gateway_metadata if isinstance(payment.gateway_metadata, dict) else {}


def _naive_utc(value: datetime | None) -> datetime | None:
    if value is not None and value.tzinfo is not None:
        return value.astimezone(timezone.utc).replace(tzinfo=None)
    return value


def _meta_time(payment: Payment, key: str) -> datetime | None:
    try:
        return _naive_utc(datetime.fromisoformat(str(_meta(payment)[key])))
    except (KeyError, ValueError):
        return None


def is_live_in_flight_direct(payment: Payment) -> bool:
    """Un cobro directo sin respuesta de Mercado Pago deja de bloquear la reserva a los 10 minutos.

    Si la instancia cae entre guardar la fila y recibir la respuesta no llega ningún webhook; sin
    vencimiento la reserva quedaría bloqueada para siempre. Si el pago sí llegó a aprobarse, el webhook
    lo concilia después (y un duplicado queda marcado para reembolso manual).
    """
    if not _meta(payment).get("in_flight_direct"):
        return False
    # La fila puede ser de un intento anterior reutilizado: cuenta la hora de este cobro, no la de la fila.
    started = _meta_time(payment, "in_flight_at") or _naive_utc(payment.created_at)
    if started is None:
        return True
    return datetime.utcnow() - started < timedelta(minutes=IN_FLIGHT_DIRECT_TTL_MINUTES)


def is_uncertain_charge(payment: Payment) -> bool:
    """Se perdió la respuesta de Mercado Pago: no se sabe si llegó a cobrar."""
    return (
        payment.status == PaymentStatus.initiated
        and payment.gateway_payment_id is None
        and bool(_meta(payment).get("charge_uncertain"))
    )


def _charge_rows(db: Session, booking: Booking) -> list[Payment]:
    return (
        db.query(Payment)
        .filter(Payment.booking_id == booking.id, Payment.payment_type.is_distinct_from("refund"))
        .all()
    )


def settle_uncertain_charge(db: Session, booking: Booking) -> bool:
    """Pregunta a Mercado Pago por un cobro sin respuesta. Devuelve True si todavía no se sabe.

    Hace commit: quien tenga la reserva bloqueada debe volver a bloquearla después.
    """
    from app.services import mercadopago_service

    if not any(is_uncertain_charge(row) for row in _charge_rows(db, booking)):
        return False
    try:
        mercadopago_service.reconcile_booking_payments(db, booking)
    except Exception as exc:  # noqa: BLE001 - sin respuesta de Mercado Pago el cobro sigue en duda
        db.rollback()
        logger.warning("No se pudo verificar el cobro en duda de la reserva %s: %s", booking.id, exc)
        return True
    still_unknown = False
    # Con la reserva bloqueada ningún aviso de Mercado Pago puede confirmar el cobro mientras se descarta.
    db.query(Booking.id).filter(Booking.id == booking.id).with_for_update().first()
    for row in _charge_rows(db, booking):
        db.refresh(row)
        if not is_uncertain_charge(row):
            continue
        since = _meta_time(row, "network_error_at")
        if since is not None and datetime.utcnow() - since < UNCERTAIN_CHARGE_MIN_WAIT:
            still_unknown = True
            continue
        row.status = PaymentStatus.rejected
        row.rejection_reason = "not_charged"
        row.gateway_metadata = {**_meta(row), "charge_uncertain": False}
    db.commit()
    return still_unknown


def charge_in_progress(db: Session, booking: Booking) -> bool:
    """Hay dinero cobrado o un cobro que podría aprobarse en cualquier momento."""
    for row in _charge_rows(db, booking):
        if row.status in (PaymentStatus.retained, PaymentStatus.released):
            return True
        if row.status != PaymentStatus.initiated or _meta(row).get("needs_refund"):
            continue
        if row.gateway_payment_id or is_live_in_flight_direct(row) or is_uncertain_charge(row):
            return True
        opened = _naive_utc(row.updated_at or row.created_at)
        if row.gateway_preference_id and opened and datetime.utcnow() - opened < CHECKOUT_PRO_TTL:
            return True
    return False


def is_placeholder_email(email: str | None) -> bool:
    value = (email or "").strip().lower()
    return not value or value.endswith(PLACEHOLDER_EMAIL_DOMAINS)


def owner_can_be_replaced(db: Session, booking: Booking, owner: User | None) -> bool:
    """La reserva aún no es de nadie en concreto: el cliente es un dato que escribió el músico.

    Quien se registró, aceptó los términos o empezó a pagar es dueño de su reserva, aunque todavía no
    tenga contraseña ni correo confirmado.
    """
    if owner is None or is_placeholder_email(owner.email):
        return True
    return (
        owner.password_hash is None
        and owner.email_verified_at is None
        and not owner.is_verified
        and owner.terms_accepted_at is None
        and not charge_in_progress(db, booking)
    )
