"""Reprogramar una reserva pagada: una parte propone fecha y hora, la otra acepta.

Usa el mismo mecanismo de cambios pendientes de la reserva (`change_pending`, `clear_pending_changes`).
Mientras la propuesta está abierta manda la fecha vigente: si llega la hora del show, la propuesta vence sola.
El pago no se toca y el reembolso por cancelación se cuenta siempre con la fecha original.
"""

from __future__ import annotations

import logging
from datetime import date, datetime, time, timedelta, timezone

from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.core.timezone import clock_12h, PERU_TIMEZONE, combine_peru_datetime, now_peru
from app.models.booking import Booking, BookingStatus
from app.models.contractor_profile import ContractorProfile
from app.models.musician_profile import MusicianProfile
from app.models.user import User, UserRole
from app.services.booking_lifecycle import (
    apply_pending_changes,
    booking_facts,
    clear_pending_changes,
    date_proposal_expires_at,
    is_date_proposal_expired,
    is_pre_event,
)

logger = logging.getLogger(__name__)

MAX_DAYS_AHEAD = 730

ROLE_LABEL = {"contractor": "El cliente", "musician": "El músico"}


def _naive_utc(value: datetime) -> datetime:
    return value.astimezone(timezone.utc).replace(tzinfo=None) if value.tzinfo else value


def _parties(db: Session, booking: Booking) -> dict[str, User | None]:
    return {
        "musician": (
            db.query(User)
            .join(MusicianProfile, MusicianProfile.user_id == User.id)
            .filter(MusicianProfile.id == booking.musician_id)
            .first()
        ),
        "contractor": (
            db.query(User)
            .join(ContractorProfile, ContractorProfile.user_id == User.id)
            .filter(ContractorProfile.id == booking.contractor_id)
            .first()
        ),
    }


def lock_booking(db: Session, booking: Booking) -> None:
    db.refresh(booking, with_for_update=True)
    # Los datos calculados antes del candado pueden estar viejos.
    booking.__dict__.pop("_facts", None)


def _lock_person_calendar(db: Session, booking: Booking) -> None:
    """Serializa con otras reservas de la persona, en cualquiera de sus perfiles."""
    owner = db.query(MusicianProfile.user_id).filter(MusicianProfile.id == booking.musician_id).scalar()
    (
        db.query(MusicianProfile.id)
        .filter(MusicianProfile.user_id == owner)
        .order_by(MusicianProfile.id)
        .with_for_update()
        .all()
    )


def format_schedule(event_date: date, start: time, end: time | None = None) -> str:
    text = f"{event_date.strftime('%d/%m/%Y')}, {clock_12h(start)}"
    return f"{text} a {clock_12h(end)}" if end else text


def refund_note(booking: Booking) -> str:
    original = booking.original_event_date or booking.event_date
    return (
        "El pago se mantiene igual. Si después el cliente cancela, los días de anticipación para el reembolso "
        f"se cuentan con la fecha original: {original.strftime('%d/%m/%Y')}. Pasada esa fecha ya no hay reembolso."
    )


def resolve_end_time(booking: Booking, start: time, end: time | None) -> time | None:
    """Sin hora de fin se conserva la duración vigente."""
    if end is not None or booking.end_time is None:
        return end
    base = date(2000, 1, 1)
    length = datetime.combine(base, booking.end_time) - datetime.combine(base, booking.start_time)
    if length <= timedelta(0):
        length += timedelta(days=1)
    return (datetime.combine(base, start) + length).time()


def why_not_reschedulable(booking: Booking) -> str | None:
    """Motivo por el que hoy no se puede cambiar la fecha, o None. No mira si ya hay una propuesta."""
    if booking.status == BookingStatus.cancelled:
        return "La reserva fue cancelada."
    if booking.status not in (BookingStatus.payment_retained, BookingStatus.change_pending):
        return "Solo puedes reprogramar una reserva pagada cuyo show no ha empezado."
    if not is_pre_event(booking):
        return "Ya no se puede reprogramar: el show ya empezó."
    facts = booking_facts(booking)
    if facts.complaint_status is not None or facts.in_mediation:
        return "No se puede reprogramar mientras hay un reclamo en revisión."
    if facts.refunded or facts.released > 0 or booking.cancellation_refund_status not in (None, "none"):
        return "No se puede reprogramar: el pago de esta reserva ya se está devolviendo o ya se entregó."
    return None


