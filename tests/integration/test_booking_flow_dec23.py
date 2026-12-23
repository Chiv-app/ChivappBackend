"""Reservas y cliente: vigencia de la cotización, plazo de reclamo, cierre del show, dinero, orden y búsqueda."""

import uuid
from datetime import datetime, time, timedelta
from decimal import Decimal

import pytest

from app.core.jwt import create_access_token
from app.core.timezone import now_peru
from app.models.booking import Booking, BookingReview, BookingStatus
from app.models.booking_complaint import BookingComplaint, BookingComplaintStatus
from app.models.contractor_profile import ContractorProfile
from app.models.contractor_recommendation import ContractorRecommendation
from app.models.musician_availability import MusicianAvailability
from app.models.musician_profile import AvailabilityType, MusicianProfile
from app.models.notification import Notification
from app.models.payment import Payment, PaymentStatus
from app.models.profile_status import ProfileStatus
from app.models.user import User, UserRole
from app.services.platform_payment import contractor_payable_total

pytestmark = pytest.mark.db


class World:
    def __init__(self, db, client):
        self.db, self.client = db, client
        self.musician_user, self.musician = self.make_musician("Banda Uno")
        self.client_user = self._user("c", UserRole.contractor)
        self.contractor = ContractorProfile(user_id=self.client_user.id, city="Lima")
        db.add(self.contractor)
        db.commit()

    def _user(self, tag, role):
        user = User(
            email=f"{tag}_{uuid.uuid4().hex[:8]}@test.com",
            fullname="Ana Pérez",
            role=role,
            is_active=True,
            is_verified=True,
            email_verified_at=datetime.utcnow(),
        )
        self.db.add(user)
        self.db.flush()
        return user

    def make_musician(self, name, user=None):
        primary = user is None
        user = user or self._user("m", UserRole.musician)
        profile = MusicianProfile(
            user_id=user.id,
            is_primary=primary,
            stage_name=name,
            slug=f"p-{uuid.uuid4().hex[:8]}",
            status=ProfileStatus.published,
            availability_type=AvailabilityType.both,
            location_city="Lima",
            genres=["Salsa"],
            price_per_event=500,
            profile_image_url="/uploads/x.jpg",
        )
        self.db.add(profile)
        self.db.commit()
        return user, profile

    def booking(self, *, ends_hours_ago=None, days=10, status=BookingStatus.payment_retained,
                paid=True, musician=None, start=time(18, 0), end=None, **extra):
        if ends_hours_ago is not None:
            finish = now_peru() - timedelta(hours=ends_hours_ago)
            begin = finish - timedelta(hours=2)
            event_date = begin.date()
            start = begin.time().replace(microsecond=0)
            end = finish.time().replace(microsecond=0)
        else:
            event_date = now_peru().date() + timedelta(days=days)
        booking = Booking(
            musician_id=(musician or self.musician).id,
            contractor_id=self.contractor.id,
            event_date=event_date,
            start_time=start,
            end_time=end,
            location_address="Jr. Ayacucho 123",
            event_type="Serenata",
            price_agreed=Decimal("600.00") if status != BookingStatus.requested else None,
            platform_fee_percent=Decimal("2"),
            status=status,
            **extra,
        )
        self.db.add(booking)
        self.db.flush()
        if paid and status not in (BookingStatus.requested, BookingStatus.accepted):
            self.db.add(
                Payment(booking_id=booking.id, amount=contractor_payable_total(booking), payment_type="full",
                        status=PaymentStatus.retained)
            )
        self.db.commit()
        return booking

    def as_(self, user, profile=None):
        self.client.cookies.clear()
        self.client.cookies.set(
            "access_token",
            create_access_token(subject=str(user.id), role=user.role.value, version=user.token_version or 0),
        )
        self.client.headers.pop("X-Musician-Profile-Id", None)
        if profile is not None:
            self.client.headers["X-Musician-Profile-Id"] = str(profile.id)
        return self.client

    def get(self, booking, user=None):
        res = self.as_(user or self.client_user).get(f"/api/v1/bookings/{booking.id}")
        assert res.status_code == 200, res.text
        return res.json()

    def admin(self):
        return self._user("a", UserRole.admin)


@pytest.fixture
def world(db_session, client):
    yield World(db_session, client)
    client.headers.pop("X-Musician-Profile-Id", None)


# --- C4: vigencia de la cotización ---


