"""Dinero del administrador: cola «Por pagar», reembolsos por transferir, «Por hacer» y soporte."""

from datetime import datetime, time, timedelta
from decimal import Decimal
from unittest.mock import patch

import pytest

from app.core.jwt import create_access_token
from app.core.timezone import now_peru
from app.models.admin_audit_log import AdminAuditLog
from app.models.booking import Booking, BookingStatus
from app.models.booking_complaint import (
    REFUND_STATUS_AWAITING_TRANSFER,
    BookingComplaint,
    BookingComplaintStatus,
)
from app.models.contractor_profile import ContractorProfile
from app.models.musician_profile import MusicianProfile
from app.models.notification import Notification
from app.models.payment import Payment, PaymentStatus
from app.models.payout_request import PayoutRequest
from app.models.profile_status import ProfileStatus
from app.models.support_ticket import SupportTicket
from app.models.user import User, UserRole
from app.services.platform_payment import contractor_payable_total

pytestmark = pytest.mark.db


def _login(client, user):
    client.cookies.set("access_token", create_access_token(subject=str(user.id), role=user.role.value))


class World:
    def __init__(self, db):
        self.db = db
        self.admin = User(email="admin.t@test.com", fullname="Admin", role=UserRole.admin, is_verified=True)
        self.m_user = User(email="musico.t@test.com", fullname="Ana Músico", role=UserRole.musician, is_verified=True)
        self.c_user = User(email="cliente.t@test.com", fullname="Luz Cliente", role=UserRole.contractor, is_verified=True)
        db.add_all([self.admin, self.m_user, self.c_user])
        db.flush()
        self.musician = MusicianProfile(
            user_id=self.m_user.id,
            stage_name="Los del Sur",
            status=ProfileStatus.published,
            payout_method="yape_plin",
            payout_phone="999888777",
        )
        self.contractor = ContractorProfile(user_id=self.c_user.id, status=ProfileStatus.published)
        db.add_all([self.musician, self.contractor])
        db.commit()

    def booking(self, price="300", *, days_ago=5, status=BookingStatus.completed, pay=PaymentStatus.retained, **extra):
        booking = Booking(
            contractor_id=self.contractor.id,
            musician_id=self.musician.id,
            event_date=now_peru().date() - timedelta(days=days_ago),
            start_time=time(10, 0),
            end_time=time(12, 0),
            location_address="Av. 1",
            event_type="Boda",
            status=status,
            price_agreed=Decimal(price),
            platform_fee_percent=Decimal("2.00"),
            **extra,
        )
        self.db.add(booking)
        self.db.flush()
        if pay is not None:
            self.db.add(
                Payment(
                    booking_id=booking.id,
                    amount=contractor_payable_total(booking),
                    payment_type="full",
                    status=pay,
                )
            )
        self.db.commit()
        return booking

    def payment(self, booking):
        self.db.expire_all()
        return self.db.query(Payment).filter_by(booking_id=booking.id).one()

    def complaint(self, booking, **extra):
        row = BookingComplaint(
            booking_id=booking.id,
            opened_by_user_id=self.c_user.id,
            reason="Llegó tarde",
            **{"status": BookingComplaintStatus.open, **extra},
        )
        self.db.add(row)
        self.db.commit()
        return row


@pytest.fixture()
def world(db_session):
    return World(db_session)


def _queue(client):
    res = client.get("/api/v1/admin/payables")
    assert res.status_code == 200, res.text
    return res.json()


def _pay(client, world, bookings, amount, reference="OP-778899"):
    return client.post(
        f"/api/v1/admin/payables/{world.musician.id}/pay",
        json={
            "booking_ids": [str(b.id) for b in bookings],
            "expected_amount": amount,
            "reference": reference,
        },
    )


