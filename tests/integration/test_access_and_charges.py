"""Acceso a reservas y cobros: nadie entra a una reserva ajena y nadie paga dos veces."""

import uuid
from datetime import datetime, time, timedelta
from decimal import Decimal

import httpx
import pytest

from app.core.config import settings
from app.core.jwt import create_signed_state
from app.models.booking import Booking, BookingStatus
from app.models.booking_link import BookingLink
from app.models.contractor_profile import ContractorProfile
from app.models.ledger_entry import LedgerEntry
from app.models.payment import Payment, PaymentStatus
from app.models.profile_status import ProfileStatus
from app.models.user import User, UserRole
from app.services import mercadopago_service
from app.services.platform_payment import contractor_payable_total

from tests.conftest import TestingSessionLocal
from tests.integration.test_booking_flow_dec23 import World

pytestmark = pytest.mark.db
PASSWORD = "Chivapp-segura-9"


@pytest.fixture
def world(db_session, client):
    return World(db_session, client)


def _guest(world, *, accepted_terms=True, **extra):
    """Cliente que cotizó sin contraseña y todavía no confirmó su correo."""
    user = User(
        email=f"guest_{uuid.uuid4().hex[:8]}@test.com", fullname="Ana Invitada", role=UserRole.contractor,
        is_active=True, is_verified=False, terms_accepted_at=datetime.utcnow() if accepted_terms else None, **extra,
    )
    world.db.add(user)
    world.db.flush()
    profile = ContractorProfile(user_id=user.id, city="Lima")
    world.db.add(profile)
    world.db.commit()
    return user, profile


def _give(world, booking, profile):
    booking.contractor_id = profile.id
    world.db.commit()
    return booking


def _register(world, email, **extra):
    return world.client.post(
        "/api/v1/auth/register",
        json={"email": email, "password": PASSWORD, "role": "contractor", "accepted_terms": True, **extra},
    )


# ── Registro sobre un correo de invitado ────────────────────────────────────


def _capture_codes(monkeypatch):
    codes = []
    monkeypatch.setattr(
        "app.services.email.service.send_templated_email",
        lambda db, **kw: codes.append(kw["context"].get("otp_code")) if kw["slug"] == "login_otp" else None,
    )
    return codes


def test_knowing_a_guest_email_is_not_enough_to_take_the_account(world, monkeypatch):
    codes = _capture_codes(monkeypatch)
    guest, profile = _guest(world)
    _give(world, world.booking(status=BookingStatus.requested), profile)
    world.client.cookies.clear()

    res = _register(world, guest.email)
    assert res.status_code == 409 and res.json()["code"] == "email_code_required"
    assert "access_token" not in res.cookies
    assert _register(world, guest.email, otp="000000" if codes[0] != "000000" else "111111").status_code == 401
    world.db.expire_all()
    assert world.db.get(User, guest.id).password_hash is None

    res = _register(world, guest.email, otp=codes[0])
    assert res.status_code == 201, res.text
    assert len(world.client.get("/api/v1/bookings").json()) == 1
    world.db.expire_all()
    assert world.db.get(User, guest.id).email_verified_at is not None


def test_the_guest_sets_a_password_in_the_same_session_without_a_code(world, monkeypatch):
    codes = _capture_codes(monkeypatch)
    guest, _ = _guest(world)
    world.as_(guest)
    assert _register(world, guest.email).status_code == 201
    assert codes == []


def test_typing_someone_elses_phone_does_not_bring_their_bookings(world):
    walk_in, profile = _guest(world, accepted_terms=False, phone="+51987111222")
    walk_in.email = f"cliente-{uuid.uuid4().hex[:8]}@guest.local"
    booking = _give(world, world.booking(status=BookingStatus.accepted), profile)
    world.client.cookies.clear()
    assert _register(world, f"x_{uuid.uuid4().hex[:8]}@test.com", phone="+51987111222").status_code == 201
    world.db.expire_all()
    assert world.db.get(Booking, booking.id).contractor_id == profile.id