def test_quote_shows_its_expiry_and_expiring_notifies_both_parties_once(world):
    booking = world.booking(status=BookingStatus.accepted, quoted_at=datetime.utcnow() - timedelta(hours=1))
    data = world.get(booking)
    shown = datetime.fromisoformat(data["quote_expires_at"].replace("Z", "+00:00"))
    assert 46 < (shown.replace(tzinfo=None) - datetime.utcnow()).total_seconds() / 3600 < 48

    booking.quoted_at = datetime.utcnow() - timedelta(hours=49)
    world.db.commit()
    data = world.get(booking)
    assert data["status"] == "cancelled" and data["can_requote"] is True
    world.get(booking, world.musician_user)
    notes = world.db.query(Notification).filter_by(type="booking_quote_expired").all()
    assert sorted(str(n.user_id) for n in notes) == sorted(
        [str(world.client_user.id), str(world.musician_user.id)]
    )


def test_quote_never_outlives_the_show(world):
    soon = now_peru() + timedelta(hours=5)
    booking = world.booking(status=BookingStatus.accepted, start=soon.time().replace(microsecond=0),
                            quoted_at=datetime.utcnow())
    booking.event_date = soon.date()
    world.db.commit()
    shown = datetime.fromisoformat(world.get(booking)["quote_expires_at"].replace("Z", "+00:00"))
    assert (shown.replace(tzinfo=None) - datetime.utcnow()).total_seconds() < 5 * 3600 + 5


def test_requote_reopens_only_expired_quotes(world):
    expired = world.booking(status=BookingStatus.cancelled, paid=False, cancelled_by="system",
                            rejection_reason="Venció", cancellation_refund_status="not_applicable")
    cancelled = world.booking(status=BookingStatus.cancelled, paid=False, cancelled_by="contractor")
    client = world.as_(world.client_user)
    res = client.post(f"/api/v1/bookings/{expired.id}/requote")
    assert res.status_code == 200, res.text
    body = res.json()
    assert (body["status"], body["price_agreed"], body["cancelled_by"], body["rejection_reason"]) == (
        "requested", None, None, None)
    assert world.db.query(Notification).filter_by(user_id=world.musician_user.id, type="booking_requested").count() == 1
    assert client.post(f"/api/v1/bookings/{cancelled.id}/requote").status_code == 400


# --- Reclamo de 24 h y dinero ---


def test_client_can_claim_within_24h_even_if_the_musician_closed(world):
    booking = world.booking(ends_hours_ago=3)
    res = world.as_(world.musician_user).post(f"/api/v1/bookings/{booking.id}/close-show", json={"rating": 5})
    assert res.status_code == 200, res.text
    assert res.json()["status"] == "completed"
    assert world.db.query(ContractorRecommendation).filter_by(booking_id=booking.id).one().comment == ""

    data = world.get(booking)
    assert data["can_claim"] is True and data["needs_client_action"] is True
    assert data["money_state"] == "claim_window"
    assert data["claim_deadline_at"]

    res = world.client.post(f"/api/v1/bookings/{booking.id}/final-review",
                            json={"complaint_reason": "Llegaron dos horas tarde al evento"})
    assert res.status_code == 200, res.text
    assert world.get(booking)["money_state"] == "in_review"


def test_claim_after_the_deadline_explains_and_gives_support(world):
    booking = world.booking(ends_hours_ago=25, status=BookingStatus.completed)
    client = world.as_(world.client_user)
    for path, body in (
        ("final-review", {"complaint_reason": "Llegaron dos horas tarde al evento"}),
        ("report-no-show", {"reason": "No vinieron"}),
    ):
        res = client.post(f"/api/v1/bookings/{booking.id}/{path}", json=body)
        assert res.status_code == 400
        assert "24 horas" in res.json()["detail"] and "soporte@chiv.app" in res.json()["detail"]
    data = world.get(booking)
    assert data["can_claim"] is False and data["money_state"] == "payout_pending"


def test_money_waits_for_the_claim_window_unless_the_client_is_satisfied(world):
    booking = world.booking(ends_hours_ago=3, status=BookingStatus.completed)
    admin = world.admin()
    world.db.commit()
    settle = {"musician_amount": 600, "contractor_refund": 0}
    res = world.as_(admin).post(f"/api/v1/admin/settlements/{booking.id}/settle", json=settle)
    assert res.status_code == 400 and "puede reclamar hasta" in res.json()["detail"], res.text
    payment = world.db.query(Payment).filter_by(booking_id=booking.id).one()
    assert world.client.post(f"/api/v1/payments/{payment.id}/release").status_code == 400

    res = world.as_(world.client_user).post(
        f"/api/v1/bookings/{booking.id}/final-review",
        json={"rating": 5, "comment": "Todo salió muy bien, gracias"},
    )
    assert res.status_code == 200, res.text
    data = world.get(booking)
    assert data["money_state"] == "payout_pending" and data["needs_client_action"] is False

    res = world.as_(admin).post(f"/api/v1/admin/settlements/{booking.id}/settle", json=settle)
    assert res.status_code == 200, res.text
    data = world.get(booking)
    assert data["money_state"] == "paid_to_artist" and data["can_claim"] is False


