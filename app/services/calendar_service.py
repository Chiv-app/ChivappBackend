from dataclasses import dataclass, field
import base64
import hashlib
import html
import logging
import os
import json
from datetime import date, datetime, time, timedelta
from typing import Any

from cryptography.fernet import Fernet, InvalidToken
from google.oauth2 import service_account
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

from app.core.config import settings
from app.core.timezone import combine_peru_datetime

logger = logging.getLogger(__name__)

# Estados de la reserva en los que tiene sentido agendarla (pago retenido o más adelante, sin cancelar).
CALENDAR_SYNC_STATUS_NAMES = ("payment_retained", "change_pending", "in_progress", "payment_released")

SCOPES = ['https://www.googleapis.com/auth/calendar.events']
# Permiso adicional para leer solo las horas ocupadas (sin ver el contenido de los eventos).
FREEBUSY_SCOPE = 'https://www.googleapis.com/auth/calendar.freebusy'
_ENC_PREFIX = "enc:v1:"


def _calendar_fernet(*, legacy: bool = False) -> Fernet:
    explicit = (getattr(settings, "GOOGLE_CALENDAR_TOKEN_KEY", None) or "").strip()
    if explicit and not legacy:
        key = base64.urlsafe_b64encode(hashlib.sha256(explicit.encode("utf-8")).digest())
        return Fernet(key)
    base_secret = (getattr(settings, "JWT_SECRET_KEY", None) or "").strip()
    if not base_secret:
        raise RuntimeError("Falta JWT_SECRET_KEY o GOOGLE_CALENDAR_TOKEN_KEY para cifrar tokens de calendario.")
    if legacy:
        key = base64.urlsafe_b64encode(hashlib.sha256(base_secret.encode("utf-8")).digest())
    else:
        import hmac

        derived = hmac.new(
            base_secret.encode("utf-8"),
            b"chivapp:google-calendar-fernet:v1",
            hashlib.sha256,
        ).digest()
        key = base64.urlsafe_b64encode(derived)
    return Fernet(key)


def encrypt_refresh_token(token: str) -> str:
    """Cifra un refresh token de Google OAuth en reposo (SEC3-13 / WP-11)."""
    if not token:
        return token
    if token.startswith(_ENC_PREFIX):
        return token
    ciphertext = _calendar_fernet().encrypt(token.encode("utf-8")).decode("ascii")
    return f"{_ENC_PREFIX}{ciphertext}"


def decrypt_refresh_token(value: str | None) -> str | None:
    """Descifra un refresh token cifrado con `encrypt_refresh_token` (o devuelve texto plano legado)."""
    if not value:
        return None
    if not value.startswith(_ENC_PREFIX):
        return value
    raw = value[len(_ENC_PREFIX):]
    for legacy_mode in (False, True):
        try:
            return _calendar_fernet(legacy=legacy_mode).decrypt(raw.encode("ascii")).decode("utf-8")
        except (InvalidToken, ValueError):
            continue
    logger.warning("No se pudo descifrar google_calendar_refresh_token.")
    return None


def _get_calendar_service_oauth(refresh_token: str):
    """Inicializa y devuelve el servicio de Google Calendar usando OAuth 2.0."""
    from google.oauth2.credentials import Credentials
    from googleapiclient.discovery import build

    resolved_token = decrypt_refresh_token(refresh_token)
    if not resolved_token or not settings.GOOGLE_CLIENT_ID or not settings.GOOGLE_CLIENT_SECRET:
        return None
        
    creds = Credentials(
        token=None,
        refresh_token=resolved_token,
        token_uri="https://oauth2.googleapis.com/token",
        client_id=settings.GOOGLE_CLIENT_ID,
        client_secret=settings.GOOGLE_CLIENT_SECRET
    )
    
    try:
        service = build('calendar', 'v3', credentials=creds)
        return service
    except Exception as e:
        logger.error(f"Error al construir servicio de Google Calendar OAuth: {e}")
        return None

