"""Reprogramar una reserva pagada: propuesta, respuesta, vencimiento, carreras, reembolso con la fecha original."""

from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from threading import Barrier
from unittest.mock import patch
from uuid import uuid4

import pytest

from app.core.timezone import now_peru
from app.models.booking import Booking, BookingStatus
from app.models.booking_complaint import BookingComplaint, BookingComplaintStatus
from app.models.email_log import EmailLog
from app.models.ensemble_member import (
    BookingMemberInvite,
    BookingMemberInviteStatus,
    EnsembleMember,
    EnsembleMemberStatus,
)
from app.models.musician_availability import MusicianAvailability
from app.models.notification import Notification
from app.models.payment import Payment
from tests.integration.test_booking_flow_dec23 import world  # noqa: F401 - fixture compartida

pytestmark = pytest.mark.db


def day(days: int) -> str:
    return (now_peru().date() + timedelta(days=days)).isoformat()


class Flow:
    def __init__(self, world):
        self.w = world

    def user(self, who):
        return self.w.client_user if who == "client" else self.w.musician_user

    def propose(self, booking, who="client", days=30, start="18:00", **extra):
        body = {"event_date": day(days), "start_time": start, **extra}
        return self.w.as_(self.user(who)).post(f"/api/v1/bookings/{booking.id}/reschedule", json=body)

    def decide(self, booking, who, accept, seen):
        return self.w.as_(self.user(who)).post(
            f"/api/v1/bookings/{booking.id}/decide-change", json={"accept": accept, "change_requested_at": seen}
        )

    def withdraw(self, booking, who):
        return self.w.as_(self.user(who)).post(f"/api/v1/bookings/{booking.id}/cancel-change")

    def cancel(self, booking, who="client"):
        return self.w.as_(self.user(who)).post(f"/api/v1/bookings/{booking.id}/cancel", json={})

    def quote(self, booking, who="client"):
        return self.w.as_(self.user(who)).get(f"/api/v1/bookings/{booking.id}/cancellation-quote").json()

    def move(self, booking, days, who="client", **extra):
        res = self.propose(booking, who, days, **extra)
        assert res.status_code == 200, res.text
        other = "musician" if who == "client" else "client"
        res = self.decide(booking, other, True, res.json()["change_requested_at"])
        assert res.status_code == 200, res.text
        return res.json()

    def notes(self, user, type_):
        return self.w.db.query(Notification).filter(Notification.user_id == user.id, Notification.type == type_).all()


@pytest.fixture
def flow(world):  # noqa: F811
    return Flow(world)


# --- Camino feliz ---


@pytest.mark.parametrize("who,other", [("client", "musician"), ("musician", "client")])
def test_una_parte_propone_y_la_otra_acepta(flow, who, other):
    w = flow.w
    booking = w.booking(days=20, end=time(20, 30))
    paid = [(p.id, p.amount, p.status) for p in w.db.query(Payment).filter_by(booking_id=booking.id)]
    assert w.get(booking)["can_reschedule"] is True

    res = flow.propose(booking, who, 30, "19:00", notes="Cambió el local")
    assert res.status_code == 200, res.text
    out = res.json()
    # La fecha vigente no cambia mientras nadie acepta, y la duración (2 h 30) se conserva.
    assert (out["status"], out["event_date"]) == ("change_pending", day(20))
    assert (out["pending_event_date"], out["pending_start_time"], out["pending_end_time"]) == (
        day(30), "19:00:00", "21:30:00")
    assert out["original_event_date"] is None and out["change_expires_at"]
    seen = w.get(booking, flow.user(other))
    assert seen["needs_musician_action" if other == "musician" else "needs_client_action"] is True
    assert seen["needs_musician_action" if other == "client" else "needs_client_action"] is False
    assert not flow.notes(flow.user(other), "booking_reschedule_requested")[0].is_read
    assert flow.notes(flow.user(who), "booking_reschedule_requested")[0].is_read

    out = flow.decide(booking, other, True, out["change_requested_at"]).json()
    assert (out["status"], out["event_date"], out["start_time"], out["end_time"]) == (
        "payment_retained", day(30), "19:00:00", "21:30:00")
    assert (out["original_event_date"], out["original_start_time"]) == (day(20), "18:00:00")
    assert out["pending_event_date"] is None
    change = out["date_changes"][0]
    assert (change["outcome"], change["requested_by"], change["notes"]) == (
        "accepted", "contractor" if who == "client" else "musician", "Cambió el local")
    assert (change["from_date"], change["to_date"]) == (day(20), day(30))
    # El plazo de reclamo corre con la fecha nueva y el dinero no se movió.
    assert out["claim_deadline_at"][:10] >= day(31)
    w.db.expire_all()
    assert paid == [(p.id, p.amount, p.status) for p in w.db.query(Payment).filter_by(booking_id=booking.id)]
    mails = w.db.query(EmailLog).filter(EmailLog.template_slug == "booking_reschedule").all()
    for user in (w.client_user, w.musician_user):
        assert len([m for m in mails if m.user_id == user.id]) == 2
        assert flow.notes(user, "booking_reschedule_accepted")