def assert_new_schedule(
    db: Session, booking: Booking, event_date: date, start: time, end: time | None, *, by_musician: bool
) -> None:
    from app.services.availability_match import assert_musician_available

    begins = combine_peru_datetime(event_date, start)
    if begins <= now_peru():
        raise HTTPException(400, "Elige una fecha y hora que todavía no hayan pasado.")
    if event_date > now_peru().date() + timedelta(days=MAX_DAYS_AHEAD):
        raise HTTPException(400, "Elige una fecha dentro de los próximos dos años.")
    if end is not None:
        minutes = (end.hour * 60 + end.minute) - (start.hour * 60 + start.minute)
        if minutes == 0:
            raise HTTPException(400, "La hora de fin no puede ser igual a la de inicio.")
        if minutes < 0 and minutes + 24 * 60 > 12 * 60:
            raise HTTPException(400, "Revisa la hora de fin: el show duraría más de 12 horas.")
    if (event_date, start, end) == (booking.event_date, booking.start_time, booking.end_time):
        raise HTTPException(400, "Elige una fecha u hora distinta a la actual.")
    assert_musician_available(
        db,
        booking.musician_id,
        event_date,
        start,
        end_time=end,
        exclude_booking_id=booking.id,
        respect_published_hours=not by_musician,
    )


def check_schedule(
    db: Session, booking: Booking, viewer: User, event_date: date, start: time, end: time | None
) -> dict:
    """Disponibilidad de una fecha antes de enviarla. No guarda nada."""
    from app.services.availability_match import outside_published_hours

    end = resolve_end_time(booking, start, end)
    reason = why_not_reschedulable(booking)
    if reason is None:
        try:
            assert_new_schedule(db, booking, event_date, start, end, by_musician=viewer.role == UserRole.musician)
        except HTTPException as exc:
            reason = str(exc.detail)
    return {
        "available": reason is None,
        "reason": reason,
        "event_date": event_date,
        "start_time": start,
        "end_time": end,
        "google_busy": (
            viewer.role == UserRole.musician
            and reason is None
            and _google_busy(viewer, booking, event_date, start, end)
        ),
        "outside_hours": (
            viewer.role == UserRole.musician
            and outside_published_hours(db, booking.musician_id, event_date, start) is not None
        ),
    }


def _google_busy(user: User, booking: Booking, event_date: date, start: time, end: time | None) -> bool:
    """Solo avisa al artista: la decisión sigue siendo suya. No cuenta el evento de esta misma reserva."""
    from app.services.booking_lifecycle import booking_event_datetime, booking_event_end_datetime
    from app.services.calendar_service import get_busy_blocks

    begins = combine_peru_datetime(event_date, start)
    ends = combine_peru_datetime(event_date, end) if end else begins + timedelta(hours=2)
    if ends <= begins:
        ends += timedelta(days=1)
    own = (booking_event_datetime(booking), booking_event_end_datetime(booking))
    try:
        blocks = get_busy_blocks(user, begins.replace(tzinfo=None), ends.replace(tzinfo=None)).busy
        for block in blocks:
            b_start = datetime.fromisoformat(block["start"].replace("Z", "+00:00")).astimezone(PERU_TIMEZONE)
            b_end = datetime.fromisoformat(block["end"].replace("Z", "+00:00")).astimezone(PERU_TIMEZONE)
            b_start, b_end = max(b_start, begins), min(b_end, ends)
            if b_start < b_end and not (own[0] <= b_start and b_end <= own[1]):
                return True
    except Exception:  # noqa: BLE001 - Google caído no impide reprogramar
        logger.warning("No se pudo consultar Google Calendar al reprogramar")
    return False


# --- Pasos -------------------------------------------------------------------