# ── Enlace de acceso a la reserva ───────────────────────────────────────────


def _claim(world, booking, user):
    token = create_signed_state("contractor_booking_access", {"bid": str(booking.id)}, minutes=60)
    return world.as_(user).post(f"/api/v1/bookings/contractor-access/{token}/claim")


@pytest.mark.parametrize("accepted_terms", [True, False])
def test_the_access_link_never_moves_a_paid_booking(world, accepted_terms):
    _, profile = _guest(world, accepted_terms=accepted_terms)
    booking = _give(world, world.booking(), profile)
    assert _claim(world, booking, world.client_user).status_code == 403
    world.db.expire_all()
    assert world.db.get(Booking, booking.id).contractor_id == profile.id


def test_the_access_link_gives_the_booking_to_a_client_the_musician_wrote_down(world):
    walk_in, profile = _guest(world, accepted_terms=False)
    walk_in.email = f"cliente-{uuid.uuid4().hex[:8]}@guest.local"
    walk_in.is_active = False
    booking = _give(world, world.booking(paid=False, payment_mode="direct"), profile)
    res = _claim(world, booking, world.client_user)
    assert res.status_code == 200 and res.json()["claimed"] is True


# ── Cambiar la forma de pago o de dueño con un cobro en curso ───────────────


def _signed(world, **extra):
    booking = world.booking(status=BookingStatus.contract_signed, paid=False, **extra)
    return booking


def _payment(world, booking, **extra):
    row = Payment(booking_id=booking.id, amount=contractor_payable_total(booking), payment_type="full",
                  status=PaymentStatus.initiated, **extra)
    world.db.add(row)
    world.db.commit()
    return row


def test_payment_mode_cannot_change_while_a_charge_is_in_process(world):
    booking = _signed(world)
    url = f"/api/v1/bookings/{booking.id}/switch-payment-mode"
    row = _payment(world, booking, gateway_payment_id=uuid.uuid4().hex[:12])
    musician = lambda: world.as_(world.musician_user, world.musician)  # noqa: E731
    assert musician().post(url, json={"payment_mode": "direct"}).status_code == 409
    row.status = PaymentStatus.rejected
    world.db.commit()
    assert musician().post(url, json={"payment_mode": "direct"}).status_code == 200


def _link(world, booking):
    link = BookingLink(musician_id=world.musician.id, token=uuid.uuid4().hex, price=Decimal("600"),
                       booking_id=booking.id, expires_at=datetime.utcnow() + timedelta(hours=20),
                       draft_data={"payment_mode": "platform"})
    world.db.add(link)
    world.db.commit()
    return link


def _checkout(world, link, booking, user):
    return world.as_(user).post(
        f"/api/v1/booking-links/{link.token}/checkout",
        json={"email": user.email, "fullname": user.fullname, "phone": "+51987333444",
              "event_date": str(booking.event_date), "start_time": "18:00", "end_time": "20:00",
              "event_type": "Boda", "location_address": "Av. Uno 1", "location_city": "Lima",
              "document_type": "dni", "document_number": "45678912"},
    )


def test_a_shared_link_keeps_the_person_who_is_already_paying(world):
    _, profile = _guest(world, accepted_terms=False)
    booking = _give(world, _signed(world), profile)
    row = _payment(world, booking, gateway_payment_id=uuid.uuid4().hex[:12])
    link = _link(world, booking)
    assert _checkout(world, link, booking, world.client_user).status_code == 409
    row.status = PaymentStatus.rejected
    world.db.commit()
    # Si ese pago no prosperó, el enlace sigue sirviendo para quien sí va a contratar.
    res = _checkout(world, link, booking, world.client_user)
    assert res.status_code == 200, res.text


# ── Cobros sin respuesta de Mercado Pago ────────────────────────────────────


