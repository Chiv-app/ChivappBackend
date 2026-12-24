"""Nadie se queda sin salida: cotizaciones, reclamos directos, repartos, accesos y horarios."""

import hashlib
import uuid
from datetime import datetime, time, timedelta
from decimal import Decimal

import pytest

from app.core.jwt import create_signed_state
from app.core.timezone import now_peru
from app.models.booking import Booking, BookingStatus
from app.models.booking_complaint import BookingComplaint, BookingComplaintStatus
from app.models.ensemble_member import (
    BookingMemberInvite,
    BookingMemberInviteStatus,
    BookingMemberPayout,
    BookingMemberPayoutStatus,
    EnsembleMember,
    EnsembleMemberStatus,
)
from app.models.musician_availability import MusicianAvailability
from app.models.notification import Notification
from app.models.payment import Payment, PaymentStatus
from app.models.user import User
from app.services.availability_match import to_stored_day_of_week
from app.services.platform_payment import contractor_payable_total

from tests.integration.test_booking_flow_dec23 import World

pytestmark = pytest.mark.db


@pytest.fixture
def world(db_session, client):
    yield World(db_session, client)
    client.headers.pop("X-Musician-Profile-Id", None)


def _signed(world, **extra):
    extra.setdefault("quoted_at", datetime.utcnow())
    return world.booking(status=BookingStatus.contract_signed, paid=False, **extra)


def _charge(world, booking):
    row = Payment(booking_id=booking.id, amount=contractor_payable_total(booking), payment_type="full",
                  status=PaymentStatus.initiated, gateway_payment_id=uuid.uuid4().hex[:12])
    world.db.add(row)
    world.db.commit()
    return row


# ── Acuerdo aceptado y sin pagar ────────────────────────────────────────────


def test_an_accepted_agreement_without_payment_expires(world):
    booking = _signed(world, quoted_at=datetime.utcnow() - timedelta(hours=60))
    assert world.get(booking)["status"] == "cancelled"


def test_an_agreement_does_not_expire_while_it_is_being_paid(world):
    booking = _signed(world, quoted_at=datetime.utcnow() - timedelta(hours=60))
    _charge(world, booking)
    assert world.get(booking)["status"] == "contract_signed"


def test_the_client_can_reject_after_accepting_the_agreement_but_not_while_paying(world):
    booking = _signed(world)
    row = _charge(world, booking)
    url = f"/api/v1/bookings/{booking.id}/reject-quote"
    assert world.as_(world.client_user).post(url, json={"reason": "Cambié de planes"}).status_code == 409
    row.status = PaymentStatus.rejected
    world.db.commit()
    res = world.as_(world.client_user).post(url, json={"reason": "Cambié de planes"})
    assert res.status_code == 200, res.text


# ── Reclamos y dinero ───────────────────────────────────────────────────────


def _complaint(world, booking, **extra):
    row = BookingComplaint(booking_id=booking.id, opened_by_user_id=world.client_user.id, reason="No llegó", **extra)
    world.db.add(row)
    world.db.commit()
    return row


def test_a_direct_payment_complaint_can_be_closed_without_money(world):
    booking = world.booking(ends_hours_ago=2, paid=False, payment_mode="direct", status=BookingStatus.completed)
    _complaint(world, booking, musician_response="Sí fui", musician_responded_at=datetime.utcnow(),
               status=BookingComplaintStatus.musician_responded)
    admin = world.admin()
    world.db.commit()
    url = f"/api/v1/admin/settlements/{booking.id}/settle"
    zero = {"musician_amount": 0, "contractor_refund": 0}
    assert world.as_(admin).post(url, json={**zero, "contractor_refund": 100, "notes": "x"}).status_code == 400
    assert world.as_(admin).post(url, json=zero).status_code == 400
    res = world.as_(admin).post(url, json={**zero, "notes": "Se pusieron de acuerdo"})
    assert res.status_code == 200, res.text
    assert res.json()["is_direct"] is True
    world.db.expire_all()
    told = {n.user_id for n in world.db.query(Notification).filter(Notification.type == "booking_settled")}
    assert {world.client_user.id, world.musician_user.id} <= told


def _settled(world, amount, refund):
    booking = world.booking(ends_hours_ago=48, status=BookingStatus.payment_released)
    world.db.query(Payment).filter(Payment.booking_id == booking.id).update({"status": PaymentStatus.released})
    _complaint(world, booking, status=BookingComplaintStatus.settled, admin_musician_amount=amount,
               admin_contractor_refund=refund, refund_status="sent", settled_at=datetime.utcnow())
    return booking


def test_musician_totals_only_count_what_was_received(world):
    _settled(world, 400, 200)
    res = world.as_(world.musician_user, world.musician).get("/api/v1/payments/musician/earnings")
    assert res.status_code == 200, res.text
    assert float(res.json()["total_released"]) == 400


def _member(world, **extra):
    row = EnsembleMember(leader_user_id=world.musician_user.id, profile_id=world.musician.id,
                         email=f"i_{uuid.uuid4().hex[:8]}@test.com", fullname="Luis",
                         status=EnsembleMemberStatus.active, **extra)
    world.db.add(row)
    world.db.commit()
    return row