def propose(
    db: Session,
    booking: Booking,
    actor: User,
    *,
    event_date: date,
    start_time: time,
    end_time: time | None,
    notes: str | None,
) -> Booking:
    role = actor.role.value
    expire_date_proposals(db, [booking])
    lock_booking(db, booking)
    reason = why_not_reschedulable(booking)
    if reason:
        raise HTTPException(400, reason)
    end_time = resolve_end_time(booking, start_time, end_time)

    if booking.status == BookingStatus.change_pending:
        same = (booking.pending_event_date, booking.pending_start_time, booking.pending_end_time) == (
            event_date,
            start_time,
            end_time,
        )
        if booking.change_requested_by == role and same:
            db.commit()  # Doble clic: la propuesta ya está enviada.
            return booking
        raise HTTPException(
            409, "Ya hay un cambio por responder en esta reserva. Resuélvanlo antes de proponer otra fecha."
        )

    _lock_person_calendar(db, booking)
    assert_new_schedule(db, booking, event_date, start_time, end_time, by_musician=role == "musician")

    clear_pending_changes(booking)
    booking.pending_event_date = event_date
    booking.pending_start_time = start_time
    booking.pending_end_time = end_time
    booking.pending_change_notes = (notes or "").strip() or None
    booking.change_requested_by = role
    booking.change_requested_at = datetime.utcnow()
    booking.status = BookingStatus.change_pending

    deadline = date_proposal_expires_at(booking).astimezone(PERU_TIMEZONE)
    before = format_schedule(booking.event_date, booking.start_time, booking.end_time)
    after = format_schedule(event_date, start_time, end_time)
    other = "contractor" if role == "musician" else "musician"
    limit = f"{deadline.strftime('%d/%m/%Y')} a las {clock_12h(deadline)}"
    _commit_and_notify(
        db,
        booking,
        type="booking_reschedule_requested",
        before=before,
        after=after,
        messages={
            other: (
                "Te proponen otra fecha",
                f"{ROLE_LABEL[role]} propone cambiar el show del {before} al {after}. Responde hasta el {limit}.",
            ),
            role: (
                "Enviaste una propuesta de fecha",
                f"Propusiste cambiar el show del {before} al {after}. La otra parte puede responder hasta el {limit}. "
                "Mientras tanto sigue vigente la fecha actual.",
            ),
        },
        read_by=actor,
    )
    return booking


def _closed_outcome(booking: Booking, requested_at: datetime | None) -> str | None:
    """Cómo terminó esa propuesta (o la última, si no se indica cuál)."""
    changes = booking.date_changes or []
    if requested_at is None:
        return changes[-1]["outcome"] if changes else None
    wanted = _naive_utc(requested_at)
    for change in reversed(changes):
        if _naive_utc(datetime.fromisoformat(change["requested_at"])) == wanted:
            return change["outcome"]
    return None


_CLOSED_MESSAGE = {
    "accepted": "Esta propuesta ya fue aceptada: la nueva fecha está vigente.",
    "rejected": "Esta propuesta ya fue rechazada.",
    "withdrawn": "La otra parte retiró esta propuesta.",
    "expired": "Esta propuesta venció sin respuesta. Sigue vigente la fecha actual.",
    "cancelled": "La reserva fue cancelada.",
}


def _raise_closed(booking: Booking, outcome: str | None) -> None:
    raise HTTPException(
        409, _CLOSED_MESSAGE.get(outcome or "", "Ya no hay una propuesta de fecha por responder. Actualiza la página.")
    )


def _is_open_proposal(booking: Booking, requested_at: datetime | None) -> bool:
    if booking.status != BookingStatus.change_pending or booking.pending_event_date is None:
        return False
    return requested_at is None or _naive_utc(booking.change_requested_at) == _naive_utc(requested_at)