def test_rechazar_y_retirar_dejan_la_fecha_vigente(flow):
    w = flow.w
    booking = w.booking(days=20)
    seen = flow.propose(booking).json()["change_requested_at"]
    out = flow.decide(booking, "musician", False, seen).json()
    assert (out["status"], out["event_date"], out["original_event_date"]) == ("payment_retained", day(20), None)
    # Repetir el rechazo no hace nada; aceptar lo ya rechazado, no.
    assert flow.decide(booking, "musician", False, seen).status_code == 200
    assert flow.decide(booking, "musician", True, seen).status_code == 409

    seen = flow.propose(booking, "musician", 25).json()["change_requested_at"]
    assert flow.withdraw(booking, "client").status_code == 403
    out = flow.withdraw(booking, "musician").json()
    assert (out["status"], out["event_date"]) == ("payment_retained", day(20))
    assert flow.withdraw(booking, "musician").status_code == 200  # doble clic
    res = flow.decide(booking, "client", True, seen)
    assert res.status_code == 409 and "retiró" in res.json()["detail"]
    assert [c["outcome"] for c in w.get(booking)["date_changes"]] == ["rejected", "withdrawn"]
    assert len(flow.notes(w.client_user, "booking_reschedule_withdrawn")) == 1


# --- Reembolso con la fecha original ---


def test_cancelar_tras_alejar_la_fecha_cuenta_la_original(flow):
    w = flow.w
    booking = w.booking(days=10)  # 10 días: 50 %
    flow.move(booking, 60)
    quote = flow.quote(booking)
    assert (quote["days_before_event"], quote["refund_percent"], quote["reference_date"], quote["rescheduled"]) == (
        10, 50, day(10), True)
    assert "fecha original" in quote["rule"]
    out = flow.cancel(booking).json()
    assert (Decimal(out["cancellation_refund_percent"]), Decimal(out["cancellation_refund_amount"])) == (50, 300)


def test_cancelar_tras_acercar_la_fecha_cuenta_la_original(flow):
    booking = flow.w.booking(days=40)
    flow.move(booking, 3, who="musician")
    assert flow.quote(booking)["refund_percent"] == 100
    assert Decimal(flow.cancel(booking).json()["cancellation_refund_amount"]) == 600


def test_dos_reprogramaciones_guardan_una_sola_fecha_original(flow):
    booking = flow.w.booking(days=5)
    flow.move(booking, 30)
    out = flow.move(booking, 50, who="musician")
    assert (out["event_date"], out["original_event_date"]) == (day(50), day(5))
    assert [(c["from_date"], c["to_date"]) for c in out["date_changes"]] == [(day(5), day(30)), (day(30), day(50))]
    assert (flow.quote(booking)["days_before_event"], flow.quote(booking)["refund_percent"]) == (5, 0)
    # Si cancela el artista, la tarifa vuelve completa como siempre.
    assert flow.quote(booking, "musician")["refund_percent"] == 100


def test_el_admin_ve_la_fecha_original(flow):
    booking = flow.w.booking(days=10)
    flow.move(booking, 60)
    flow.cancel(booking)
    res = flow.w.as_(flow.w.admin()).get(f"/api/v1/admin/bookings/{booking.id}")
    assert res.status_code == 200, res.text
    assert (res.json()["event_date"], res.json()["original_event_date"]) == (day(60), day(10))


