"""Match booking date/time against musician weekly availability slots.

day_of_week convention (aligned with the musician wizard / JS Date.getDay):
0 = Domingo, 1 = Lunes, ..., 6 = Sábado.
"""

from __future__ import annotations

from datetime import date, time, timedelta

from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.core.timezone import clock_12h
from app.models.booking import Booking, BookingStatus
from app.models.ensemble_member import BookingMemberInvite, BookingMemberInviteStatus, EnsembleMember
from app.models.musician_availability import MusicianAvailability
from app.models.musician_profile import MusicianProfile

ACTIVE_OVERLAP_STATUSES = (
    BookingStatus.payment_retained,
    BookingStatus.change_pending,
    BookingStatus.in_progress,
    BookingStatus.payment_released,
)

DEFAULT_BOOKING_DURATION_MINUTES = 120

DAY_LABELS = (
    "Domingo",
    "Lunes",
    "Martes",
    "Miércoles",
    "Jueves",
    "Viernes",
    "Sábado",
)


def to_stored_day_of_week(event_date: date) -> int:
    """Python Monday=0 → stored Sunday=0."""
    return (event_date.weekday() + 1) % 7


def list_musician_slots(db: Session, musician_id) -> list[MusicianAvailability]:
    return (
        db.query(MusicianAvailability)
        .filter(MusicianAvailability.musician_id == musician_id)
        .order_by(
            MusicianAvailability.day_of_week,
            MusicianAvailability.start_time,
        )
        .all()
    )


def format_time(value: time) -> str:
    return clock_12h(value)


def slot_minutes(slot: MusicianAvailability) -> tuple[int, int]:
    """Franja en minutos desde la medianoche de su día. «20:00–02:00» termina al día siguiente."""
    begin = slot.start_time.hour * 60 + slot.start_time.minute
    finish = slot.end_time.hour * 60 + slot.end_time.minute
    return begin, finish if finish > begin else finish + 24 * 60


def matching_slots(
    slots: list[MusicianAvailability],
    event_date: date,
    start_time: time | None = None,
) -> list[MusicianAvailability]:
    dow = to_stored_day_of_week(event_date)
    day_slots = [slot for slot in slots if slot.day_of_week == dow]
    if start_time is None:
        return day_slots
    minute = start_time.hour * 60 + start_time.minute
    covering = [slot for slot in day_slots if slot_minutes(slot)[0] <= minute < slot_minutes(slot)[1]]
    # La madrugada puede pertenecer a la franja que empezó el día anterior.
    previous = (dow - 1) % 7
    covering += [slot for slot in slots if slot.day_of_week == previous and minute + 24 * 60 < slot_minutes(slot)[1]]
    return covering


def _interval_minutes(start_time: time, end_time: time | None = None) -> tuple[int, int]:
    start_min = start_time.hour * 60 + start_time.minute
    if end_time is not None:
        end_min = end_time.hour * 60 + end_time.minute
        if end_min <= start_min:
            end_min += 24 * 60
    else:
        end_min = start_min + DEFAULT_BOOKING_DURATION_MINUTES
    return start_min, end_min


def _person_scope(db: Session, musician_id) -> tuple[list, object | None]:
    """Los perfiles de la persona dueña de este perfil y su id de cuenta.

    La agenda es de la persona: una fecha ocupada en un perfil queda ocupada en todos los demás.
    """
    from uuid import UUID

    user_id = db.query(MusicianProfile.user_id).filter(MusicianProfile.id == musician_id).scalar()
    if not isinstance(user_id, UUID):
        return [musician_id], None
    ids = [pid for (pid,) in db.query(MusicianProfile.id).filter(MusicianProfile.user_id == user_id).all()]
    return (ids or [musician_id]), user_id


def busy_intervals_by_musician(
    db: Session,
    musicians: list[MusicianProfile],
    event_date: date,
) -> dict:
    """Horas ocupadas de cada músico en una fecha, en minutos desde la medianoche de ese día.

    Mismo criterio que `assert_no_booking_overlap` (todos los perfiles de la persona y los eventos de otros
    grupos que aceptó), pero en lote para que la búsqueda no haga consultas por cada resultado.
    """
    user_by_musician = {m.id: m.user_id for m in musicians}
    user_ids = {uid for uid in user_by_musician.values() if uid is not None}
    if not user_ids:
        return {}
    days = [event_date + timedelta(days=offset) for offset in (-1, 0, 1)]
    busy_by_user: dict = {}

    def _add(user_id, row_date: date, start: time, end: time | None) -> None:
        if start is None:
            return
        offset = (row_date - event_date).days * 24 * 60
        begin, finish = _interval_minutes(start, end)
        busy_by_user.setdefault(user_id, []).append((begin + offset, finish + offset))

    own = (
        db.query(MusicianProfile.user_id, Booking.event_date, Booking.start_time, Booking.end_time)
        .join(Booking, Booking.musician_id == MusicianProfile.id)
        .filter(
            MusicianProfile.user_id.in_(user_ids),
            Booking.event_date.in_(days),
            Booking.status.in_(ACTIVE_OVERLAP_STATUSES),
        )
        .all()
    )
    convoked = (
        db.query(EnsembleMember.member_user_id, Booking.event_date, Booking.start_time, Booking.end_time)
        .join(BookingMemberInvite, BookingMemberInvite.ensemble_member_id == EnsembleMember.id)
        .join(Booking, Booking.id == BookingMemberInvite.booking_id)
        .filter(
            EnsembleMember.member_user_id.in_(user_ids),
            BookingMemberInvite.status == BookingMemberInviteStatus.accepted,
            Booking.event_date.in_(days),
            Booking.status.in_(ACTIVE_OVERLAP_STATUSES),
        )
        .all()
    )
    for row in [*own, *convoked]:
        _add(*row)
    return {mid: busy_by_user.get(uid, []) for mid, uid in user_by_musician.items()}