def _get_calendar_service():
    """Inicializa y devuelve el servicio de Google Calendar."""
    if not (settings.GOOGLE_CALENDAR_ID or "").strip():
        return None

    creds = None
    if settings.GOOGLE_CREDENTIALS_JSON:
        try:
            creds_info = json.loads(settings.GOOGLE_CREDENTIALS_JSON)
            creds = service_account.Credentials.from_service_account_info(
                creds_info, scopes=SCOPES
            )
        except Exception as e:
            logger.error(f"Error al cargar credenciales de entorno: {e}")
    elif not settings.is_production:
        creds_path = os.path.join(os.path.dirname(__file__), '..', '..', 'google_credentials.json')
        if not os.path.exists(creds_path):
            logger.warning(f"No se encontro google_credentials.json ni GOOGLE_CREDENTIALS_JSON. No se sincronizara con Google Calendar.")
            return None
        try:
            creds = service_account.Credentials.from_service_account_file(
                creds_path, scopes=SCOPES
            )
        except Exception as e:
            logger.error(f"Error al inicializar Google Calendar desde archivo: {e}")
            return None
    else:
        return None

    if not creds:
        return None

    try:
        service = build('calendar', 'v3', credentials=creds)
        return service
    except Exception as e:
        logger.error(f"Error al construir servicio de Google Calendar: {e}")
        return None
def create_booking_event(
    booking_id: str,
    event_type: str,
    event_date: datetime,
    duration_hours: int,
    location_city: str,
    location_zone: str,
    location_address: str,
    musician_email: str,
    contractor_email: str,
    contractor_name: str,
    musician_name: str,
    musician_phone: str,
    contractor_phone: str
) -> str | None:
    """
    Crea un evento en Google Calendar para una reserva confirmada y pagada.
    Agrega al músico y al contratista como invitados.
    """
    service = _get_calendar_service()
    if not service:
        return None

    calendar_id = settings.GOOGLE_CALENDAR_ID
    if not calendar_id:
        logger.warning("GOOGLE_CALENDAR_ID no está configurado. Se usará 'primary' (puede fallar para Service Accounts).")
        calendar_id = "primary"

    import datetime as dt
    from zoneinfo import ZoneInfo
    
    lima_tz = ZoneInfo("America/Lima")
    if event_date.tzinfo is None:
        start_dt = event_date.replace(tzinfo=lima_tz)
    else:
        start_dt = event_date.astimezone(lima_tz)
        
    end_dt = start_dt + dt.timedelta(hours=duration_hours)

    event_summary = f"Chivapp: {event_type} - {musician_name}"
    
    # Cuerpo del evento (descripción)
    description_lines = [
        f"<b>Reserva confirmada en Chivapp</b> (#{str(booking_id)[:8]})",
        "<br>",
        f"<b>Músico:</b> {_h(musician_name)} ({_h(musician_phone) or 'Sin teléfono'})",
        f"<b>Cliente:</b> {_h(contractor_name)} ({_h(contractor_phone) or 'Sin teléfono'})",
        "<br>",
        f"<b>Lugar:</b> {_h(location_address)}, {_h(location_zone)}, {_h(location_city)}",
        "<br>",
        "<b>Nota:</b> Este evento fue agendado automáticamente por Chivapp porque el pago fue confirmado y está protegido."
    ]
    
    event_body = {
        'summary': event_summary,
        'location': f"{location_address}, {location_zone}, {location_city}",
        'description': "".join(description_lines),
        'start': {
            'dateTime': start_dt.isoformat(),
            'timeZone': 'America/Lima',
        },
        'end': {
            'dateTime': end_dt.isoformat(),
            'timeZone': 'America/Lima',
        },
        # 'attendees': [] # Bloqueado por Google,
        'reminders': {
            'useDefault': False,
            'overrides': [
                {'method': 'email', 'minutes': 24 * 60},
                {'method': 'popup', 'minutes': 120},
            ],
        },
    }

    try:
        event = service.events().insert(
            calendarId=calendar_id, 
            body=event_body, 
            sendUpdates='all' # Envía correos a los invitados
        ).execute()
        
        logger.info(f"Evento de Google Calendar creado con éxito: {event.get('htmlLink')}")
        return event.get('id')
    except HttpError as error:
        logger.error(f"Ocurrió un error al crear evento en Google Calendar: {error}")
        return None
    except Exception as e:
        logger.error(f"Excepción inesperada en Google Calendar: {e}")
        return None

