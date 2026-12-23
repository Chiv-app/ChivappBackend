"""Salud del canal de WhatsApp: qué error devolvió Meta, si el músico debe reconectar y un solo aviso por falla."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from sqlalchemy.orm import Session

from app.models.musician_assistant import AssistantConversation, MusicianWhatsAppChannel
from app.models.user import User
from app.services.booking_notifications import notify_user
from app.services.whatsapp_cloud import WhatsAppSendError

# WhatsApp solo permite responder con texto libre hasta 24 horas después del último mensaje del cliente.
CUSTOMER_SERVICE_WINDOW = timedelta(hours=24)
WINDOW_EXPIRED_MESSAGE = (
    "Pasaron más de 24 horas desde el último mensaje del cliente y WhatsApp ya no deja responderle desde Chivapp. "
    "Escríbele desde tu celular o espera a que te vuelva a escribir."
)
RECONNECT_MESSAGE = "Meta rechazó el acceso a tu WhatsApp. Reconéctalo para que el asistente vuelva a responder."

_ACCESS_CODES = {"0", "3", "10", "190", "368", "131005", "131031", "131045", "133010", "token_missing"}
_WINDOW_CODES = {"131047", "470"}


def error_kind(error: WhatsAppSendError | None) -> str:
    """"access" (hay que reconectar) | "window" (venció la ventana de 24 h) | "other"."""
    if error is None:
        return "other"
    code = str(error.code or "")
    if code in _WINDOW_CODES:
        return "window"
    if code in _ACCESS_CODES or (code.isdigit() and 200 <= int(code) <= 299) or error.http_status in (401, 403):
        return "access"
    return "other"


def clear_channel_error(channel: MusicianWhatsAppChannel) -> None:
    channel.last_error_kind = None
    channel.last_error_code = None
    channel.last_error_message = None
    channel.last_error_at = None
    channel.last_error_notified_at = None


def record_send_result(
    db: Session,
    *,
    user: User,
    channel: MusicianWhatsAppChannel,
    ok: bool,
    error: WhatsAppSendError | None,
    link: str = "/musician/assistant?tab=whatsapp",
    notify: bool = True,
) -> None:
    """Guarda el último error del canal, o lo limpia si el envío salió bien. Avisa al músico una vez por falla."""
    if ok:
        if channel.last_error_at is not None:
            clear_channel_error(channel)
        return
    kind = error_kind(error)
    previous_kind = channel.last_error_kind
    # Un rechazo puntual no tapa un problema de acceso que sigue pendiente de reconectar.
    if previous_kind == "access" and kind != "access":
        return
    channel.last_error_kind = kind
    channel.last_error_code = str(error.code or error.http_status or "")[:32] or None if error else None
    channel.last_error_message = (error.message[:300] or None) if error else None
    channel.last_error_at = datetime.utcnow()
    if kind == "window" or not notify:
        return
    if channel.last_error_notified_at is not None and previous_kind == kind:
        return
    channel.last_error_notified_at = datetime.utcnow()
    needs_reconnect = kind == "access"
    notify_user(
        db,
        user=user,
        type="assistant_whatsapp_error",
        title="Reconecta tu WhatsApp" if needs_reconnect else "Un cliente quedó sin respuesta",
        message=(
            "Meta rechazó el acceso a tu WhatsApp y tu asistente no puede responder. Tus clientes siguen escribiendo: "
            "revisa los chats y reconecta tu número."
            if needs_reconnect
            else "WhatsApp no aceptó un mensaje de tu asistente. Revisa el chat y responde al cliente."
        ),
        meta={"link": "/musician/assistant?tab=whatsapp" if needs_reconnect else link},
    )


# --- Ventana de 24 horas y chats sin responder ---


def _message_time(message: dict[str, Any]) -> datetime | None:
    try:
        value = datetime.fromisoformat(str(message.get("created_at")))
    except (TypeError, ValueError):
        return None
    return value.replace(tzinfo=None)


def reply_window_expires_at(conversation: AssistantConversation) -> datetime | None:
    """Hasta cuándo (UTC) se le puede escribir al cliente. None si no es WhatsApp o si nunca escribió."""
    if conversation.channel != "whatsapp":
        return None
    for message in reversed(conversation.messages or []):
        if isinstance(message, dict) and message.get("sender") == "client":
            sent_at = _message_time(message)
            return sent_at + CUSTOMER_SERVICE_WINDOW if sent_at else None
    return None


def is_reply_window_open(conversation: AssistantConversation, now: datetime | None = None) -> bool:
    expires_at = reply_window_expires_at(conversation)
    return expires_at is not None and expires_at > (now or datetime.utcnow())


def is_unanswered(conversation: AssistantConversation) -> bool:
    """True si lo último que el cliente recibió es anterior a su último mensaje."""
    if conversation.channel != "whatsapp":
        return False
    for message in reversed(conversation.messages or []):
        if not isinstance(message, dict) or message.get("delivery") == "failed":
            continue
        return message.get("sender") == "client"
    return False