def test_one_payment_covers_all_shows_closes_the_request_and_is_idempotent(client, world, db_session):
    first, second = world.booking("300"), world.booking("450", days_ago=9)
    held = world.booking("200", days_ago=4)
    world.complaint(held)

    _login(client, world.m_user)
    asked = client.post("/api/v1/payments/musician/request-payout")
    assert asked.status_code == 200, asked.text
    assert asked.json()["destination"] == "Yape / Plin 999888777"

    _login(client, world.admin)
    rows = _queue(client)
    assert len(rows) == 1
    row = rows[0]
    assert row["net_amount"] == 750.0
    assert row["destination"] == "Yape / Plin 999888777"
    assert {s["booking_id"] for s in row["shows"]} == {str(first.id), str(second.id)}
    assert [(h["booking_id"], h["held_reason"]) for h in row["held"]] == [(str(held.id), "complaint")]
    assert row["pending_request"]["amount"] == 750.0

    # Un show del retiro abierto no se puede pagar por otra vía.
    assert client.post(f"/api/v1/admin/settlements/{first.id}/release", json={}).status_code == 409
    assert client.post(f"/api/v1/admin/payments/{world.payment(first).id}/release").status_code in (404, 405)
    assert client.post(f"/api/v1/payments/{world.payment(first).id}/release").status_code == 409
    # Lo retenido por queja no se paga, y un monto viejo se rechaza sin cambiar nada.
    assert _pay(client, world, [first, held], 500).status_code == 409
    assert _pay(client, world, [first, second], 700).status_code == 409
    assert world.payment(first).status == PaymentStatus.retained

    paid = _pay(client, world, [first, second], 750)
    assert paid.status_code == 200, paid.text
    assert paid.json()["already_registered"] is False
    for booking in (first, second):
        payment = world.payment(booking)
        assert payment.status == PaymentStatus.released
        assert payment.payout_reference == "OP-778899"
    assert world.payment(held).status == PaymentStatus.retained

    request = db_session.query(PayoutRequest).one()
    assert (request.status, request.payout_reference, float(request.amount)) == ("processed", "OP-778899", 750.0)

    # Doble envío: misma respuesta, sin otro pago ni otro aviso.
    again = _pay(client, world, [first, second], 750)
    assert again.status_code == 200 and again.json()["already_registered"] is True
    # Con otro número de operación sí es un segundo pago: se rechaza.
    assert _pay(client, world, [first, second], 750, "OP-OTRA").status_code == 409
    assert client.post(f"/api/v1/admin/payout-requests/{request.id}/process", json={}).status_code == 400
    assert db_session.query(PayoutRequest).count() == 1
    assert (
        db_session.query(Notification).filter_by(user_id=world.m_user.id, type="payout_processed").count() == 1
    )

    # El músico ve el pago en su historial con su número de operación.
    _login(client, world.m_user)
    history = client.get("/api/v1/payments/musician/earnings").json()["payout_history"]
    assert [(h["status"], h["payout_reference"], h["bookings_count"]) for h in history] == [
        ("processed", "OP-778899", 2)
    ]


def test_paying_part_of_an_open_request_leaves_the_rest_payable(client, world):
    first, second = world.booking("300"), world.booking("450", days_ago=9)
    _login(client, world.m_user)
    assert client.post("/api/v1/payments/musician/request-payout").status_code == 200
    _login(client, world.admin)
    assert _pay(client, world, [first], 300).status_code == 200
    row = _queue(client)[0]
    assert row["pending_request"] is None
    assert [s["booking_id"] for s in row["shows"]] == [str(second.id)]
    assert _pay(client, world, [second], 450, "OP-2").status_code == 200
    assert _queue(client) == []


def test_missing_account_blocks_payout_and_can_be_requested_once_a_day(client, world, db_session):
    booking = world.booking("300")
    world.musician.payout_phone = None
    db_session.commit()

    _login(client, world.m_user)
    res = client.post("/api/v1/payments/musician/request-payout")
    assert res.status_code == 400 and "cuenta de cobro" in res.json()["detail"]
    assert client.get("/api/v1/payments/musician/earnings").json()["payout_destination"] is None

    _login(client, world.admin)
    assert _queue(client)[0]["destination"] is None
    assert _pay(client, world, [booking], 300).status_code == 409
    url = f"/api/v1/admin/payables/{world.musician.id}/request-account"
    assert client.post(url).json()["sent_now"] is True
    assert client.post(url).json()["sent_now"] is False
    assert (
        db_session.query(Notification)
        .filter_by(user_id=world.m_user.id, type="payout_account_requested")
        .count()
        == 1
    )
    assert _queue(client)[0]["account_requested_at"] is not None


def test_reference_is_required(client, world):
    booking = world.booking("300")
    _login(client, world.admin)
    assert _pay(client, world, [booking], 300, " ").status_code == 400