def cancel_booking_event(event_id: str) -> bool:
    """Cancela (elimina) un evento existente en Google Calendar."""
    service = _get_calendar_service()
    if not service or not event_id:
        return False

    calendar_id = settings.GOOGLE_CALENDAR_ID or "primary"
    
    try:
        service.events().delete(calendarId=calendar_id, eventId=event_id).execute()
        logger.info(f"Evento {event_id} eliminado de Google Calendar.")
        return True
    except HttpError as error:
        logger.error(f"Error al eliminar evento en Google Calendar: {error}")
        return False


def parse_booking_calendar_events(raw: str | None) -> dict[str, Any]:
    """Devuelve el mapa de eventos sincronizados: {'musician': str|None, 'contractor': str|None, 'members': dict[str, str]}."""
    result: dict[str, Any] = {"musician": None, "contractor": None, "members": {}}
    if not raw or not isinstance(raw, str):
        return result
    stripped = raw.strip()
    if not stripped:
        return result
    if stripped.startswith("{"):
        try:
            data = json.loads(stripped)
            if isinstance(data, dict):
                if isinstance(data.get("musician"), str) and data["musician"]:
                    result["musician"] = data["musician"]
                if isinstance(data.get("contractor"), str) and data["contractor"]:
                    result["contractor"] = data["contractor"]
                members = data.get("members")
                if isinstance(members, dict):
                    result["members"] = {
                        str(k): str(v)
                        for k, v in members.items()
                        if k and isinstance(v, str) and v
                    }
                return result
        except (ValueError, TypeError):
            pass
    result["musician"] = stripped
    return result


def dump_booking_calendar_events(events_map: dict[str, Any]) -> str | None:
    """Serializa el mapa de eventos. Si solo existe el del músico titular, guarda el string plano por compatibilidad."""
    musician_id = events_map.get("musician") or None
    contractor_id = events_map.get("contractor") or None
    members = {
        str(k): str(v)
        for k, v in (events_map.get("members") or {}).items()
        if k and v
    }
    if not musician_id and not contractor_id and not members:
        return None
    if musician_id and not contractor_id and not members:
        return str(musician_id)
    payload: dict[str, Any] = {}
    if musician_id:
        payload["musician"] = str(musician_id)
    if contractor_id:
        payload["contractor"] = str(contractor_id)
    if members:
        payload["members"] = members
    return json.dumps(payload, separators=(",", ":"))


def get_booking_calendar_event_id_for_viewer(
    booking: Any,
    *,
    role: str = "owner",
    user_id: str | None = None,
) -> str | None:
    parsed = parse_booking_calendar_events(getattr(booking, "calendar_event_id", None))
    if role == "contractor":
        return parsed["contractor"]
    if role == "member":
        if user_id:
            return parsed["members"].get(str(user_id))
        return None
    return parsed["musician"]


def set_booking_calendar_event_id_for_viewer(
    booking: Any,
    event_id: str | None,
    *,
    role: str = "owner",
    user_id: str | None = None,
) -> None:
    parsed = parse_booking_calendar_events(getattr(booking, "calendar_event_id", None))
    if role == "contractor":
        parsed["contractor"] = event_id or None
    elif role == "member":
        if user_id:
            if event_id:
                parsed["members"][str(user_id)] = event_id
            else:
                parsed["members"].pop(str(user_id), None)
    else:
        parsed["musician"] = event_id or None
    booking.calendar_event_id = dump_booking_calendar_events(parsed)


def _delete_user_oauth_calendar_event(user: Any, event_id: str | None) -> bool:
    if not user or not event_id:
        return False
    refresh_token = getattr(user, "google_calendar_refresh_token", None)
    if not refresh_token:
        return False
    oauth_svc = _get_calendar_service_oauth(refresh_token)
    if not oauth_svc:
        return False
    try:
        oauth_svc.events().delete(calendarId="primary", eventId=event_id).execute()
        return True
    except Exception as exc:
        logger.warning("No se pudo eliminar evento OAuth %s: %s", event_id, exc)
        return False