class FakeGateway:
    def __init__(self, monkeypatch, booking):
        self.booking, self.keys, self.found = booking, [], []
        self.answers, self.search_fails = [], False
        monkeypatch.setattr(settings, "MERCADO_PAGO_ACCESS_TOKEN", "TEST-MP-TOKEN-123")
        monkeypatch.setattr(settings, "MERCADO_PAGO_PUBLIC_KEY", "TEST-MP-PUBKEY-123")
        real = httpx.Client
        monkeypatch.setattr(
            mercadopago_service.httpx, "Client",
            lambda **kw: real(transport=httpx.MockTransport(self.handle), **kw),
        )

    def approved(self, payment_id=None):
        return {
            "id": payment_id or uuid.uuid4().int % 10**12, "status": "approved", "status_detail": "accredited",
            "transaction_amount": float(contractor_payable_total(self.booking)), "currency_id": "PEN",
            "external_reference": str(self.booking.id),
            "metadata": {"booking_id": str(self.booking.id), "payment_type": "full"},
        }

    def handle(self, request):
        if "/payments/search" in str(request.url):
            if self.search_fails:
                raise httpx.ReadTimeout("sin respuesta")
            return httpx.Response(200, json={"results": self.found})
        if request.method == "POST":
            self.keys.append(request.headers["X-Idempotency-Key"])
            answer = self.answers.pop(0)
            if callable(answer):
                answer = answer()
            if isinstance(answer, Exception):
                raise answer
            return answer
        return httpx.Response(404, json={})


def _pay(world, booking, token="tok_1"):
    return world.as_(world.client_user).post(
        "/api/v1/payments/mercadopago/process",
        json={"booking_id": str(booking.id), "payment_type": "full", "payment_method_id": "visa", "token": token},
    )


def _status(world, booking):
    return world.as_(world.client_user).get(f"/api/v1/payments/mercadopago/check-status/{booking.id}").json()


def _age_uncertain(world, booking, minutes):
    world.db.expire_all()
    row = world.db.query(Payment).filter(Payment.booking_id == booking.id).one()
    row.gateway_metadata = {
        **row.gateway_metadata,
        "network_error_at": (datetime.utcnow() - timedelta(minutes=minutes)).isoformat(),
    }
    world.db.commit()


def test_a_lost_answer_is_repeated_with_the_same_key(world, monkeypatch):
    booking = _signed(world)
    gateway = FakeGateway(monkeypatch, booking)
    gateway.answers = [httpx.ReadTimeout("perdida"), httpx.Response(201, json=gateway.approved())]
    assert _pay(world, booking).json()["status"] == "approved"
    assert len(gateway.keys) == 2 and len(set(gateway.keys)) == 1


@pytest.mark.parametrize("lost", [httpx.ReadTimeout("x"), httpx.Response(502, text="<html>")])
def test_an_unknown_charge_blocks_a_second_one_until_it_is_clear(world, monkeypatch, lost):
    booking = _signed(world)
    gateway = FakeGateway(monkeypatch, booking)
    gateway.answers = [lost, lost]
    body = _pay(world, booking).json()
    assert (body["status"], body["status_detail"]) == ("pending", "reconciliation_required")

    assert _pay(world, booking, "tok_2").status_code == 409
    assert _status(world, booking)["status"] == "pending"
    _age_uncertain(world, booking, 5)
    gateway.search_fails = True
    assert _pay(world, booking, "tok_2").status_code == 409
    gateway.search_fails = False
    assert _status(world, booking)["status"] in ("not_started", "rejected")
    gateway.answers = [httpx.Response(201, json=gateway.approved())]
    assert _pay(world, booking, "tok_3").json()["status"] == "approved"


def test_an_unknown_charge_that_did_go_through_confirms_the_booking(world, monkeypatch):
    booking = _signed(world)
    gateway = FakeGateway(monkeypatch, booking)
    gateway.answers = [httpx.ReadTimeout("x"), httpx.ReadTimeout("x")]
    _pay(world, booking)
    gateway.found = [gateway.approved()]
    assert _pay(world, booking, "tok_2").status_code == 409
    assert len(gateway.keys) == 2, "no debe enviar un segundo cobro"
    assert _status(world, booking)["is_approved"] is True