def test_chargeback_debt_is_discounted_from_the_payment(client, world, db_session):
    booking = world.booking("300")
    old = world.booking("500", days_ago=40, pay=None)
    db_session.add(
        Payment(
            booking_id=old.id,
            amount=Decimal("500"),
            payment_type="full",
            status=PaymentStatus.refunded,
            gateway_metadata={"chargeback_after_release": True, "musician_chargeback_remaining": 100.0},
        )
    )
    db_session.commit()
    _login(client, world.admin)
    row = _queue(client)[0]
    assert (row["gross_amount"], row["chargeback_debt"], row["net_amount"]) == (300.0, 100.0, 200.0)
    csv_text = client.get("/api/v1/admin/settlements/export").content.decode("utf-8-sig")
    assert ",200.00,100.00," in csv_text
    assert _pay(client, world, [booking], 200).status_code == 200
    assert float(db_session.query(PayoutRequest).one().amount) == 200.0
    assert _queue(client) == []


def test_settling_a_complaint_takes_the_show_out_of_the_open_request(client, world, db_session):
    first, second = world.booking("300"), world.booking("450", days_ago=9)
    _login(client, world.m_user)
    assert client.post("/api/v1/payments/musician/request-payout").status_code == 200
    world.complaint(first)
    _login(client, world.admin)
    res = client.post(
        f"/api/v1/admin/settlements/{first.id}/settle",
        json={"musician_amount": 200, "contractor_refund": 100, "payout_reference": "OP-Q"},
    )
    assert res.status_code == 200, res.text
    db_session.expire_all()
    pending = db_session.query(PayoutRequest).filter_by(status="pending").one()
    assert float(pending.amount) == 450.0
    done = db_session.query(PayoutRequest).filter_by(status="processed").one()
    assert (float(done.amount), done.payout_reference) == (200.0, "OP-Q")
    assert _pay(client, world, [second], 450).status_code == 200


def test_csv_only_exports_what_is_payable(client, world):
    payable = world.booking("300")
    paid = world.booking("310", pay=PaymentStatus.released)
    held = world.booking("320")
    world.complaint(held)
    in_window = world.booking("330", days_ago=0, status=BookingStatus.completed)
    _login(client, world.admin)
    text = client.get("/api/v1/admin/settlements/export").content.decode("utf-8-sig")
    assert str(payable.id) in text
    for other in (paid, held, in_window):
        assert str(other.id) not in text


def test_cancellation_refund_is_in_review_and_not_income(client, world):
    booking = world.booking(
        "1000",
        days_ago=-10,
        status=BookingStatus.cancelled,
        cancellation_refund_status="processing",
        cancellation_refund_amount=Decimal("600"),
        cancelled_at=datetime.utcnow(),
    )
    _login(client, world.m_user)
    summary = client.get("/api/v1/payments/musician/earnings").json()
    debt = next(d for d in summary["debts"] if d["booking_id"] == str(booking.id))
    assert debt["debt_state"] == "refund_review"
    assert (debt["retained_total"], debt["refund_in_review"]) == (400.0, 600.0)
    assert summary["total_refund_in_review"] == 600.0
    assert summary["total_retained"] == 400.0
    assert summary["total_app_debt"] == 0

    _login(client, world.admin)
    row = _queue(client)[0]
    assert row["shows"] == [] and row["held"][0]["held_reason"] == "refund_review"
    refunds = client.get("/api/v1/admin/refunds").json()
    assert [(r["kind"], r["amount"]) for r in refunds] == [("cancellation_transfer", 600.0)]


def test_contractor_spend_counts_only_charged_minus_returned(client, world, db_session):
    world.booking("1000", pay=PaymentStatus.initiated, status=BookingStatus.contract_signed, days_ago=-9)
    world.booking("900", pay=PaymentStatus.failed, status=BookingStatus.contract_signed, days_ago=-9)
    kept = world.booking("500")
    returned = world.booking("400", pay=PaymentStatus.released)
    world.complaint(
        returned,
        status=BookingComplaintStatus.settled,
        admin_contractor_refund=Decimal("100"),
        refund_status="completed",
    )
    _login(client, world.c_user)
    res = client.get("/api/v1/payments/contractor/operations")
    assert res.status_code == 200, res.text
    body = res.json()
    charged = float(contractor_payable_total(kept) + contractor_payable_total(returned))
    assert body["total_out"] == pytest.approx(charged, abs=0.05)
    assert body["total_in"] == 100.0
    assert body["net_out"] == pytest.approx(charged - 100, abs=0.05)