def _patch_user_oauth_calendar_event(user: Any, event_id: str | None, patch_body: dict[str, Any]) -> bool:
    if not user or not event_id:
        return False
    refresh_token = getattr(user, "google_calendar_refresh_token", None)
    if not refresh_token:
        return False
    oauth_svc = _get_calendar_service_oauth(refresh_token)
    if not oauth_svc:
        return False
    try:
        oauth_svc.events().patch(calendarId="primary", eventId=event_id, body=patch_body).execute()
        return True
    except Exception as exc:
        logger.warning("No se pudo actualizar evento OAuth %s: %s", event_id, exc)
        return False


def cancel_booking_calendar_event(db, booking, musician_user=None) -> bool:
    """Elimina los eventos de Google Calendar sincronizados (músico, contratista, integrantes o Service Account) y limpia calendar_event_id."""
    raw_event_id = getattr(booking, "calendar_event_id", None)
    if not raw_event_id:
        return False

    parsed = parse_booking_calendar_events(raw_event_id)
    musician_event_id = parsed["musician"]
    contractor_event_id = parsed["contractor"]
    member_events: dict[str, str] = parsed["members"]

    deleted = False
    try:
        if musician_user is None and db is not None and getattr(booking, "musician_id", None):
            from app.models.musician_profile import MusicianProfile
            from app.models.user import User

            mp = db.query(MusicianProfile).filter(MusicianProfile.id == booking.musician_id).first()
            if mp:
                musician_user = db.query(User).filter(User.id == mp.user_id).first()

        if musician_event_id and _delete_user_oauth_calendar_event(musician_user, musician_event_id):
            deleted = True
    except Exception as exc:
        logger.warning("Error resolviendo OAuth calendar al cancelar %s: %s", musician_event_id, exc)

    if musician_event_id and not deleted:
        try:
            deleted = cancel_booking_event(musician_event_id)
        except Exception as exc:
            logger.warning("Error eliminando evento Service Account %s: %s", musician_event_id, exc)

    if contractor_event_id and db is not None and getattr(booking, "contractor_id", None):
        try:
            from app.models.contractor_profile import ContractorProfile
            from app.models.user import User

            cp = db.query(ContractorProfile).filter(ContractorProfile.id == booking.contractor_id).first()
            contractor_user = db.query(User).filter(User.id == cp.user_id).first() if cp else None
            if _delete_user_oauth_calendar_event(contractor_user, contractor_event_id):
                deleted = True
        except Exception as exc:
            logger.warning("Error eliminando evento OAuth del cliente %s: %s", contractor_event_id, exc)

    if member_events and db is not None:
        try:
            from app.models.user import User

            for member_uid, member_evt_id in member_events.items():
                m_user = db.query(User).filter(User.id == member_uid).first()
                if _delete_user_oauth_calendar_event(m_user, member_evt_id):
                    deleted = True
        except Exception as exc:
            logger.warning("Error eliminando eventos OAuth de integrantes: %s", exc)

    booking.calendar_event_id = None
    return deleted


def update_booking_calendar_event(db, booking) -> bool:
    """Actualiza el lugar, la fecha y la hora de los eventos existentes en Google Calendar tras un cambio."""
    raw_event_id = getattr(booking, "calendar_event_id", None)
    if not raw_event_id:
        return False

    parsed = parse_booking_calendar_events(raw_event_id)
    musician_event_id = parsed["musician"]
    contractor_event_id = parsed["contractor"]
    member_events: dict[str, str] = parsed["members"]

    patch_body = {
        "location": f"{booking.location_address or ''}, {booking.location_reference or ''}, {booking.location_city or ''}".strip(", "),
    }
    if isinstance(getattr(booking, "event_date", None), date) and isinstance(booking.start_time, time):
        starts = combine_peru_datetime(booking.event_date, booking.start_time)
        # Mismas reglas que al crear el evento: sin hora de fin dura 1 h.
        ends = combine_peru_datetime(booking.event_date, booking.end_time) if booking.end_time else starts + timedelta(hours=1)
        if ends <= starts:
            ends += timedelta(days=1)
        patch_body["start"] = {"dateTime": starts.isoformat(), "timeZone": "America/Lima"}
        patch_body["end"] = {"dateTime": ends.isoformat(), "timeZone": "America/Lima"}
    updated = False
    try:
        musician_user = None
        if db is not None and getattr(booking, "musician_id", None):
            from app.models.musician_profile import MusicianProfile
            from app.models.user import User

            mp = db.query(MusicianProfile).filter(MusicianProfile.id == booking.musician_id).first()
            if mp:
                musician_user = db.query(User).filter(User.id == mp.user_id).first()

        if musician_event_id:
            if _patch_user_oauth_calendar_event(musician_user, musician_event_id, patch_body):
                updated = True
            else:
                service = _get_calendar_service()
                if service:
                    calendar_id = settings.GOOGLE_CALENDAR_ID or "primary"
                    service.events().patch(calendarId=calendar_id, eventId=musician_event_id, body=patch_body).execute()
                    updated = True

        if contractor_event_id and db is not None and getattr(booking, "contractor_id", None):
            from app.models.contractor_profile import ContractorProfile
            from app.models.user import User

            cp = db.query(ContractorProfile).filter(ContractorProfile.id == booking.contractor_id).first()
            contractor_user = db.query(User).filter(User.id == cp.user_id).first() if cp else None
            if _patch_user_oauth_calendar_event(contractor_user, contractor_event_id, patch_body):
                updated = True

        if member_events and db is not None:
            from app.models.user import User

            for member_uid, member_evt_id in member_events.items():
                m_user = db.query(User).filter(User.id == member_uid).first()
                if _patch_user_oauth_calendar_event(m_user, member_evt_id, patch_body):
                    updated = True
    except Exception as exc:
        logger.warning("No se pudo actualizar evento de Google Calendar %s: %s", raw_event_id, exc)
    return updated