def test_the_team_split_uses_what_the_musician_received(world):
    booking, member = _settled(world, 400, 200), _member(world)
    leader = world.as_(world.musician_user, world.musician)
    url = f"/api/v1/bookings/{booking.id}/member-payouts"
    body = lambda amount: {"items": [{"ensemble_member_id": str(member.id), "amount": amount}], "lock": True}  # noqa: E731
    leader.post(f"/api/v1/bookings/{booking.id}/member-invites", json={"ensemble_member_ids": [str(member.id)]})
    too_much = leader.put(url, json=body("500"))
    assert too_much.status_code == 400 and "400.00" in too_much.text


def test_a_cancelled_show_leaves_no_pending_split(world):
    booking, member = world.booking(status=BookingStatus.cancelled), _member(world)
    payout = BookingMemberPayout(booking_id=booking.id, ensemble_member_id=member.id, amount=Decimal("100"),
                                 status=BookingMemberPayoutStatus.locked)
    world.db.add_all([payout, BookingMemberInvite(booking_id=booking.id, ensemble_member_id=member.id,
                                                  response_token=uuid.uuid4().hex, status=BookingMemberInviteStatus.accepted)])
    world.db.commit()
    rows = lambda: world.as_(world.musician_user, world.musician).get("/api/v1/musician/member-settlements").json()  # noqa: E731
    assert rows() == []
    payout.status = BookingMemberPayoutStatus.paid
    world.db.commit()
    assert len(rows()) == 1


# ── Accesos ─────────────────────────────────────────────────────────────────


def test_a_session_closed_elsewhere_really_clears_the_cookies(world):
    user = world.client_user
    token = create_signed_state("refresh_token", {"sub": str(user.id), "ver": user.token_version or 0}, minutes=60)
    user.token_version = (user.token_version or 0) + 1
    world.db.commit()
    world.client.cookies.clear()
    world.client.cookies.set("refresh_token", token)
    res = world.client.post("/api/v1/auth/refresh")
    assert res.status_code == 401
    cleared = " ".join(res.headers.get_list("set-cookie"))
    assert "access_token=" in cleared and "refresh_token=" in cleared


def test_a_client_email_cannot_be_used_as_a_member_and_says_what_to_do(world):
    member = _member(world)
    member.email = world.client_user.email
    member.password_setup_token = hashlib.sha256(b"invitacion").hexdigest()
    member.password_setup_expires_at = datetime.utcnow() + timedelta(days=1)
    world.db.commit()
    world.client.cookies.clear()
    res = world.client.get("/api/v1/auth/password-setup/invitacion")
    assert res.status_code == 409 and "otro correo" in res.json()["detail"]


def test_a_musician_without_access_is_told_so(world):
    assert world.as_(world.musician_user).get("/api/v1/auth/me").json()["access_revoked"] is False
    world.db.get(User, world.musician_user.id).access_revoked_at = datetime.utcnow()
    world.db.commit()
    assert world.as_(world.musician_user).get("/api/v1/auth/me").json()["access_revoked"] is True


def test_the_public_list_hides_profiles_without_city_or_price(world):
    ids = lambda: [m["id"] for m in world.client.get("/api/v1/profiles/musicians", params={"search": world.musician.stage_name}).json()]  # noqa: E731
    assert str(world.musician.id) in ids()
    world.musician.price_per_event = None
    world.db.commit()
    assert str(world.musician.id) not in ids()


# ── Horario publicado ───────────────────────────────────────────────────────


def test_published_hours_limit_the_client_but_not_the_musician(world):
    day = now_peru().date() + timedelta(days=10)
    world.db.add(MusicianAvailability(musician_id=world.musician.id, day_of_week=to_stored_day_of_week(day),
                                      start_time=time(20, 0), end_time=time(23, 0)))
    world.db.commit()
    request = {"musician_id": str(world.musician.id), "event_date": str(day), "start_time": "10:00",
               "location_address": "Av. Uno 1", "location_city": "Lima", "event_type": "Boda"}
    assert world.as_(world.client_user).post("/api/v1/bookings", json=request).status_code == 400
    booking = world.booking(status=BookingStatus.requested, start=time(10, 0))
    res = world.as_(world.musician_user, world.musician).post(
        f"/api/v1/bookings/{booking.id}/quote", json={"price_agreed": 700})
    assert res.status_code == 200, res.text
    world.db.expire_all()
    assert world.db.get(Booking, booking.id).price_agreed == Decimal("700")


def test_a_slot_can_end_after_midnight_and_cannot_overlap_the_next_day(world):
    musician = world.as_(world.musician_user, world.musician)
    post = lambda d, a, b: musician.post("/api/v1/availability/me", json={"day_of_week": d, "start_time": a, "end_time": b})  # noqa: E731
    assert post(6, "20:00", "02:00").status_code == 201
    assert post(0, "01:00", "03:00").status_code in (400, 409)
    assert post(0, "02:00", "04:00").status_code == 201
    assert post(3, "10:00", "10:00").status_code == 400
