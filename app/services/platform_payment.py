from __future__ import annotations

import time
from decimal import Decimal, ROUND_HALF_UP
from typing import Any

from sqlalchemy import and_, exists, func, or_
from sqlalchemy.orm import Session

from app.models.booking import Booking, BookingStatus
from app.models.platform_payment import PlatformPaymentSettings

# WP-12 (BE-23): Caché en memoria de corta duración para el porcentaje de comisión de plataforma.
_PLATFORM_FEE_CACHE: dict[str, tuple[Decimal, float]] = {}
_PLATFORM_FEE_TTL_SECONDS = 60.0


def invalidate_platform_payment_cache() -> None:
    _PLATFORM_FEE_CACHE.clear()


def get_cached_platform_fee_percent(db: Session) -> Decimal:
    now = time.monotonic()
    cached = _PLATFORM_FEE_CACHE.get("percent")
    if cached and cached[1] > now:
        return cached[0]
    settings_row = get_or_create_platform_payment_settings(db)
    pct = Decimal(str(settings_row.platform_fee_percent or 0))
    _PLATFORM_FEE_CACHE["percent"] = (pct, now + _PLATFORM_FEE_TTL_SECONDS)
    return pct


def get_or_create_platform_payment_settings(db: Session) -> PlatformPaymentSettings:
    row = db.query(PlatformPaymentSettings).first()
    if row:
        if row.phone_number is None:
            row.phone_number = ""
        if row.phone_label is None:
            row.phone_label = "Yape / Plin"
        if row.platform_fee_percent is None:
            row.platform_fee_percent = Decimal("2")
        _PLATFORM_FEE_CACHE["percent"] = (
            Decimal(str(row.platform_fee_percent)),
            time.monotonic() + _PLATFORM_FEE_TTL_SECONDS,
        )
        return row
    row = PlatformPaymentSettings(
        phone_number="",
        phone_label="Yape / Plin",
        account_name="Chivapp",
        instructions="Realiza el pago a la cuenta de la plataforma y sube el comprobante.",
        platform_fee_percent=Decimal("2"),
    )
    db.add(row)
    db.flush()
    _PLATFORM_FEE_CACHE["percent"] = (
        Decimal("2"),
        time.monotonic() + _PLATFORM_FEE_TTL_SECONDS,
    )
    return row


def is_contractor_eligible_for_first_booking_promo(
    db: Session,
    *,
    contractor_id: Any | None = None,
    email: str | None = None,
    exclude_booking_id: Any | None = None,
) -> bool:
    """Devuelve True si el contratista aún no consumió su 1ra contrata sin comisión.

    Reglas:
    - Cotizaciones pendientes (requested, quoted), rechazadas, expiradas o contratas
      directas externas (sin pago en plataforma) NO consumen el beneficio.
    - Si un músico canceló la primera reserva (cancelled_by == 'musician'), el contratista
      conserva el beneficio.
    - Un invitado en /pay/[token] cuyo correo aún no tiene cuenta es elegible.
    """
    from app.models.contractor_profile import ContractorProfile
    from app.models.payment import Payment, PaymentStatus
    from app.models.user import User

    resolved_contractor_id = contractor_id
    if resolved_contractor_id is None and email:
        normalized = email.strip().lower()
        if not normalized:
            return True
        user_row = db.query(User.id).filter(func.lower(User.email) == normalized).first()
        if not user_row:
            return True
        profile_row = (
            db.query(ContractorProfile.id)
            .filter(ContractorProfile.user_id == user_row[0])
            .first()
        )
        if not profile_row:
            return True
        resolved_contractor_id = profile_row[0]

    if resolved_contractor_id is None:
        return False

    has_paid_payment = exists().where(
        and_(
            Payment.booking_id == Booking.id,
            Payment.status.in_((PaymentStatus.retained, PaymentStatus.released)),
        )
    )
    is_platform_booking = or_(
        Booking.payment_mode != "direct",
        Booking.first_booking_promo_applied.is_(True),
        has_paid_payment,
    )
    consumed_statuses = (
        BookingStatus.payment_retained,
        BookingStatus.change_pending,
        BookingStatus.in_progress,
        BookingStatus.payment_released,
        BookingStatus.completed,
    )
    not_musician_cancelled = ~(
        and_(
            Booking.status == BookingStatus.cancelled,
            Booking.cancelled_by == "musician",
        )
    )

    query = db.query(Booking.id).filter(
        Booking.contractor_id == resolved_contractor_id,
        is_platform_booking,
        or_(
            Booking.status.in_(consumed_statuses),
            and_(has_paid_payment, not_musician_cancelled),
        ),
    )
    if exclude_booking_id is not None:
        query = query.filter(Booking.id != exclude_booking_id)

    return query.first() is None


def compute_platform_fee_amount(price: Decimal, percent: Decimal) -> Decimal:
    if price <= 0 or percent < 0:
        return Decimal("0.00")
    total = compute_contractor_payable_total(price, percent)
    return total - Decimal(str(price))