# --- No se puede ---


def test_fechas_que_no_se_pueden_proponer(flow):
    w = flow.w
    booking = w.booking(days=20, end=time(20, 0))
    other = w.booking(days=30, end=time(20, 0))
    assert flow.propose(booking, days=-1).status_code == 400
    assert flow.propose(booking, days=20).status_code == 400  # la misma
    assert flow.propose(booking, days=1000).status_code == 400
    assert flow.propose(booking, days=25, end_time="18:00").status_code == 400
    res = flow.propose(booking, days=30, start="19:00")
    assert res.status_code == 400 and "ya tiene una reserva" in res.json()["detail"]
    # Pegada a la otra sí entra, y moverse una hora no choca consigo misma.
    check = w.as_(w.client_user).get(
        f"/api/v1/bookings/{booking.id}/reschedule-check", params={"event_date": day(20), "start_time": "19:00"}
    ).json()
    assert (check["available"], check["end_time"]) == (True, "21:00:00")
    check = w.as_(w.client_user).get(
        f"/api/v1/bookings/{booking.id}/reschedule-check", params={"event_date": day(30), "start_time": "19:00"}
    ).json()
    assert check["available"] is False and check["reason"]
    assert w.get(booking)["status"] == "payment_retained" and other.id


def test_cuenta_las_reservas_de_los_otros_perfiles(flow):
    w = flow.w
    _user, second = w.make_musician("Banda Dos", user=w.musician_user)
    w.booking(days=30, musician=second)
    assert flow.propose(w.booking(days=20), days=30).status_code == 400


def test_respeta_el_horario_publicado(flow):
    w = flow.w
    target = now_peru().date() + timedelta(days=30)
    w.db.add(MusicianAvailability(
        musician_id=w.musician.id, day_of_week=(target.weekday() + 1) % 7, start_time=time(10), end_time=time(14)))
    w.db.commit()
    booking = w.booking(days=20)
    assert flow.propose(booking, days=30, start="18:00").status_code == 400
    assert flow.propose(booking, days=30, start="11:00").status_code == 200


def test_se_revisa_la_agenda_otra_vez_al_aceptar(flow):
    w = flow.w
    booking = w.booking(days=20)
    seen = flow.propose(booking, days=30).json()["change_requested_at"]
    w.booking(days=30)
    res = flow.decide(booking, "musician", True, seen)
    assert res.status_code == 400
    out = w.get(booking)
    assert (out["status"], out["event_date"]) == ("change_pending", day(20))
    assert flow.decide(booking, "musician", False, seen).status_code == 200


@pytest.mark.parametrize("status", [
    BookingStatus.requested, BookingStatus.accepted, BookingStatus.in_progress, BookingStatus.completed,
    BookingStatus.cancelled,
])
def test_solo_reservas_pagadas_y_vigentes(flow, status):
    booking = flow.w.booking(days=20, status=status, quoted_at=datetime.utcnow())
    assert flow.propose(booking).status_code == 400
    assert flow.w.get(booking)["can_reschedule"] is False


def test_no_si_el_show_empezo_ni_con_reclamo(flow):
    w = flow.w
    started = w.booking(ends_hours_ago=1)
    assert flow.propose(started).status_code == 400
    claimed = w.booking(days=20)
    w.db.add(BookingComplaint(
        booking_id=claimed.id, opened_by_user_id=w.client_user.id, reason="x", status=BookingComplaintStatus.open))
    w.db.commit()
    assert flow.propose(claimed).status_code == 400


def test_permisos(flow):
    w = flow.w
    booking = w.booking(days=20)
    stranger, _ = w.make_musician("Otra")
    url = f"/api/v1/bookings/{booking.id}"
    body = {"event_date": day(30), "start_time": "18:00"}
    assert w.as_(stranger).post(f"{url}/reschedule", json=body).status_code in (403, 404)
    assert w.as_(stranger).get(f"{url}/reschedule-check", params=body).status_code in (403, 404)
    seen = flow.propose(booking).json()["change_requested_at"]
    assert w.as_(stranger).post(
        f"{url}/decide-change", json={"accept": True, "change_requested_at": seen}).status_code in (403, 404)
    assert flow.decide(booking, "client", True, seen).status_code == 403  # no me respondo a mí mismo
    # Sin decir a cuál propuesta responde no se acepta.
    assert w.as_(w.musician_user).post(f"{url}/decide-change", json={"accept": True}).status_code == 400
    # Mientras hay una propuesta no se piden otros cambios.
    assert w.as_(w.musician_user).post(
        f"{url}/request-change", json={"location_address": "Otro lugar 123"}).status_code == 400