# Sin horario publicado se asume que el músico podría tocar entre las 8:00 y las 23:00.
DEFAULT_DAY_WINDOW = (8 * 60, 23 * 60)


def is_free_on_date(
    day_slots: list[MusicianAvailability],
    busy: list[tuple[int, int]],
    *,
    start_time: time | None = None,
    earliest_minute: int = 0,
) -> bool:
    """Si el músico puede atender esa fecha.

    Con hora: que un show de 2 h desde esa hora no choque. Sin hora: que quede al menos un inicio posible,
    dentro de su horario, con 2 h seguidas libres. Un show a otra hora del día no lo saca de la búsqueda.
    """
    duration = DEFAULT_BOOKING_DURATION_MINUTES

    def _fits(start: int) -> bool:
        return start >= earliest_minute and all(
            start + duration <= begin or finish <= start for begin, finish in busy
        )

    if start_time is not None:
        return _fits(_interval_minutes(start_time)[0])

    windows = [slot_minutes(s) for s in day_slots] or [DEFAULT_DAY_WINDOW]
    for begin, finish in windows:
        starts = [max(begin, earliest_minute), *(end for _, end in busy)]
        if any(begin <= start < finish and _fits(start) for start in starts):
            return True
    return False


def assert_no_booking_overlap(
    db: Session,
    musician_id,
    event_date: date,
    start_time: time,
    end_time: time | None = None,
    *,
    exclude_booking_id=None,
    for_musician: bool = False,
) -> None:
    """Que la hora no choque con otro show. `for_musician`: quien lee el aviso es el propio músico."""
    who = "Ya tienes" if for_musician else "El músico ya tiene"
    profile_ids, user_id = _person_scope(db, musician_id)
    convoked_ids: set = set()
    nearby_days = [
        event_date - timedelta(days=1),
        event_date,
        event_date + timedelta(days=1),
    ]
    query = db.query(Booking).filter(
        Booking.musician_id.in_(profile_ids),
        Booking.event_date.in_(nearby_days),
        Booking.status.in_(ACTIVE_OVERLAP_STATUSES),
    )
    if exclude_booking_id is not None:
        query = query.filter(Booking.id != exclude_booking_id)

    existing_bookings = query.all()
    if not isinstance(existing_bookings, list):
        return

    # También ocupan la agenda los eventos de otros grupos a los que la persona aceptó ir como integrante.
    if user_id is not None:
        convoked = (
            db.query(Booking)
            .join(BookingMemberInvite, BookingMemberInvite.booking_id == Booking.id)
            .join(EnsembleMember, EnsembleMember.id == BookingMemberInvite.ensemble_member_id)
            .filter(
                EnsembleMember.member_user_id == user_id,
                BookingMemberInvite.status == BookingMemberInviteStatus.accepted,
                Booking.musician_id.notin_(profile_ids),
                Booking.event_date.in_(nearby_days),
                Booking.status.in_(ACTIVE_OVERLAP_STATUSES),
            )
        )
        if exclude_booking_id is not None:
            convoked = convoked.filter(Booking.id != exclude_booking_id)
        convoked_rows = convoked.all()
        convoked_ids = {b.id for b in convoked_rows}
        existing_bookings = [*existing_bookings, *convoked_rows]

    req_start, req_end = _interval_minutes(start_time, end_time)
    for other in existing_bookings:
        if not isinstance(other, Booking) or not getattr(other, "start_time", None):
            continue
        other_start, other_end = _interval_minutes(other.start_time, getattr(other, "end_time", None))
        other_date = getattr(other, "event_date", None)
        if isinstance(other_date, date):
            day_offset_min = (other_date - event_date).days * 24 * 60
            other_start += day_offset_min
            other_end += day_offset_min
        if req_start < other_end and other_start < req_end:
            raise HTTPException(
                400,
                f"{who} un compromiso como integrante en ese horario."
                if getattr(other, "id", None) in convoked_ids
                else f"{who} una reserva a esa hora.",
            )


def assert_musician_available(
    db: Session,
    musician_id,
    event_date: date,
    start_time: time,
    end_time: time | None = None,
    *,
    exclude_booking_id=None,
    respect_published_hours: bool = True,
) -> None:
    """Que no choque con otro show y, si la hora la elige el cliente, que esté dentro del horario publicado.

    Cuando es el propio músico quien registra, cotiza o acepta esa hora, su horario publicado no lo limita.
    """
    assert_no_booking_overlap(
        db,
        musician_id,
        event_date,
        start_time,
        end_time=end_time,
        exclude_booking_id=exclude_booking_id,
        for_musician=not respect_published_hours,
    )

    if not respect_published_hours:
        return
    reason = outside_published_hours(db, musician_id, event_date, start_time)
    if reason:
        raise HTTPException(400, reason)


def outside_published_hours(db: Session, musician_id, event_date: date, start_time: time) -> str | None:
    """Por qué esa hora queda fuera del horario publicado, o None si está dentro."""
    slots = list_musician_slots(db, musician_id)
    if not slots:
        # El músico no tiene franjas restringidas publicadas; disponibilidad abierta sujeta a confirmación en cotización.
        return None
    if matching_slots(slots, event_date, start_time):
        return None

    day_slots = matching_slots(slots, event_date)
    if not day_slots:
        labels = sorted({DAY_LABELS[s.day_of_week] for s in slots})
        return f"El músico no está disponible ese día. Días disponibles: {', '.join(labels)}."

    windows = ", ".join(f"{format_time(s.start_time)} a {format_time(s.end_time)}" for s in day_slots)
    return f"La hora está fuera de la disponibilidad del músico ({windows})."