def _webhook_confirms_first(gateway, data):
    """Mercado Pago confirma por su aviso, en otra sesión, mientras aquí se pierde la respuesta."""

    def lose_the_answer():
        with TestingSessionLocal() as other:
            assert mercadopago_service.process_approved_mercadopago_payment(other, data).status == PaymentStatus.retained
        return httpx.ReadTimeout("perdida")

    return lose_the_answer


def _charges(world, booking):
    return world.db.query(LedgerEntry).filter_by(booking_id=booking.id, entry_type="charge").count()


def test_a_payment_confirmed_during_the_retry_is_not_confirmed_twice(world, monkeypatch):
    booking = _signed(world)
    gateway = FakeGateway(monkeypatch, booking)
    data = gateway.approved()
    gateway.answers = [_webhook_confirms_first(gateway, data), httpx.Response(201, json=data)]
    assert _pay(world, booking).json()["status"] == "approved"
    assert _charges(world, booking) == 1


def test_losing_both_answers_does_not_erase_a_confirmed_payment(world, monkeypatch):
    booking = _signed(world)
    gateway = FakeGateway(monkeypatch, booking)
    data = gateway.approved()
    gateway.answers = [_webhook_confirms_first(gateway, data), httpx.ReadTimeout("x")]
    _pay(world, booking)
    world.db.expire_all()
    row = world.db.query(Payment).filter(Payment.booking_id == booking.id).one()
    assert row.status == PaymentStatus.retained and row.gateway_payment_id == str(data["id"])
    assert not row.gateway_metadata.get("charge_uncertain")
    assert _status(world, booking)["is_approved"] is True


def test_no_connection_at_all_lets_the_client_retry_right_away(world, monkeypatch):
    booking = _signed(world)
    gateway = FakeGateway(monkeypatch, booking)
    gateway.answers = [httpx.ConnectError("x"), httpx.ConnectError("x"),
                       httpx.Response(201, json=gateway.approved())]
    assert _pay(world, booking).json()["status"] == "error"
    assert _pay(world, booking, "tok_2").json()["status"] == "approved"


def test_two_payments_started_with_the_first_booking_promo_both_confirm(world):
    first, second = (_signed(world, days=d, first_booking_promo_applied=True) for d in (10, 12))
    for booking in (first, second):
        booking.platform_fee_percent = booking.platform_fee_amount = Decimal("0")
    world.db.commit()
    totals = [contractor_payable_total(b) for b in (first, second)]
    for booking, total in zip((first, second), totals):
        mercadopago_service.process_approved_mercadopago_payment(world.db, {
            "id": uuid.uuid4().int % 10**12, "status": "approved", "transaction_amount": float(total),
            "currency_id": "PEN", "metadata": {"booking_id": str(booking.id), "payment_type": "full"},
        })
        world.db.refresh(booking)
        assert booking.status == BookingStatus.payment_retained
        assert contractor_payable_total(booking) == total


# ── Acceso retirado por el administrador ────────────────────────────────────


def test_publishing_another_profile_does_not_return_a_revoked_access(world):
    from app.services.profile_identity import publish_profile

    admin, user = world.admin(), world.musician_user
    url = f"/api/v1/admin/users/{user.id}"
    assert world.as_(admin).patch(url, json={"is_verified": False, "reason": "Perfil falso"}).status_code == 200
    _, extra = world.make_musician("Otro proyecto", user)
    extra.status = ProfileStatus.draft
    world.db.commit()
    world.db.refresh(user)
    publish_profile(world.db, extra, user)
    assert user.is_verified is False
    world.db.commit()
    assert world.as_(admin).patch(url, json={"is_verified": True}).status_code == 200
    world.db.refresh(user)
    assert user.is_verified is True and user.access_revoked_at is None
