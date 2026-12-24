"""Cola por chat de WhatsApp: junta los mensajes seguidos de un cliente y atiende un turno a la vez.

Meta entrega cada mensaje en una petición distinta. Cada una guarda su mensaje aquí, espera unos segundos dentro de la
misma petición (Cloud Run corta la CPU después de responder, así que no sirve una tarea posterior) y luego intenta
atender el chat:

- si el cliente siguió escribiendo, no hace nada: la petición del último mensaje atiende todos juntos;
- si otra petición ya está atendiendo ese chat, tampoco: esa recoge lo que llegó mientras tanto antes de terminar.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.models.musician_assistant import WhatsAppPendingMessage

# Si la petición que atendía el chat murió, otra puede tomarlo pasado este tiempo.
TURN_LEASE_SECONDS = 90


@dataclass(frozen=True)
class QueuedTurn:
    text: str
    client_name: str


def enqueue(db: Session, *, user_id: Any, client_phone: str, client_name: str, body: str) -> None:
    db.add(WhatsAppPendingMessage(user_id=user_id, client_phone=client_phone, client_name=client_name[:120], body=body))
    db.commit()


_READY = text(
    """
    SELECT max(created_at) <= clock_timestamp() - make_interval(secs => :quiet)
        OR min(created_at) <= clock_timestamp() - make_interval(secs => :max_wait)
    FROM whatsapp_pending_message WHERE user_id = :user_id AND client_phone = :phone
    """
)


def has_ready_messages(db: Session, *, user_id: Any, client_phone: str, quiet: float, max_wait: float) -> bool:
    """True si hay mensajes y el cliente ya dejó de escribir (o lleva demasiado esperando)."""
    ready = db.execute(_READY, {"user_id": user_id, "phone": client_phone, "quiet": quiet, "max_wait": max_wait}).scalar()
    db.commit()
    return bool(ready)


def take_messages(db: Session, *, user_id: Any, client_phone: str) -> QueuedTurn | None:
    """Saca de la cola todo lo pendiente del chat, en orden y unido en un solo turno."""
    rows = (
        db.query(WhatsAppPendingMessage)
        .filter(WhatsAppPendingMessage.user_id == user_id, WhatsAppPendingMessage.client_phone == client_phone)
        .order_by(WhatsAppPendingMessage.created_at, WhatsAppPendingMessage.id)
        .with_for_update()
        .all()
    )
    if not rows:
        db.commit()
        return None
    turn = QueuedTurn(text="\n".join(r.body for r in rows), client_name=rows[-1].client_name)
    for row in rows:
        db.delete(row)
    db.commit()
    return turn


def _lock_key(user_id: Any, client_phone: str) -> str:
    return f"chat_turn:{user_id}:{client_phone}"[:120]


def try_lock_chat(db: Session, *, user_id: Any, client_phone: str) -> bool:
    """Toma el chat para atenderlo. False si ya lo está atendiendo otra petición."""
    row = db.execute(
        text(
            """
            INSERT INTO assistant_usage_counter (key, count, updated_at) VALUES (:key, 1, clock_timestamp())
            ON CONFLICT (key) DO UPDATE SET updated_at = clock_timestamp()
                WHERE assistant_usage_counter.updated_at < clock_timestamp() - make_interval(secs => :lease)
            RETURNING key
            """
        ),
        {"key": _lock_key(user_id, client_phone), "lease": TURN_LEASE_SECONDS},
    ).first()
    db.commit()
    return row is not None


def renew_chat(db: Session, *, user_id: Any, client_phone: str) -> None:
    db.execute(
        text("UPDATE assistant_usage_counter SET updated_at = clock_timestamp() WHERE key = :key"),
        {"key": _lock_key(user_id, client_phone)},
    )
    db.commit()


def unlock_chat(db: Session, *, user_id: Any, client_phone: str) -> None:
    db.execute(text("DELETE FROM assistant_usage_counter WHERE key = :key"), {"key": _lock_key(user_id, client_phone)})
    db.commit()
