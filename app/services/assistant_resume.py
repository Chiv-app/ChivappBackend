"""El músico devuelve un chat a la IA y le pide que retome ya, sin esperar a que el cliente vuelva a escribir.

Sigue valiendo que el asistente nunca abre una conversación: solo retoma un chat donde el cliente escribió en las últimas
24 horas, y no insiste si lo último que el cliente recibió ya fue suyo.
"""

from __future__ import annotations

import time as _time
from dataclasses import dataclass
from typing import Any, Callable

from sqlalchemy.orm import Session

from app.models.musician_assistant import AssistantConversation
from app.services.assistant_usage import AssistantQuotaExceeded

# Audios de la pausa que se escuchan al retomar: los últimos, y sin empezar otro pasado este tiempo.
MAX_AUDIOS = 3
AUDIO_SECONDS = 8.0
# Lo que se guarda cuando el cliente manda algo que la IA no puede leer.
UNREADABLE = frozenset(
    {
        "🎤 Audio",
        "🎤 Audio que no se pudo escuchar",
        "🎤 Audio que no se pudo entender",
        "📷 Foto",
        "🎬 Video",
        "📄 Documento",
        "Sticker",
        "👤 Contacto compartido",
        "Mensaje que WhatsApp no permite mostrar aquí",
    }
)


@dataclass(frozen=True)
class PausedStretch:
    """Lo que quedó sin atender por la IA."""

    # Mensajes del cliente que nadie contestó, unidos; vacío si lo último lo escribió el músico.
    pending_text: str
    # El músico le escribió al cliente desde la última respuesta de la IA.
    musician_wrote: bool
    # Cuántos mensajes finales del chat forman `pending_text` (y no se repiten en el historial).
    pending_count: int
    # Lo pendiente es solo un audio, una foto u otra cosa que la IA no puede leer.
    unreadable: bool
    # Lo último que recibió el cliente ya fue de la IA.
    already_answered: bool


def _messages(conversation: AssistantConversation) -> list[dict[str, Any]]:
    return [m for m in (conversation.messages or []) if isinstance(m, dict)]


def paused_stretch(conversation: AssistantConversation) -> PausedStretch:
    messages = _messages(conversation)
    pending: list[str] = []
    count = 0
    index = len(messages)
    while index and (messages[index - 1].get("sender") == "client" or messages[index - 1].get("delivery") == "failed"):
        index -= 1
        count += 1
        if messages[index].get("sender") == "client":
            pending.insert(0, str(messages[index].get("text") or "").strip())
    musician_wrote = False
    for message in reversed(messages):
        if message.get("sender") == "assistant" and message.get("delivery") != "failed":
            break
        musician_wrote = musician_wrote or message.get("sender") == "musician"
    readable = [t for t in pending if t and t not in UNREADABLE]
    return PausedStretch(
        pending_text="\n".join(readable),
        musician_wrote=musician_wrote,
        pending_count=count if pending else 0,
        unreadable=bool(pending) and not readable,
        already_answered=not pending and (index == 0 or messages[index - 1].get("sender") == "assistant"),
    )


def hear_paused_audios(
    db: Session,
    *,
    user_id: Any,
    conversation: AssistantConversation,
    download: Callable[[str], tuple[str | None, str]],
) -> int:
    """Transcribe los audios que el cliente mandó en la pausa (entonces no se escuchan, para no gastar el cupo)."""
    from app.services.musician_assistant import current_messages, extract_booking_fields_from_text_or_audio

    waiting = [m for m in _messages(conversation) if m.get("sender") == "client" and m.get("wa_media_id")][-MAX_AUDIOS:]
    heard: dict[str, str] = {}
    started = _time.monotonic()
    for message in reversed(waiting):  # primero el más reciente: es el que espera respuesta
        if _time.monotonic() - started > AUDIO_SECONDS:
            break
        audio, mime = download(str(message["wa_media_id"]))
        if not audio:
            continue
        try:
            result = extract_booking_fields_from_text_or_audio(
                audio_base64=audio, audio_mime_type=mime, usage_db=db, usage_user_id=user_id, usage_channel="whatsapp"
            )
        except AssistantQuotaExceeded:
            break
        transcript = str(result.get("transcript") or "").strip()
        if transcript:
            heard[str(message.get("id"))] = transcript[:4000]
    if heard:
        messages = [dict(m) for m in current_messages(conversation)]
        for message in messages:
            if message.get("id") in heard:
                message["text"] = heard[message["id"]]
                message.pop("wa_media_id", None)
        conversation.messages = messages
    db.commit()
    return len(heard)


def resume_instructions(has_pending: bool) -> str:
    """Lo que se le explica al modelo cuando el músico le devuelve el chat."""
    task = (
        "Contesta lo que el cliente dejó pendiente."
        if has_pending
        else "El cliente no ha escrito nada nuevo: retoma con un solo mensaje corto que ayude a cerrar la reserva (pide "
        "solo lo que falte o envía el enlace si ya está todo)."
    )
    return (
        "\nEl músico atendió este chat y ahora te lo devuelve. Lee toda la conversación, incluido lo que él escribió. "
        "Antes de responder, llama a `update_reservation` con los datos del evento que se dijeron mientras él atendía y "
        "que falten en el estado de la reserva. "
        f"{task} No saludes de nuevo, no digas que el chat estuvo en pausa, no repitas lo que ya se respondió y no "
        "contradigas lo que el músico acordó. Donde diga «🎤 Audio», «📷 Foto» o similar, no sabes qué contenía: no lo "
        "supongas."
    )


# Entrada del turno cuando el cliente no dejó nada pendiente: el modelo necesita un último paso al cual responder.
CONTINUE_INPUT = "(Aviso del sistema, el cliente no lo ve: el músico te devolvió el chat. Continúa la conversación.)"
