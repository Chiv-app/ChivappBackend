from decimal import Decimal
from types import SimpleNamespace

from app.models.booking import BookingStatus
from app.services.platform_payment import (
    compute_contractor_payable_total,
    compute_platform_fee_amount,
    contractor_payable_total,
    gateway_fee_estimated,
    musician_portion_of_paid,
    platform_commission_amount,
    platform_service_amount,
    sync_booking_platform_fee,
)


def _fake_booking(
    *,
    price: str = "500.00",
    fee_percent: str = "2.00",
    promo: bool = False,
    status: BookingStatus = BookingStatus.accepted,
):
    return SimpleNamespace(
        id=None,
        contractor_id=None,
        price_agreed=Decimal(price),
        platform_fee_percent=Decimal(fee_percent),
        platform_fee_amount=None,
        first_booking_promo_applied=promo,
        status=status,
    )


def test_first_booking_promo_charges_exact_musician_price():
    booking = _fake_booking(price="500.00", fee_percent="0.00", promo=True)
    sync_booking_platform_fee(None, booking, use_current_settings=False)

    assert booking.platform_fee_percent == Decimal("0.00")
    assert booking.platform_fee_amount == Decimal("0.00")
    assert contractor_payable_total(booking) == Decimal("500.00")
    assert platform_commission_amount(booking) == Decimal("0.00")
    assert gateway_fee_estimated(booking) == Decimal("0.00")
    assert platform_service_amount(booking) == Decimal("0.00")
    assert musician_portion_of_paid(booking, Decimal("500.00")) == Decimal("500.00")


def test_second_booking_without_promo_charges_commission_and_gateway():
    booking = _fake_booking(price="500.00", fee_percent="2.00", promo=False)
    sync_booking_platform_fee(None, booking, use_current_settings=False)

    expected_total = compute_contractor_payable_total(Decimal("500.00"), Decimal("2.00"))
    expected_fee = compute_platform_fee_amount(Decimal("500.00"), Decimal("2.00"))

    assert expected_total > Decimal("500.00")
    assert expected_fee > Decimal("0.00")
    assert booking.platform_fee_amount == expected_fee
    assert contractor_payable_total(booking) == expected_total
    assert platform_commission_amount(booking) == Decimal("10.00")
    assert gateway_fee_estimated(booking) > Decimal("0.00")