def decide(
    db: Session, booking: Booking, actor: User, *, accept: bool, requested_at: datetime | None
) -> Booking:
    role = actor.role.value
    expire_date_proposals(db, [booking])
    lock_booking(db, booking)

    if not _is_open_proposal(booking, requested_at):
        outcome = _closed_outcome(booking, requested_at)
        if booking.status == BookingStatus.cancelled:
            outcome = "cancelled"
        elif requested_at is not None and outcome == ("accepted" if accept else "rejected"):
            db.commit()  # Doble clic: ya quedó hecho.
            return booking
        _raise_closed(booking, outcome)
    if requested_at is None:
        # La respuesta debe decir a qué propuesta responde: pudo cambiar mientras la persona miraba la pantalla.
        raise HTTPException(400, "Actualiza la página para ver la propuesta vigente antes de responder.")
    if booking.change_requested_by == role:
        raise HTTPException(403, "Tu propuesta la responde la otra parte. Si cambiaste de idea, retírala.")

    before = format_schedule(booking.event_date, booking.start_time, booking.end_time)
    after = format_schedule(booking.pending_event_date, booking.pending_start_time, booking.pending_end_time)
    proposer = booking.change_requested_by

    if not accept:
        clear_pending_changes(booking, outcome="rejected")
        booking.status = BookingStatus.payment_retained
        _commit_and_notify(
            db,
            booking,
            type="booking_reschedule_rejected",
            before=before,
            after=after,
            messages={
                proposer: (
                    "No aceptaron la nueva fecha",
                    f"{ROLE_LABEL[role]} no aceptó el {after}. El show sigue para el {before}.",
                ),
                role: (
                    "Rechazaste la nueva fecha",
                    f"No aceptaste el {after}. El show sigue para el {before}.",
                ),
            },
            read_by=actor,
        )
        return booking

    reason = why_not_reschedulable(booking)
    if reason:
        raise HTTPException(400, reason)
    _lock_person_calendar(db, booking)
    try:
        assert_new_schedule(
            db, booking, booking.pending_event_date, booking.pending_start_time, booking.pending_end_time,
            by_musician=True,  # o la propuso el músico, o la está aceptando
        )
    except HTTPException as exc:
        raise HTTPException(
            exc.status_code, f"{exc.detail} Pueden rechazar esta propuesta y elegir otra fecha."
        ) from exc

    apply_pending_changes(booking)
    booking.status = BookingStatus.payment_retained
    booking.__dict__.pop("_facts", None)
    _sync_links(db, booking)
    member_mail = _reset_member_invites(db, booking, before)
    _commit_and_notify(
        db,
        booking,
        type="booking_reschedule_accepted",
        before=before,
        after=after,
        messages={
            proposer: ("Aceptaron la nueva fecha", f"{ROLE_LABEL[role]} aceptó: el show pasa del {before} al {after}."),
            role: ("Nueva fecha confirmada", f"Aceptaste el cambio: el show pasa del {before} al {after}."),
        },
        read_by=actor,
    )
    _send_member_mail(db, booking, member_mail, before, after)

    from app.services.calendar_service import update_booking_calendar_event

    update_booking_calendar_event(db, booking)
    return booking


def withdraw(db: Session, booking: Booking, actor: User) -> Booking:
    role = actor.role.value
    expire_date_proposals(db, [booking])
    lock_booking(db, booking)
    if not _is_open_proposal(booking, None):
        outcome = _closed_outcome(booking, None)
        last = (booking.date_changes or [{}])[-1]
        if booking.status != BookingStatus.cancelled and outcome == "withdrawn" and last.get("requested_by") == role:
            db.commit()  # Doble clic: ya quedó retirada.
            return booking
        _raise_closed(booking, "cancelled" if booking.status == BookingStatus.cancelled else outcome)
    if booking.change_requested_by != role:
        raise HTTPException(403, "Solo quien propuso la fecha puede retirarla.")

    before = format_schedule(booking.event_date, booking.start_time, booking.end_time)
    after = format_schedule(booking.pending_event_date, booking.pending_start_time, booking.pending_end_time)
    clear_pending_changes(booking, outcome="withdrawn")
    booking.status = BookingStatus.payment_retained
    other = "contractor" if role == "musician" else "musician"
    _commit_and_notify(
        db,
        booking,
        type="booking_reschedule_withdrawn",
        before=before,
        after=after,
        messages={
            other: (
                "Retiraron la propuesta de fecha",
                f"{ROLE_LABEL[role]} retiró su propuesta del {after}. El show sigue para el {before}.",
            ),
            role: (
                "Retiraste tu propuesta de fecha",
                f"Retiraste la propuesta del {after}. El show sigue para el {before}.",
            ),
        },
        read_by=actor,
    )
    return booking