def add_attendee_to_booking_event(event_id: str, attendee_email: str) -> bool:
    # Desactivado debido a la restriccion 403 de Service Accounts (sin Workspace)
    return False

def remove_attendee_from_booking_event(event_id: str, attendee_email: str) -> bool:
    # Desactivado debido a la restriccion 403 de Service Accounts (sin Workspace)
    return False



def _h(value: Any) -> str:
    """Escapa texto que va dentro del HTML de un evento de Google Calendar."""
    return html.escape(str(value)) if value else ""


def _is_revoked_token_error(exc: Exception) -> bool:
    """Google rechazó el refresh token (revocado o vencido): hay que volver a conectar."""
    text = f"{type(exc).__name__} {exc}".lower()
    return "refresherror" in text or "invalid_grant" in text


@dataclass
class BusyResult:
    connected: bool = False
    needs_reconnect: bool = False
    # Google no respondió: no se sabe si la persona está libre.
    failed: bool = False
    busy: list[dict[str, str]] = field(default_factory=list)


def get_busy_blocks(user, start_dt, end_dt) -> BusyResult:
    """Horas en que la persona ya está ocupada en su Google Calendar (solo inicio y fin, nunca el título).

    Se consulta cuando se abre el calendario: no hay tareas programadas ni avisos de Google.
    `needs_reconnect` indica que Google rechazó el permiso (conexión anterior sin el permiso de horas ocupadas
    o acceso revocado): la persona debe volver a conectar.
    """
    token = getattr(user, "google_calendar_refresh_token", None)
    if not token:
        return BusyResult(connected=False)
    plain = decrypt_refresh_token(token)
    if not plain:
        return BusyResult(connected=True, needs_reconnect=True)
    if not getattr(settings, "GOOGLE_CALENDAR_FREEBUSY_ENABLED", True):
        return BusyResult(connected=True, needs_reconnect=False, busy=[])
    service = _get_calendar_service_oauth(token)
    if not service:
        return BusyResult(connected=True, needs_reconnect=True)

    from zoneinfo import ZoneInfo

    lima = ZoneInfo("America/Lima")
    body = {
        "timeMin": start_dt.replace(tzinfo=lima).isoformat(),
        "timeMax": end_dt.replace(tzinfo=lima).isoformat(),
        "timeZone": "America/Lima",
        "items": [{"id": "primary"}],
    }
    try:
        response = service.freebusy().query(body=body).execute()
    except Exception as exc:  # noqa: BLE001 - Google puede rechazar el permiso o estar caído
        text = f"{type(exc).__name__} {exc}".lower()
        if _is_revoked_token_error(exc) or "insufficient" in text or "403" in text or "forbidden" in text:
            logger.info("Google Calendar rechazó la consulta de horas ocupadas: %s", type(exc).__name__)
            return BusyResult(connected=True, needs_reconnect=True)
        logger.warning("No se pudo consultar las horas ocupadas de Google: %s", type(exc).__name__)
        return BusyResult(connected=True, failed=True)

    blocks = (response.get("calendars", {}).get("primary", {}) or {}).get("busy", []) or []
    return BusyResult(connected=True, busy=[{"start": b["start"], "end": b["end"]} for b in blocks if "start" in b and "end" in b])