def test_a_low_rating_does_not_free_the_money_early(world):
    booking = world.booking(ends_hours_ago=3)
    res = world.as_(world.client_user).post(
        f"/api/v1/bookings/{booking.id}/final-review",
        json={"rating": 1, "comment": "No me gustó casi nada del show"},
    )
    assert res.json()["completed"] is True
    assert world.get(booking)["money_state"] == "claim_window"


# --- Cerrar el show ---


def test_close_show_only_after_it_ends_only_the_musician_and_is_repeatable(world):
    future = world.booking()
    assert world.as_(world.musician_user).post(
        f"/api/v1/bookings/{future.id}/close-show", json={"rating": 5}).status_code == 400
    booking = world.booking(ends_hours_ago=2)
    assert world.as_(world.client_user).post(
        f"/api/v1/bookings/{booking.id}/close-show", json={"rating": 5}).status_code in (400, 403)
    client = world.as_(world.musician_user)
    for _ in range(2):
        assert client.post(f"/api/v1/bookings/{booking.id}/close-show", json={"rating": 4}).status_code == 200
    assert world.db.query(ContractorRecommendation).filter_by(booking_id=booking.id).count() == 1


def test_musician_problem_goes_to_review_and_keeps_both_versions(world):
    booking = world.booking(ends_hours_ago=2)
    res = world.as_(world.musician_user).post(
        f"/api/v1/bookings/{booking.id}/report-problem",
        json={"kind": "client_changed", "details": "Pidieron dos horas más en el momento"},
    )
    assert res.status_code == 200, res.text
    assert res.json()["money_state"] == "in_review"
    assert world.client.post(f"/api/v1/bookings/{booking.id}/complaint/accept").status_code == 400

    assert world.get(booking)["can_claim"] is True
    res = world.client.post(f"/api/v1/bookings/{booking.id}/final-review",
                            json={"complaint_reason": "Se fueron antes de la hora pactada"})
    assert res.status_code == 200, res.text
    complaint = world.db.query(BookingComplaint).filter_by(booking_id=booking.id).one()
    assert complaint.status == BookingComplaintStatus.open
    assert "Se fueron antes" in complaint.reason and "dos horas más" in complaint.musician_response


# --- N2 / N3: por atender y orden ---


def test_order_and_counter_match_between_list_and_operations(world):
    far = world.booking(days=30)
    near = world.booking(days=5)
    old = world.booking(ends_hours_ago=24 * 40, status=BookingStatus.completed)
    recent = world.booking(ends_hours_ago=24 * 5, status=BookingStatus.completed)
    cancelled = world.booking(days=3, status=BookingStatus.cancelled, paid=False)
    quote = world.booking(days=40, status=BookingStatus.accepted, quoted_at=datetime.utcnow())
    to_rate = world.booking(ends_hours_ago=2, status=BookingStatus.completed)
    expected = [str(b.id) for b in (to_rate, quote, near, far, recent, old, cancelled)]

    client = world.as_(world.client_user)
    rows = client.get("/api/v1/bookings").json()
    assert [r["id"] for r in rows] == expected
    page = client.get("/api/v1/bookings", params={"skip": 2, "limit": 2})
    assert [r["id"] for r in page.json()] == expected[2:4]
    assert page.headers["X-Total-Count"] == "7"
    summary = client.get("/api/v1/payments/contractor/operations").json()
    assert summary["pending_me_count"] == sum(r["needs_client_action"] for r in rows) == 2


def test_other_profiles_pending_is_announced(world):
    _, other = world.make_musician("Otro perfil", user=world.musician_user)
    pending = world.booking(status=BookingStatus.requested, musician=other)
    client = world.as_(world.musician_user, world.musician)
    assert client.get("/api/v1/bookings").json() == []
    assert client.get("/api/v1/bookings/other-profiles-pending").json() == [
        {"profile_id": str(other.id), "profile_name": "Otro perfil", "pending_count": 1,
         "booking_id": str(pending.id)}
    ]
    assert client.get(f"/api/v1/bookings/{pending.id}").status_code == 200
    client = world.as_(world.musician_user, other)
    assert client.get("/api/v1/bookings/other-profiles-pending").json() == []


# --- C5, C10 y repertorio después de pagar ---


def _search(world, **filters):
    res = world.client.post("/api/v1/musicians/search", json=filters)
    assert res.status_code == 200, res.text
    return [row["stage_name"] for row in res.json()]