def expire_date_proposals(db: Session, bookings: list[Booking], *, commit: bool = True) -> None:
    """Cierra las propuestas sin respuesta al detectarlas (no hay tareas programadas). Sigue la fecha vigente."""
    stale_ids = [b.id for b in bookings if is_date_proposal_expired(b)]
    if not stale_ids:
        return
    by_id = {b.id: b for b in bookings}
    expired: list[tuple[Booking, str, str]] = []
    for booking_id in sorted(stale_ids, key=str):
        booking = by_id[booking_id]
        lock_booking(db, booking)
        # Otra pantalla pudo cerrarla mientras se esperaba el candado.
        if not is_date_proposal_expired(booking):
            continue
        before = format_schedule(booking.event_date, booking.start_time, booking.end_time)
        after = format_schedule(booking.pending_event_date, booking.pending_start_time, booking.pending_end_time)
        clear_pending_changes(booking, outcome="expired")
        booking.status = BookingStatus.payment_retained
        expired.append((booking, before, after))
    if commit:
        db.commit()
    else:
        db.flush()
    for booking, before, after in expired:
        text = (
            "La propuesta de fecha venció",
            f"Nadie respondió la propuesta del {after}. El show sigue para el {before}.",
        )
        _notify(
            db,
            booking,
            type="booking_reschedule_expired",
            before=before,
            after=after,
            messages={"musician": text, "contractor": text},
        )
    if commit:
        db.commit()
        for booking, _before, _after in expired:
            db.refresh(booking)


# --- Avisos ------------------------------------------------------------------


def _commit_and_notify(db: Session, booking: Booking, *, read_by: User, **kwargs) -> None:
    from app.services.booking_notifications import mark_booking_notifications_read

    mark_booking_notifications_read(
        db, user_id=read_by.id, booking_id=booking.id, types=("booking_reschedule_requested",)
    )
    # Primero queda firme el cambio y se suelta el candado; recién después salen los correos.
    db.commit()
    _notify(db, booking, **kwargs)
    # Quien acaba de actuar ya lo vio en pantalla: su aviso queda en el historial, sin contar como nuevo.
    mark_booking_notifications_read(db, user_id=read_by.id, booking_id=booking.id, types=(kwargs["type"],))
    db.commit()
    db.refresh(booking)


def _notify(
    db: Session,
    booking: Booking,
    *,
    type: str,
    before: str,
    after: str,
    messages: dict[str, tuple[str, str]],
) -> None:
    from app.services.booking_notifications import notify_user

    parties = _parties(db, booking)
    note = refund_note(booking)
    for role, (title, message) in messages.items():
        user = parties.get(role)
        if user is None:
            continue
        notify_user(db, user=user, type=type, title=title, message=message, booking_id=str(booking.id))
        _send_party_mail(db, booking, user, title=title, message=message, before=before, after=after, note=note)


def _booking_url(user: User, booking: Booking) -> str:
    from app.core.config import settings

    base = settings.FRONTEND_URL.rstrip("/")
    path = f"/{'musician' if user.role == UserRole.musician else 'contractor'}/bookings/{booking.id}"
    if user.role == UserRole.contractor and not user.password_hash:
        from app.core.jwt import create_magic_token

        token = create_magic_token(subject=str(user.id), redirect_to=path, version=user.token_version or 0)
        return f"{base}/api/v1/auth/magic-link/login?token={token}"
    return f"{base}{path}"


def _send_party_mail(
    db: Session, booking: Booking, user: User, *, title: str, message: str, before: str, after: str, note: str
) -> None:
    from app.services.email.defaults import APP_NAME
    from app.services.email.service import send_templated_email

    if not user.email or user.email.endswith("@guest.local"):
        return
    try:
        send_templated_email(
            db,
            slug="booking_reschedule",
            to=user.email,
            context={
                "user_name": user.fullname or "Usuario",
                "headline": title,
                "message": message,
                "event_type": booking.event_type or "Presentación",
                "current_schedule": before,
                "proposed_schedule": after,
                "refund_note": note,
                "action_url": _booking_url(user, booking),
                "app_name": APP_NAME,
            },
            user_id=user.id,
            meta={"booking_id": str(booking.id)},
        )
    except Exception:  # noqa: BLE001 - un correo fallido no deshace el cambio
        logger.exception("No se pudo enviar el correo de reprogramación de la reserva %s", booking.id)


def _sync_links(db: Session, booking: Booking) -> None:
    """El enlace con el que se contrató muestra la misma fecha que la reserva."""
    from app.models.booking_link import BookingLink

    db.query(BookingLink).filter(BookingLink.booking_id == booking.id).update(
        {
            BookingLink.event_date: booking.event_date,
            BookingLink.start_time: booking.start_time,
            BookingLink.end_time: booking.end_time,
        },
        synchronize_session=False,
    )