def sync_booking_calendar(db, booking_id: str, include_contractor: bool, ensemble_member_ids: list[str]) -> str | None:
    from app.models.booking import Booking, BookingStatus
    from app.models.user import User
    from app.models.ensemble_member import EnsembleMember

    booking = db.query(Booking).filter(Booking.id == booking_id).first()
    if not booking:
        return None

    # Solo se agenda una reserva ya pagada y vigente: antes del pago o tras cancelar, no hay nada que agendar.
    if getattr(booking.status, "value", booking.status) not in CALENDAR_SYNC_STATUS_NAMES:
        return None

    musician_user = db.query(User).filter(User.id == booking.musician.user_id).first()
    contractor_user = db.query(User).filter(User.id == booking.contractor.user_id).first()

    attendees = []
    if musician_user and musician_user.email and not musician_user.email.endswith("@guest.local"):
        attendees.append({'email': musician_user.email})
    
    if include_contractor and contractor_user and contractor_user.email and not contractor_user.email.endswith("@guest.local"):
        attendees.append({'email': contractor_user.email})

    if musician_user:
        for mid in ensemble_member_ids:
            em = (
                db.query(EnsembleMember)
                .filter(
                    EnsembleMember.id == mid,
                    EnsembleMember.leader_user_id == musician_user.id,
                )
                .first()
            )
            if em and em.email and not em.email.endswith('@guest.local'):
                attendees.append({'email': em.email})
        



    if not musician_user or not getattr(musician_user, 'google_calendar_refresh_token', None):
        logger.warning(f"Musician {musician_user.id if musician_user else 'unknown'} no tiene Google Calendar conectado via OAuth.")
        return None

    service = _get_calendar_service_oauth(musician_user.google_calendar_refresh_token)
    if not service:
        return None

    calendar_id = "primary"
    
    # Calculate end date
    end_date = booking.event_date
    import datetime as dt
    # combine date and time
    start_dt = dt.datetime.combine(booking.event_date, booking.start_time)
    
    if booking.end_time:
        end_dt = dt.datetime.combine(booking.event_date, booking.end_time)
        if end_dt < start_dt:
            end_dt = end_dt + dt.timedelta(days=1)
    else:
        # Fallback duration if not found
        end_dt = start_dt + dt.timedelta(hours=1)
        
    musician_name = (
        (booking.musician.stage_name if getattr(booking, "musician", None) and booking.musician.stage_name else None)
        or (musician_user.fullname if musician_user else None)
        or "Músico"
    )
    musician_phone = musician_user.phone if musician_user else ""
    contractor_name = contractor_user.fullname if contractor_user else "Cliente"
    contractor_phone = contractor_user.phone if contractor_user else ""
    # Los integrantes invitados no reciben el teléfono del contratante: ese dato queda entre el líder y él.
    contractor_contact = (
        "" if ensemble_member_ids else f" ({_h(contractor_phone) or 'Sin teléfono'})"
    )
    
    event_summary = f"Chivapp: {booking.event_type} - {musician_name}"
    
    description_lines = [
        f"<b>Reserva confirmada en Chivapp</b> (#{str(booking.id)[:8]})",
        "<br>",
        f"<b>Músico:</b> {_h(musician_name)} ({_h(musician_phone) or 'Sin teléfono'})",
        f"<b>Cliente:</b> {_h(contractor_name)}{contractor_contact}",
        "<br>",
        f"<b>Lugar:</b> {_h(booking.location_address)}, {_h(booking.location_reference)}, {_h(booking.location_city)}",
        "<br>",
        "<b>Nota:</b> Evento de agenda sincronizado desde Chivapp."
    ]
    
    event_body = {
        'summary': event_summary,
        'location': f"{booking.location_address}, {booking.location_reference or ''}, {booking.location_city or ''}",
        'description': "".join(description_lines),
        'attendees': attendees, # Ahora funciona porque usamos OAuth del usuario
        'reminders': {
            'useDefault': False,
            'overrides': [
                {'method': 'email', 'minutes': 24 * 60},
                {'method': 'popup', 'minutes': 120},
            ],
        },
    }

    # Add timezone handling
    # The DB stores dates and times naive. We need to attach America/Lima to it for Google Calendar
    from zoneinfo import ZoneInfo
    lima_tz = ZoneInfo('America/Lima')
    start_dt_tz = start_dt.replace(tzinfo=lima_tz)
    end_dt_tz = end_dt.replace(tzinfo=lima_tz)

    event_body['start'] = {
        'dateTime': start_dt_tz.isoformat(),
        'timeZone': 'America/Lima',
    }
    event_body['end'] = {
        'dateTime': end_dt_tz.isoformat(),
        'timeZone': 'America/Lima',
    }

    try:
        from googleapiclient.errors import HttpError
        existing_event_id = get_booking_calendar_event_id_for_viewer(booking, role="owner")
        synced_owner_id: str | None = None
        if existing_event_id:
            try:
                event = service.events().update(
                    calendarId=calendar_id, 
                    eventId=existing_event_id,
                    body=event_body, 
                    sendUpdates='all'
                ).execute()
                synced_owner_id = event.get('id')
            except HttpError as he:
                if he.resp.status == 404 or he.resp.status == 410:
                    logger.warning(f"Evento {existing_event_id} no encontrado en Google Calendar. Creando uno nuevo.")
                    set_booking_calendar_event_id_for_viewer(booking, None, role="owner")
                    existing_event_id = None
                else:
                    raise he

        if not existing_event_id:
            event = service.events().insert(
                calendarId=calendar_id, 
                body=event_body, 
                sendUpdates='all'
            ).execute()
            synced_owner_id = event.get('id')
            set_booking_calendar_event_id_for_viewer(booking, synced_owner_id, role="owner")
            db.commit()

        if musician_user and ensemble_member_ids:
            for mid in ensemble_member_ids:
                em = (
                    db.query(EnsembleMember)
                    .filter(
                        EnsembleMember.id == mid,
                        EnsembleMember.leader_user_id == musician_user.id,
                    )
                    .first()
                )
                if em and em.member_user_id:
                    m_user = db.query(User).filter(User.id == em.member_user_id).first()
                    if m_user and getattr(m_user, "google_calendar_refresh_token", None):
                        try:
                            sync_participant_booking_calendar(
                                db, str(booking.id), m_user, role="member"
                            )
                        except Exception:  # noqa: BLE001
                            pass

        return synced_owner_id
    except Exception as e:
        logger.error(f"Error sincronizando evento en Google Calendar: {e}")
        if _is_revoked_token_error(e):
            try:
                musician_user.google_calendar_refresh_token = None
                db.commit()
            except Exception:  # noqa: BLE001
                db.rollback()
        return None