def test_todo_puts_money_first_and_clears_when_done(client, world, db_session):
    verify = world.booking("300", pay=PaymentStatus.initiated, status=BookingStatus.contract_signed, days_ago=-5)
    payable = world.booking("300")
    disputed = world.booking("200")
    world.complaint(disputed)
    settled = world.booking("500", pay=PaymentStatus.released)
    world.complaint(
        settled,
        status=BookingComplaintStatus.settled,
        admin_contractor_refund=Decimal("80"),
        refund_status=REFUND_STATUS_AWAITING_TRANSFER,
        settled_at=datetime.utcnow(),
    )
    world.contractor.status = ProfileStatus.pending_review
    db_session.add(SupportTicket(message="No puedo entrar", guest_email="x@test.com", guest_name="Xime"))
    db_session.commit()

    _login(client, world.admin)
    todo = client.get("/api/v1/admin/todo").json()
    assert [i["kind"] for i in todo["items"]] == [
        "payment_verify",
        "refund_transfer",
        "musician_payout",
        "complaint",
        "document_review",
        "support_ticket",
    ]
    assert todo["total"] == 6 and todo["items"][0]["booking_id"] == str(verify.id)
    assert todo["items"][0]["since"].endswith("Z")
    assert todo["items"][1]["amount"] == 80.0

    assert _pay(client, world, [payable], 300).status_code == 200
    # Un pago ya consultado sin resultado sale de la lista por un día.
    db_session.add(
        AdminAuditLog(
            admin_user_id=world.admin.id, action="payment.verify", target_type="booking", target_id=str(verify.id)
        )
    )
    db_session.commit()
    kinds = client.get("/api/v1/admin/todo").json()["counts"]
    assert "musician_payout" not in kinds and "payment_verify" not in kinds


def test_treasury_requires_admin(client, world):
    _login(client, world.m_user)
    for path in ("todo", "payables", "refunds"):
        assert client.get(f"/api/v1/admin/{path}").status_code == 403


def test_rejected_request_shows_its_reason(client, world):
    world.booking("300")
    _login(client, world.m_user)
    request_id = client.post("/api/v1/payments/musician/request-payout").json()["id"]
    _login(client, world.admin)
    res = client.post(
        f"/api/v1/admin/payout-requests/{request_id}/reject", json={"notes": "El número de Yape no existe"}
    )
    assert res.status_code == 200, res.text
    _login(client, world.m_user)
    history = client.get("/api/v1/payments/musician/earnings").json()["payout_history"]
    assert history[0]["status"] == "rejected"
    assert history[0]["rejection_reason"] == "El número de Yape no existe"


def test_support_ticket_notifies_admins_and_reply_reports_the_real_delivery(client, world, db_session):
    _login(client, world.c_user)
    res = client.post("/api/v1/support/tickets", json={"message": "No encuentro mi reserva de ayer"})
    assert res.status_code in (200, 201), res.text
    ticket_id = res.json()["id"]
    assert db_session.query(Notification).filter_by(user_id=world.admin.id, type="support_ticket_created").count() == 1

    _login(client, world.admin)
    url = f"/api/v1/admin/support/tickets/{ticket_id}"
    with patch("app.services.support_replies.send_templated_email", side_effect=RuntimeError("smtp")):
        body = client.post(f"{url}/respond", json={"response": "Está en Mis reservas."}).json()
    # Si el correo falla, la respuesta queda guardada y la pantalla lo sabe.
    assert body["admin_response"] == "Está en Mis reservas."
    assert (body["email_status"], body["notified_in_app"]) == ("failed", True)

    body = client.post(f"{url}/respond", json={"response": "Está en Mis reservas."}).json()
    assert body["email_status"] in {"skipped", "sent"}
    assert client.get(url).json()["email_status"] == body["email_status"]
    assert db_session.query(Notification).filter_by(user_id=world.c_user.id, type="support_reply").count() >= 1