# --- Vencimiento ---


def _age(w, booking, hours):
    w.db.query(Booking).filter(Booking.id == booking.id).update(
        {Booking.change_requested_at: datetime.utcnow() - timedelta(hours=hours)})
    w.db.commit()


def test_la_propuesta_vence_sola_y_avisa_una_vez(flow):
    w = flow.w
    booking = w.booking(days=20)
    flow.propose(booking)
    _age(w, booking, 47)
    assert w.get(booking)["status"] == "change_pending"
    _age(w, booking, 49)
    for _ in range(2):
        out = w.get(booking)
        assert (out["status"], out["event_date"]) == ("payment_retained", day(20))
    assert [c["outcome"] for c in out["date_changes"]] == ["expired"]
    assert len(flow.notes(w.client_user, "booking_reschedule_expired")) == 1
    assert flow.propose(booking, "musician", 31).status_code == 200


def test_aceptar_una_vencida_no_cambia_la_fecha(flow):
    w = flow.w
    booking = w.booking(days=20)
    flow.propose(booking)
    _age(w, booking, 49)
    seen = w.db.query(Booking.change_requested_at).filter(Booking.id == booking.id).scalar().isoformat()
    res = flow.decide(booking, "musician", True, seen)
    assert res.status_code == 409 and "venció" in res.json()["detail"]
    assert w.get(booking)["event_date"] == day(20)


def test_una_propuesta_abierta_no_bloquea_el_show_vigente(flow):
    w = flow.w
    booking = w.booking(ends_hours_ago=1)
    booking.status = BookingStatus.change_pending
    booking.change_requested_by = "contractor"
    booking.change_requested_at = datetime.utcnow() - timedelta(hours=5)
    booking.pending_event_date = date.today() + timedelta(days=9)
    booking.pending_start_time = time(18)
    w.db.commit()
    res = w.as_(w.musician_user).post(f"/api/v1/bookings/{booking.id}/close-show", json={"rating": 5})
    assert res.status_code == 200, res.text
    assert (res.json()["status"], res.json()["pending_event_date"]) == ("completed", None)
    assert res.json()["date_changes"][0]["outcome"] == "expired"


# --- Doble clic y carreras ---


def test_doble_clic_no_repite_avisos(flow):
    w = flow.w
    booking = w.booking(days=20)
    first = flow.propose(booking)
    again = flow.propose(booking)
    assert again.status_code == 200
    seen = first.json()["change_requested_at"]
    assert again.json()["change_requested_at"] == seen
    assert flow.propose(booking, days=33).status_code == 409
    assert flow.propose(booking, "musician", 33).status_code == 409
    assert flow.decide(booking, "musician", True, seen).status_code == 200
    out = flow.decide(booking, "musician", True, seen)
    assert out.status_code == 200 and len(out.json()["date_changes"]) == 1
    for type_ in ("booking_reschedule_requested", "booking_reschedule_accepted"):
        assert len(flow.notes(w.client_user, type_)) == 1
    assert flow.withdraw(booking, "client").status_code == 409


def test_no_se_acepta_una_propuesta_distinta_a_la_vista(flow):
    booking = flow.w.booking(days=20)
    seen = flow.propose(booking, days=30).json()["change_requested_at"]
    flow.withdraw(booking, "client")
    flow.propose(booking, days=45)
    assert flow.decide(booking, "musician", True, seen).status_code == 409
    assert flow.w.get(booking)["event_date"] == day(20)