def sync_participant_booking_calendar(
    db,
    booking_id: str,
    target_user: Any,
    *,
    role: str,
    include_counterparty: bool = False,
) -> str | None:
    """Sincroniza la reserva en el Google Calendar propio del contratista o de un integrante aceptado."""
    from app.models.booking import Booking
    from app.models.user import User

    booking = db.query(Booking).filter(Booking.id == booking_id).first()
    if not booking:
        return None

    if getattr(booking.status, "value", booking.status) not in CALENDAR_SYNC_STATUS_NAMES:
        return None

    if not target_user or not getattr(target_user, "google_calendar_refresh_token", None):
        logger.warning(
            "Usuario %s (%s) no tiene Google Calendar conectado via OAuth.",
            getattr(target_user, "id", "unknown"),
            role,
        )
        return None

    service = _get_calendar_service_oauth(target_user.google_calendar_refresh_token)
    if not service:
        return None

    musician_user = db.query(User).filter(User.id == booking.musician.user_id).first() if getattr(booking, "musician", None) else None
    contractor_user = db.query(User).filter(User.id == booking.contractor.user_id).first() if getattr(booking, "contractor", None) else None

    attendees: list[dict[str, str]] = []
    if getattr(target_user, "email", None) and not str(target_user.email).endswith("@guest.local"):
        attendees.append({"email": str(target_user.email)})
    if (
        role == "contractor"
        and include_counterparty
        and musician_user
        and musician_user.email
        and not musician_user.email.endswith("@guest.local")
    ):
        attendees.append({"email": musician_user.email})

    import datetime as dt
    from zoneinfo import ZoneInfo

    start_dt = dt.datetime.combine(booking.event_date, booking.start_time)
    if booking.end_time:
        end_dt = dt.datetime.combine(booking.event_date, booking.end_time)
        if end_dt < start_dt:
            end_dt = end_dt + dt.timedelta(days=1)
    else:
        end_dt = start_dt + dt.timedelta(hours=1)

    musician_name = (
        (booking.musician.stage_name if getattr(booking, "musician", None) and booking.musician.stage_name else None)
        or (musician_user.fullname if musician_user else None)
        or "Músico"
    )
    musician_phone = musician_user.phone if musician_user else ""
    contractor_name = contractor_user.fullname if contractor_user else "Cliente"
    contractor_phone = contractor_user.phone if contractor_user else ""
    # Los integrantes no reciben el teléfono del contratante.
    contractor_contact = (
        "" if role == "member" else f" ({_h(contractor_phone) or 'Sin teléfono'})"
    )

    event_summary = f"Chivapp: {booking.event_type} - {musician_name}"
    description_lines = [
        f"<b>Reserva confirmada en Chivapp</b> (#{str(booking.id)[:8]})",
        "<br>",
        f"<b>Músico:</b> {_h(musician_name)} ({_h(musician_phone) or 'Sin teléfono'})",
        f"<b>Cliente:</b> {_h(contractor_name)}{contractor_contact}",
        "<br>",
        f"<b>Lugar:</b> {_h(booking.location_address)}, {_h(booking.location_reference)}, {_h(booking.location_city)}",
        "<br>",
        "<b>Nota:</b> Evento de agenda sincronizado desde Chivapp.",
    ]

    lima_tz = ZoneInfo("America/Lima")
    start_dt_tz = start_dt.replace(tzinfo=lima_tz)
    end_dt_tz = end_dt.replace(tzinfo=lima_tz)

    event_body: dict[str, Any] = {
        "summary": event_summary,
        "location": f"{booking.location_address}, {booking.location_reference or ''}, {booking.location_city or ''}",
        "description": "".join(description_lines),
        "attendees": attendees,
        "reminders": {
            "useDefault": False,
            "overrides": [
                {"method": "email", "minutes": 24 * 60},
                {"method": "popup", "minutes": 120},
            ],
        },
        "start": {
            "dateTime": start_dt_tz.isoformat(),
            "timeZone": "America/Lima",
        },
        "end": {
            "dateTime": end_dt_tz.isoformat(),
            "timeZone": "America/Lima",
        },
    }

    calendar_id = "primary"
    user_id_str = str(target_user.id)
    try:
        from googleapiclient.errors import HttpError

        existing_event_id = get_booking_calendar_event_id_for_viewer(
            booking, role=role, user_id=user_id_str
        )
        if existing_event_id:
            try:
                event = service.events().update(
                    calendarId=calendar_id,
                    eventId=existing_event_id,
                    body=event_body,
                    sendUpdates="all",
                ).execute()
                return event.get("id")
            except HttpError as he:
                if he.resp.status in (404, 410):
                    logger.warning(
                        "Evento %s no encontrado en Google Calendar de %s. Creando uno nuevo.",
                        existing_event_id,
                        role,
                    )
                    set_booking_calendar_event_id_for_viewer(
                        booking, None, role=role, user_id=user_id_str
                    )
                    existing_event_id = None
                else:
                    raise he

        event = service.events().insert(
            calendarId=calendar_id,
            body=event_body,
            sendUpdates="all",
        ).execute()
        new_id = event.get("id")
        set_booking_calendar_event_id_for_viewer(
            booking, new_id, role=role, user_id=user_id_str
        )
        db.commit()
        return new_id
    except Exception as exc:
        logger.error("Error sincronizando evento en Google Calendar (%s): %s", role, exc)
        if _is_revoked_token_error(exc):
            try:
                target_user.google_calendar_refresh_token = None
                db.commit()
            except Exception:  # noqa: BLE001
                db.rollback()
        return None