def _reset_member_invites(db: Session, booking: Booking, before: str) -> list[tuple]:
    """La confirmación de cada integrante era para la fecha anterior: se les vuelve a pedir."""
    from app.models.ensemble_member import BookingMemberInvite, BookingMemberInviteStatus
    from app.services.booking_notifications import notify_user
    from app.services.ensemble_members import _hash_setup_token, booking_respond_url, new_token

    after = format_schedule(booking.event_date, booking.start_time, booking.end_time)
    pending_mail: list[tuple] = []
    invites = (
        db.query(BookingMemberInvite)
        .filter(
            BookingMemberInvite.booking_id == booking.id,
            BookingMemberInvite.status != BookingMemberInviteStatus.declined,
        )
        .all()
    )
    for invite in invites:
        member = invite.ensemble_member
        if member is None:
            continue
        token = new_token()
        invite.status = BookingMemberInviteStatus.pending
        invite.responded_at = None
        invite.response_token = _hash_setup_token(token)
        invite.invited_at = datetime.utcnow()
        user = db.get(User, member.member_user_id) if member.member_user_id else None
        if user is not None:
            notify_user(
                db,
                user=user,
                type="booking_member_rescheduled",
                title="Cambió la fecha de un show",
                message=f"{booking.event_type} pasa del {before} al {after}. Confirma si puedes ir.",
                booking_id=str(booking.id),
            )
        if member.email:
            pending_mail.append((member, booking_respond_url(token)))
    return pending_mail


def _send_member_mail(db: Session, booking: Booking, mail: list[tuple], before: str, after: str) -> None:
    from app.services.email.defaults import APP_NAME
    from app.services.email.service import send_templated_email

    profile = db.get(MusicianProfile, booking.musician_id)
    for member, url in mail:
        try:
            send_templated_email(
                db,
                slug="booking_member_reschedule",
                to=member.email,
                context={
                    "member_name": member.fullname or "",
                    "leader_name": (profile.stage_name if profile else None) or "Tu agrupación",
                    "event_type": booking.event_type or "Presentación",
                    "current_schedule": before,
                    "proposed_schedule": after,
                    "event_location": ", ".join(
                        p for p in (booking.location_address, booking.location_city) if p
                    )
                    or "Por confirmar",
                    "action_url": url,
                    "app_name": APP_NAME,
                },
                user_id=member.member_user_id,
                meta={"booking_id": str(booking.id)},
            )
        except Exception:  # noqa: BLE001
            logger.exception("No se pudo avisar a un integrante el cambio de fecha de %s", booking.id)
    if mail:
        db.commit()


def date_change_certificate_lines(booking: Booking) -> list[str]:
    """Constancia que acompaña al contrato: el texto firmado no se modifica."""
    accepted = [c for c in (booking.date_changes or []) if c.get("outcome") == "accepted"]
    if not accepted or booking.original_event_date is None:
        return []

    def schedule(change: dict, side: str) -> str:
        end = change.get(f"{side}_end")
        return format_schedule(
            date.fromisoformat(change[f"{side}_date"]),
            time.fromisoformat(change[f"{side}_start"]),
            time.fromisoformat(end) if end else None,
        )

    def stamp(value: str) -> str:
        local = datetime.fromisoformat(value).astimezone(PERU_TIMEZONE)
        return f"{local:%d/%m/%Y} {clock_12h(local)}"

    lines = ["<b>Constancia de cambio de fecha</b>"]
    for change in accepted:
        proposer = change.get("requested_by")
        accepter = "contractor" if proposer == "musician" else "musician"
        lines.append(
            f"Del {schedule(change, 'from')} al {schedule(change, 'to')}. "
            f"{ROLE_LABEL.get(proposer, 'Una parte')} lo propuso el {stamp(change['requested_at'])} y "
            f"{ROLE_LABEL[accepter].lower()} lo aceptó el {stamp(change['decided_at'])} (hora Perú)."
        )
    lines.append(
        f"Fecha vigente: {format_schedule(booking.event_date, booking.start_time, booking.end_time)}. "
        "El precio y las demás condiciones no cambian. Los días de anticipación para un reembolso se cuentan "
        f"con la fecha original: {booking.original_event_date.strftime('%d/%m/%Y')}."
    )
    return lines