def test_date_search_hides_only_real_conflicts(world):
    day = now_peru().date() + timedelta(days=10)
    dow = (day.weekday() + 1) % 7
    world.db.add(MusicianAvailability(musician_id=world.musician.id, day_of_week=dow,
                                      start_time=time(18, 0), end_time=time(23, 0)))
    world.db.commit()
    first = world.booking(start=time(18, 0), end=time(20, 0))
    # Queda libre desde las 20:00: sigue apareciendo, salvo que se pida justo la hora ocupada.
    assert _search(world, available_date=str(day)) == ["Banda Uno"]
    assert _search(world, available_date=str(day), available_time="19:00") == []
    assert _search(world, available_date=str(day), available_time="20:00") == ["Banda Uno"]
    first.end_time = time(1, 0)
    world.db.commit()
    assert _search(world, available_date=str(day)) == []
    assert _search(world, available_date=str(day + timedelta(days=7))) == ["Banda Uno"]


def test_a_busy_sibling_profile_also_blocks_the_date(world):
    world.make_musician("Otro perfil", user=world.musician_user)
    day = now_peru().date() + timedelta(days=10)
    world.booking(start=time(7, 0), end=time(23, 30))
    assert _search(world, available_date=str(day)) == []


@pytest.mark.parametrize("start,hours,end", [("20:00", 3, "23:00:00"), ("23:00", 2, "01:00:00"), ("20:00", None, None)])
def test_requested_duration_sets_the_end_time(world, start, hours, end):
    payload = {
        "musician_id": str(world.musician.id),
        "event_date": str(now_peru().date() + timedelta(days=12)),
        "start_time": start,
        "location_city": "Lima",
        "event_type": "Boda",
    }
    if hours:
        payload["duration_hours"] = hours
    res = world.as_(world.client_user).post("/api/v1/bookings", json=payload)
    assert res.status_code == 201, res.text
    assert res.json()["end_time"] == end


def test_songs_can_be_chosen_after_paying_and_until_the_show(world):
    booking = world.booking()
    past = world.booking(ends_hours_ago=2)
    client = world.as_(world.client_user)
    body = {"requested_repertoire": ["Otros: Vals de aniversario"]}
    res = client.put(f"/api/v1/bookings/{booking.id}/requested-repertoire", json=body)
    assert res.status_code == 200, res.text
    assert res.json()["requested_repertoire"] == ["Otros: Vals de aniversario"]
    assert client.put(f"/api/v1/bookings/{past.id}/requested-repertoire", json=body).status_code == 400


# --- C1: el código del enlace de pago no se promete si no salió ---


@pytest.mark.parametrize("fails", [False, True])
def test_link_otp_reports_when_the_email_could_not_be_sent(world, monkeypatch, fails):
    from app.models.booking_link import BookingLink
    from app.services.email import service
    from app.services.email.service import EmailDeliveryError

    link = BookingLink(token=uuid.uuid4().hex, musician_id=world.musician.id, price=Decimal("500"),
                       expires_at=datetime.utcnow() + timedelta(days=2))
    world.db.add(link)
    world.db.commit()

    def _send(**_):
        if fails:
            raise EmailDeliveryError("caído")
        return "msg-1"

    monkeypatch.setattr(service, "send_via_brevo", _send)
    world.client.cookies.clear()
    body = {"email": world.client_user.email}
    url = f"/api/v1/booking-links/{link.token}/send-otp"
    first = world.client.post(url, json=body)
    second = world.client.post(url, json=body)
    if fails:
        assert (first.status_code, second.status_code) == (502, 429)
    else:
        assert (first.status_code, second.status_code) == (200, 429)


# --- C3: un cobro sin respuesta sigue «pendiente», aunque haya un rechazo anterior ---


def test_check_status_stays_pending_while_a_charge_waits_for_an_answer(world):
    booking = world.booking(status=BookingStatus.contract_pending)
    world.db.add_all([
        Payment(booking_id=booking.id, amount=Decimal("500"), status=PaymentStatus.failed,
                gateway_payment_id="mp-old", created_at=datetime.utcnow() - timedelta(minutes=5)),
        Payment(booking_id=booking.id, amount=Decimal("500"), status=PaymentStatus.initiated,
                gateway_metadata={"in_flight_direct": True}, created_at=datetime.utcnow()),
    ])
    world.db.commit()
    url = f"/api/v1/payments/mercadopago/check-status/{booking.id}"
    body = world.as_(world.client_user).get(url).json()
    assert (body["status"], body["payment_id"], body["is_approved"]) == ("pending", None, False)