def test_cancelar_con_propuesta_abierta(flow):
    w = flow.w
    booking = w.booking(days=20)
    seen = flow.propose(booking, days=30).json()["change_requested_at"]
    out = flow.cancel(booking, "musician").json()
    assert (out["status"], out["pending_event_date"], out["event_date"]) == ("cancelled", None, day(20))
    assert out["date_changes"][0]["outcome"] == "cancelled"
    res = flow.decide(booking, "musician", True, seen)
    assert res.status_code == 409 and "cancelada" in res.json()["detail"]
    assert flow.withdraw(booking, "client").status_code == 409


def _at_once(flow, *jobs):
    """Ejecuta a la vez, cada una con su propia sesión: (función del endpoint, reserva, usuario, argumentos)."""
    from fastapi import HTTPException

    from app.db.session import SessionLocal
    from app.models.user import User

    barrier = Barrier(len(jobs))
    calls = [(fn, str(b.id), u.id, kw) for fn, b, u, kw in jobs]

    def run(call):
        fn, booking_id, user_id, kwargs = call
        with SessionLocal() as session:
            user = session.get(User, user_id)
            barrier.wait(timeout=10)
            try:
                fn(booking_id=booking_id, current_user=user, db=session, **kwargs)
                return 200
            except HTTPException as exc:
                session.rollback()
                return exc.status_code

    with ThreadPoolExecutor(len(jobs)) as pool:
        codes = list(pool.map(run, calls))
    flow.w.db.expire_all()
    return codes


def test_aceptar_retirar_y_cancelar_a_la_vez_deja_un_solo_resultado(flow):
    from app.api.v1.endpoints.booking_lifecycle import cancel_booking_change, decide_booking_change
    from app.api.v1.endpoints.bookings import cancel_booking
    from app.schemas.booking import BookingChangeDecision

    w = flow.w
    for _ in range(4):
        booking = w.booking(days=10)
        seen = flow.propose(booking, days=60).json()["change_requested_at"]
        accept, withdraw, cancel = _at_once(
            flow,
            (decide_booking_change, booking, w.musician_user,
             {"payload": BookingChangeDecision(accept=True, change_requested_at=seen)}),
            (cancel_booking_change, booking, w.client_user, {}),
            (cancel_booking, booking, w.client_user, {"payload": None}),
        )
        w.db.refresh(booking)
        outcomes = [c["outcome"] for c in booking.date_changes]
        assert cancel == 200 and booking.status == BookingStatus.cancelled
        assert len(outcomes) == 1 and booking.pending_event_date is None
        assert (outcomes == ["accepted"]) == (accept == 200)
        assert (outcomes == ["withdrawn"]) == (withdraw == 200)
        assert booking.cancellation_refund_percent == 50  # con la fecha original, gane quien gane


def test_dos_reservas_no_se_quedan_con_la_misma_fecha(flow):
    from app.api.v1.endpoints.booking_lifecycle import decide_booking_change
    from app.schemas.booking import BookingChangeDecision

    w = flow.w
    _user, second = w.make_musician("Banda Dos", user=w.musician_user)
    pair = [w.booking(days=20), w.booking(days=22, musician=second)]
    jobs = []
    for booking in pair:
        seen = flow.propose(booking, days=40).json()["change_requested_at"]
        jobs.append((decide_booking_change, booking, w.musician_user,
                     {"payload": BookingChangeDecision(accept=True, change_requested_at=seen)}))
    assert sorted(_at_once(flow, *jobs)) == [200, 400]


# --- Lo que depende de la fecha ---


def test_integrantes_vuelven_a_confirmar(flow):
    w = flow.w
    booking = w.booking(days=20)
    member_user, _ = w.make_musician("Trompetista")
    invites = {}
    for tag, status in (("si", "accepted"), ("no", "declined"), ("tal", "pending")):
        member = EnsembleMember(
            leader_user_id=w.musician_user.id, profile_id=w.musician.id, fullname=tag, email=f"{tag}-{booking.id}@t.com",
            member_user_id=member_user.id if tag == "si" else None, status=EnsembleMemberStatus.active)
        w.db.add(member)
        w.db.flush()
        invites[tag] = BookingMemberInvite(
            booking_id=booking.id, ensemble_member_id=member.id, status=BookingMemberInviteStatus(status),
            response_token=f"{tag}-{booking.id}", responded_at=datetime.utcnow(), invited_at=datetime.utcnow())
        w.db.add(invites[tag])
    w.db.commit()
    flow.move(booking, 30)
    w.db.expire_all()
    assert {t: i.status.value for t, i in invites.items()} == {"si": "pending", "no": "declined", "tal": "pending"}
    assert flow.notes(member_user, "booking_member_rescheduled")
    mails = w.db.query(EmailLog).filter(EmailLog.template_slug == "booking_member_reschedule").all()
    assert {m.recipient.split("-")[0] for m in mails if str(booking.id) in m.recipient} == {"si", "tal"}
    # El integrante no ve la negociación entre el líder y el cliente.
    seen = w.get(booking, member_user)
    assert (seen["event_date"], seen["date_changes"], seen["needs_musician_action"]) == (day(30), [], True)