def sync_booking_platform_fee(
    db: Session | None,
    booking: Booking,
    *,
    use_current_settings: bool = True,
) -> None:
    """Keep booking fee snapshot in sync with price_agreed.

    When use_current_settings is True, check 1st-booking 0% promo eligibility and
    otherwise refresh percent from admin settings (new quotes / price writes).
    Otherwise keep the stored promo/percent snapshot and only recompute the amount.
    """
    if getattr(booking, "payment_mode", "platform") == "direct":
        booking.first_booking_promo_applied = False
        booking.platform_fee_percent = Decimal("0.00")
        booking.platform_fee_amount = (
            Decimal("0.00") if booking.price_agreed is not None else None
        )
        return

    if use_current_settings and db is not None and booking.contractor_id is not None:
        eligible = is_contractor_eligible_for_first_booking_promo(
            db,
            contractor_id=booking.contractor_id,
            exclude_booking_id=booking.id,
        )
        if eligible:
            booking.first_booking_promo_applied = True
            booking.platform_fee_percent = Decimal("0.00")
            booking.platform_fee_amount = (
                Decimal("0.00") if booking.price_agreed is not None else None
            )
            return
        booking.first_booking_promo_applied = False

    if getattr(booking, "first_booking_promo_applied", False):
        booking.platform_fee_percent = Decimal("0.00")
        booking.platform_fee_amount = (
            Decimal("0.00") if booking.price_agreed is not None else None
        )
        return

    if use_current_settings or booking.platform_fee_percent is None:
        if db is None:
            if booking.platform_fee_percent is None:
                booking.platform_fee_percent = Decimal("0")
        else:
            platform_settings = get_or_create_platform_payment_settings(db)
            booking.platform_fee_percent = Decimal(
                str(platform_settings.platform_fee_percent or 0)
            )

    percent = Decimal(str(booking.platform_fee_percent or 0))
    if booking.price_agreed is None:
        booking.platform_fee_amount = None
        return

    price = Decimal(str(booking.price_agreed))
    booking.platform_fee_amount = compute_platform_fee_amount(price, percent)


def compute_contractor_payable_total(
    price: Decimal,
    fee_percent: Decimal,
    *,
    gateway_fee_rate: Decimal | None = None,
    gateway_fixed_fee: Decimal | None = None,
) -> Decimal:
    from app.core.config import settings

    M = Decimal(str(price))
    g_percent = Decimal(str(fee_percent))
    g = g_percent / Decimal("100")

    # Mercado Pago variables (Peru) from central settings
    F = gateway_fixed_fee if gateway_fixed_fee is not None else Decimal(str(settings.GATEWAY_FIXED_FEE_PEN))
    p = gateway_fee_rate if gateway_fee_rate is not None else Decimal(str(settings.GATEWAY_FEE_RATE))

    c_unico = (M * (Decimal("1") + g) + F) / (Decimal("1") - p)
    return c_unico.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def compute_platform_commission_amount(price: Decimal, fee_percent: Decimal) -> Decimal:
    """Comisión pura de servicio de Chivapp (p. ej. 2 % de la tarifa del artista)."""
    if price <= 0 or fee_percent < 0:
        return Decimal("0.00")
    M = Decimal(str(price))
    g = Decimal(str(fee_percent)) / Decimal("100")
    return (M * g).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def compute_gateway_fee_estimated(price: Decimal, fee_percent: Decimal) -> Decimal:
    """Costo estimado de pasarela (total a pagar - tarifa - comisión de servicio)."""
    if price <= 0:
        return Decimal("0.00")
    total = compute_contractor_payable_total(price, fee_percent)
    commission = compute_platform_commission_amount(price, fee_percent)
    return max(total - Decimal(str(price)) - commission, Decimal("0.00")).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP
    )


def platform_commission_amount(booking: Booking) -> Decimal | None:
    if booking.price_agreed is None:
        return None
    if getattr(booking, "first_booking_promo_applied", False):
        return Decimal("0.00")
    return compute_platform_commission_amount(
        Decimal(str(booking.price_agreed)),
        Decimal(str(booking.platform_fee_percent or 0)),
    )


def gateway_fee_estimated(booking: Booking) -> Decimal | None:
    if booking.price_agreed is None:
        return None
    if getattr(booking, "first_booking_promo_applied", False):
        return Decimal("0.00")
    return compute_gateway_fee_estimated(
        Decimal(str(booking.price_agreed)),
        Decimal(str(booking.platform_fee_percent or 0)),
    )

def contractor_payable_total(booking: Booking) -> Decimal | None:
    if booking.price_agreed is None:
        return None
    if getattr(booking, "first_booking_promo_applied", False):
        return Decimal(str(booking.price_agreed)).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )
    return compute_contractor_payable_total(
        Decimal(str(booking.price_agreed)), 
        Decimal(str(booking.platform_fee_percent or 0))
    )


def platform_service_amount(booking: Booking) -> Decimal | None:
    """Parte de lo que paga el contratista que NO es tarifa del músico.

    Es la comisión de la plataforma más el costo de la pasarela (total a pagar
    menos la tarifa). Nunca se reembolsa, ni siquiera al cancelar.
    """
    total_payable = contractor_payable_total(booking)
    if total_payable is None or booking.price_agreed is None:
        return None
    price = Decimal(str(booking.price_agreed))
    return max(total_payable - price, Decimal("0.00"))


def musician_portion_of_paid(booking: Booking, paid_total: Decimal) -> Decimal:
    """Share of contractor payments that belongs to the musician.

    Reserva vigente o completada: proporción de la tarifa sobre el total pagado.
    Reserva cancelada: el reembolso solo sale de la tarifa del músico, así que de lo
    que sigue retenido primero se aparta la comisión + pasarela (que se queda la
    plataforma) y el resto es del músico, con tope en su tarifa.
    """
    price = Decimal(str(booking.price_agreed or 0))
    total_payable = contractor_payable_total(booking)

    if not total_payable or total_payable <= 0:
        return paid_total

    if getattr(booking, "status", None) == BookingStatus.cancelled:
        service = max(total_payable - price, Decimal("0"))
        portion = min(max(paid_total - service, Decimal("0")), price)
        return portion.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    return (paid_total * price / total_payable).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP
    )