def test_actualiza_google_calendar_con_la_nueva_hora(flow):
    booking = flow.w.booking(days=20, end=time(20), calendar_event_id="evt-1")
    with patch("app.services.calendar_service._patch_user_oauth_calendar_event", return_value=True) as patched:
        flow.move(booking, 30, start="23:00")
    body = patched.call_args.args[2]
    assert body["start"]["dateTime"].startswith(f"{day(30)}T23:00")
    assert body["end"]["dateTime"].startswith(f"{day(31)}T01:00")


def test_avisa_al_artista_si_su_google_calendar_esta_ocupado(flow):
    from app.services.calendar_service import BusyResult

    w = flow.w
    booking = w.booking(days=20, end=time(20))
    url = f"/api/v1/bookings/{booking.id}/reschedule-check"

    def check(user, days, start):
        return w.as_(user).get(url, params={"event_date": day(days), "start_time": start}).json()

    busy = BusyResult(connected=True, busy=[{"start": f"{day(30)}T18:30:00-05:00", "end": f"{day(30)}T19:00:00-05:00"}])
    with patch("app.services.calendar_service.get_busy_blocks", return_value=busy):
        assert (check(w.musician_user, 30, "18:00")["available"], check(w.musician_user, 30, "18:00")["google_busy"]) == (True, True)
        assert check(w.client_user, 30, "18:00")["google_busy"] is False
    # El evento de esta misma reserva no cuenta como ocupado.
    own = BusyResult(connected=True, busy=[{"start": f"{day(20)}T18:00:00-05:00", "end": f"{day(20)}T20:00:00-05:00"}])
    with patch("app.services.calendar_service.get_busy_blocks", return_value=own):
        assert check(w.musician_user, 20, "19:00")["google_busy"] is False


def test_el_contrato_lleva_constancia_sin_tocar_lo_firmado(flow):
    from app.services.booking_reschedule import date_change_certificate_lines
    from app.services.contract_pdf import render_contract_pdf_bytes

    w = flow.w
    booking = w.booking(days=20)
    assert date_change_certificate_lines(booking) == []
    flow.move(booking, 30)
    w.db.refresh(booking)
    lines = date_change_certificate_lines(booking)
    text = " ".join(lines)
    original = (now_peru().date() + timedelta(days=20)).strftime("%d/%m/%Y")
    assert "El cliente lo propuso" in text and "el músico lo aceptó" in text and f"original: {original}" in text
    assert render_contract_pdf_bytes(title="C", body="<p>x</p>", context={}, addendum_lines=lines).startswith(b"%PDF")


def test_el_enlace_y_la_pagina_de_invitados_muestran_la_nueva_fecha(flow):
    from app.models.booking_link import BookingLink, BookingLinkStatus

    w = flow.w
    booking = w.booking(days=20, share_enabled=True, share_token=f"s-{uuid4().hex}")
    link = BookingLink(
        token=uuid4().hex, musician_id=w.musician.id, price=600, event_date=booking.event_date,
        start_time=booking.start_time, booking_id=booking.id, status=BookingLinkStatus.completed,
        expires_at=datetime.utcnow() + timedelta(hours=1))
    w.db.add(link)
    w.db.commit()
    flow.move(booking, 30)
    w.db.refresh(link)
    assert link.event_date.isoformat() == day(30)
    w.client.cookies.clear()
    res = w.client.get(f"/api/v1/public/share/{booking.share_token}")
    assert res.status_code == 200, res.text
    assert res.json()["event_date"] == day(30)
