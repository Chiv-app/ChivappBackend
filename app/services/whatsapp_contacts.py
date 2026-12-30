"""Quién escribe por WhatsApp: el número, el identificador de Meta y el nombre de usuario de una misma persona.

Quien usa un nombre de usuario de WhatsApp puede escribir sin mostrar su número: Meta manda entonces solo su
identificador (`user_id`, p. ej. «PE.1349…»). Aquí se guarda qué datos son de la misma persona para tener un solo chat
con ella y para que un bloqueo valga la escriba como la escriba.

«Dirección» es lo que identifica el chat dentro del webhook y a donde se responde: el número con código de país o, si no
se conoce, el identificador de Meta.
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any

from sqlalchemy import or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.musician_assistant import (
    AssistantConversation,
    AssistantPendingQuestion,
    MusicianWhatsAppChannel,
    WhatsAppContact,
)
from app.models.notification import Notification
from app.services import whatsapp_queue
from app.services.uniqueness import normalize_phone

_USER_ID = re.compile(r"^[A-Z]{2}\.(?:ENT\.)?[A-Za-z0-9]{1,140}$")
_USERNAME = re.compile(r"^[a-z0-9._]{3,35}$")


def is_user_id(value: str | None) -> bool:
    """True si es un identificador de Meta y no un teléfono."""
    return bool(_USER_ID.match(value or ""))


def clean_username(value: str | None) -> str | None:
    name = (value or "").strip().lstrip("@").lower()
    return name if _USERNAME.match(name) else None


def contact_key(value: str | None) -> str | None:
    """Forma única de un dato de contacto: teléfono sin el 51, identificador de Meta o «@usuario»."""
    raw = (value or "").strip()
    if is_user_id(raw):
        return raw
    if raw.startswith("@"):
        username = clean_username(raw)
        return f"@{username}" if username else None
    return normalize_phone(raw)


def to_whatsapp_e164(phone: str) -> str:
    """Restaura código de país 51 para móviles peruanos guardados sin prefijo."""
    digits = re.sub(r"\D", "", phone or "")
    if len(digits) == 9 and digits.startswith("9"):
        return f"51{digits}"
    return digits


def _keys(phone: str | None, wa_user_id: str | None, username: str | None) -> set[str]:
    return {k for k in (contact_key(phone), wa_user_id, f"@{username}" if username else None) if k}


def conversation_keys(conversation: AssistantConversation) -> set[str]:
    return _keys(conversation.client_phone, conversation.client_wa_user_id, conversation.client_username)


def conversation_address(conversation: AssistantConversation) -> str | None:
    """A dónde se le escribe a este cliente."""
    if conversation.client_phone:
        return to_whatsapp_e164(conversation.client_phone)
    return conversation.client_wa_user_id


def contact_address(contact: WhatsAppContact) -> str:
    return to_whatsapp_e164(contact.phone) if contact.phone else contact.wa_user_id


def blocked_keys(channel: MusicianWhatsAppChannel) -> set[str]:
    return {k for k in map(contact_key, channel.ignored_phones or []) if k}


def find_contact(db: Session, user_id: Any, address: str | None) -> WhatsAppContact | None:
    key = contact_key(address)
    if not key:
        return None
    column = WhatsAppContact.wa_user_id if is_user_id(key) else WhatsAppContact.phone
    return db.query(WhatsAppContact).filter(WhatsAppContact.user_id == user_id, column == key).first()


def address_keys(db: Session, user_id: Any, address: str | None) -> set[str]:
    """Todos los datos conocidos de quien escribe desde esta dirección."""
    key = contact_key(address)
    contact = find_contact(db, user_id, address)
    return ({key} if key else set()) | (_keys(contact.phone, contact.wa_user_id, contact.username) if contact else set())


def conversation_fields(db: Session, user_id: Any, address: str) -> dict[str, str | None]:
    """Datos de contacto con los que nace el chat de esta persona."""
    contact = find_contact(db, user_id, address)
    if contact is not None:
        return {
            "client_phone": contact.phone,
            "client_wa_user_id": contact.wa_user_id,
            "client_username": contact.username,
        }
    key = contact_key(address)
    return {"client_wa_user_id": key} if is_user_id(key) else {"client_phone": key or address}


def learn_contact(
    db: Session,
    user_id: Any,
    *,
    phone: str | None = None,
    wa_user_id: str | None = None,
    username: str | None = None,
) -> str | None:
    """Anota qué datos llegaron juntos y devuelve la dirección del chat. None si no llegó ninguno que sirva.

    Hace commit: un bloqueado se descarta enseguida y aun así hay que recordar que ese identificador es suyo.
    """
    raw_phone = (phone or "").strip()
    norm_phone = normalize_phone(raw_phone)
    wa_user_id = (wa_user_id or "").strip()
    if not is_user_id(wa_user_id):
        return raw_phone or None
    username = clean_username(username)
    try:
        contact = _save_contact(db, user_id, norm_phone, wa_user_id, username)
        db.commit()
    except IntegrityError:
        # Dos mensajes de la misma persona a la vez: el otro ya la guardó.
        db.rollback()
        contact = _save_contact(db, user_id, norm_phone, wa_user_id, username)
        db.commit()
    _link_conversations(db, contact)
    return contact_address(contact)


def _save_contact(
    db: Session, user_id: Any, phone: str | None, wa_user_id: str, username: str | None
) -> WhatsAppContact:
    contacts = db.query(WhatsAppContact).filter(WhatsAppContact.user_id == user_id)
    contact = contacts.filter(WhatsAppContact.wa_user_id == wa_user_id).first()
    if contact is not None and (not phone or contact.phone == phone) and (not username or contact.username == username):
        return contact
    # Un número o un nombre de usuario tiene un solo dueño: si pasó a otra persona, la anterior lo pierde.
    others = contacts.filter(WhatsAppContact.wa_user_id != wa_user_id)
    if phone:
        others.filter(WhatsAppContact.phone == phone).update({"phone": None}, synchronize_session="fetch")
    if username:
        others.filter(WhatsAppContact.username == username).update({"username": None}, synchronize_session="fetch")
    if contact is None:
        contact = WhatsAppContact(user_id=user_id, wa_user_id=wa_user_id)
        db.add(contact)
    contact.phone = phone or contact.phone
    contact.username = username or contact.username
    db.flush()
    return contact


def pin_blocked_username(db: Session, channel: MusicianWhatsAppChannel, address: str) -> None:
    """Un bloqueo por «@usuario» pasa a su identificador de Meta: así vale aunque la persona cambie de nombre de usuario
    (y no alcanza a quien tome ese nombre después)."""
    contact = find_contact(db, channel.user_id, address)
    if contact is None or not contact.username or f"@{contact.username}" not in blocked_keys(channel):
        return
    replace_blocked(channel, {f"@{contact.username}"}, contact.wa_user_id, note=f"@{contact.username}")
    db.commit()


def replace_blocked(channel: MusicianWhatsAppChannel, old: set[str], new: str | None, note: str | None = None) -> None:
    """Cambia en la lista de bloqueados los datos `old` de una persona por `new` (o los quita), con su nombre."""
    labels = {contact_key(k): v for k, v in dict(channel.ignored_contact_labels or {}).items()}
    label = next((labels[k] for k in sorted(old) if labels.get(k)), None)
    keys = [k for k in dict.fromkeys(map(contact_key, channel.ignored_phones or [])) if k and k not in old]
    labels = {k: v for k, v in labels.items() if k in keys}
    if new:
        if new not in keys:
            keys.append(new)
        if note and note not in (label or ""):
            label = f"{label[:40]} ({note})" if label else note
        if label:
            labels.setdefault(new, label[:80])
    channel.ignored_phones = keys
    channel.ignored_contact_labels = labels


def change_contact_identity(
    db: Session,
    channel: MusicianWhatsAppChannel,
    *,
    previous_user_id: str | None,
    previous_phone: str | None,
    new_user_id: str | None,
    new_phone: str | None,
    number_changed: bool,
) -> None:
    """La persona cambió de número y Meta le dio otro identificador: su chat y su bloqueo pasan a los datos nuevos."""
    user_id = channel.user_id
    new_phone = normalize_phone(new_phone)
    new_user_id = new_user_id if is_user_id(new_user_id) else None
    previous_phone = normalize_phone(previous_phone)
    old_address = previous_user_id if is_user_id(previous_user_id) else previous_phone
    if not old_address or not (new_user_id or new_phone):
        return
    contact = find_contact(db, user_id, old_address) or find_contact(db, user_id, previous_phone)
    old_keys = address_keys(db, user_id, old_address) | ({previous_phone} if previous_phone else set())
    username = contact.username if contact else None
    if not number_changed and contact is not None:
        new_phone = new_phone or contact.phone
    if contact is not None:
        db.delete(contact)
        db.flush()
    if new_user_id:
        _save_contact(db, user_id, new_phone, new_user_id, username)

    old_phones = [k for k in old_keys if not k.startswith("@") and not is_user_id(k)]
    old_ids = [k for k in old_keys if is_user_id(k)]
    for conversation in _whatsapp_chats(db, user_id, old_phones, old_ids):
        conversation.client_phone = new_phone
        conversation.client_wa_user_id = new_user_id
    if old_keys & blocked_keys(channel):
        replace_blocked(channel, old_keys, new_phone or new_user_id)
    db.commit()
    contact = find_contact(db, user_id, new_user_id)
    if contact is not None:
        _link_conversations(db, contact)


def _whatsapp_chats(db: Session, user_id: Any, phones: list[str], user_ids: list[str]) -> list[AssistantConversation]:
    return (
        db.query(AssistantConversation)
        .filter(
            AssistantConversation.user_id == user_id,
            AssistantConversation.channel == "whatsapp",
            or_(AssistantConversation.client_phone.in_(phones), AssistantConversation.client_wa_user_id.in_(user_ids)),
        )
        .order_by(AssistantConversation.updated_at.desc())
        .all()
    )


def _link_conversations(db: Session, contact: WhatsAppContact) -> None:
    """Pone al día los datos del chat de esta persona y une los que quedaron separados (uno por número, otro sin él)."""
    phones = [contact.phone] if contact.phone else []
    chats = _whatsapp_chats(db, contact.user_id, phones, [contact.wa_user_id])
    if len(chats) > 1:
        chats = _merge_locked(db, contact, phones)
    for chat in chats[:1]:
        values = {
            "client_phone": contact.phone or chat.client_phone,
            "client_wa_user_id": contact.wa_user_id,
            "client_username": contact.username,
        }
        for name, value in values.items():
            if getattr(chat, name) != value:
                setattr(chat, name, value)
    db.commit()


def _merge_locked(db: Session, contact: WhatsAppContact, phones: list[str]) -> list[AssistantConversation]:
    """Une los chats solo si nadie los está atendiendo; si no, lo hará el siguiente mensaje."""
    user_id, wa_user_id = contact.user_id, contact.wa_user_id
    addresses = [*(to_whatsapp_e164(p) for p in phones), wa_user_id]
    locked: list[str] = []
    try:
        for address in addresses:
            if not whatsapp_queue.try_lock_chat(db, user_id=user_id, client_phone=address):
                return []
            locked.append(address)
        db.expire_all()
        chats = _whatsapp_chats(db, user_id, phones, [wa_user_id])
        target = next((c for c in chats if c.client_phone), chats[0]) if chats else None
        for source in chats:
            if source is not target:
                _merge_into(db, target, source)
        db.commit()
        return [target] if target else []
    finally:
        db.rollback()
        for address in locked:
            whatsapp_queue.unlock_chat(db, user_id=user_id, client_phone=address)


def _silence_rank(chat: AssistantConversation) -> int:
    """Cuánto pesa que la IA calle en un chat: al unir dos, manda el silencio más firme."""
    if chat.status == "needs_musician":
        return 3
    if chat.status == "paused_by_musician":
        return 2 if chat.paused_until is None else 1
    return 0


def _is_unread(chat: AssistantConversation) -> bool:
    written, read = chat.last_client_message_at, chat.last_read_at
    return written is not None and (read is None or read < written)


def _merge_into(db: Session, target: AssistantConversation, source: AssistantConversation) -> None:
    newer = max((target, source), key=lambda c: c.last_message_at or datetime.min)
    older = source if newer is target else target
    unread = _is_unread(target) or _is_unread(source)
    if _silence_rank(source) > _silence_rank(target):
        target.status, target.paused_until = source.status, source.paused_until
        target.escalation_reason = source.escalation_reason
    target.messages = sorted(
        [*(target.messages or []), *(source.messages or [])], key=lambda m: str(m.get("created_at") or "")
    )
    target.extracted_data = dict(newer.extracted_data or older.extracted_data or {})
    target.last_booking_link_id = newer.last_booking_link_id or older.last_booking_link_id
    target.client_name = newer.client_name or older.client_name
    target.last_interaction_id = None
    target.musician_paused_at = max((c.musician_paused_at for c in (target, source) if c.musician_paused_at), default=None)
    target.last_message_at = newer.last_message_at
    target.last_client_message_at = max(
        (c.last_client_message_at for c in (target, source) if c.last_client_message_at), default=None
    )
    target.last_read_at = None if unread else (target.last_read_at or source.last_read_at)
    target.archived_at = target.archived_at if target.archived_at and source.archived_at else None
    target.deleted_at = target.deleted_at if target.deleted_at and source.deleted_at else None

    old_id, new_id = str(source.id), str(target.id)
    for pending in db.query(AssistantPendingQuestion).filter(
        or_(
            AssistantPendingQuestion.conversation_id == source.id,
            AssistantPendingQuestion.conversation_ids.contains([old_id]),
        )
    ):
        ids = [new_id if str(i) == old_id else str(i) for i in (pending.conversation_ids or [])]
        pending.conversation_ids = list(dict.fromkeys(ids))
        if pending.conversation_id == source.id:
            pending.conversation_id = target.id
    for notice in db.query(Notification).filter(
        Notification.user_id == source.user_id, Notification.meta["conversation_id"].astext == old_id
    ):
        meta = dict(notice.meta or {})
        meta["conversation_id"] = new_id
        meta["link"] = str(meta.get("link") or "").replace(old_id, new_id) or None
        notice.meta = meta
    db.flush()
    db.delete(source)


def forget_contact(db: Session, user_id: Any, keys: set[str]) -> None:
    """Al eliminar un chat se borran también los datos que unían a esa persona."""
    db.query(WhatsAppContact).filter(
        WhatsAppContact.user_id == user_id, or_(WhatsAppContact.phone.in_(keys), WhatsAppContact.wa_user_id.in_(keys))
    ).delete(synchronize_session=False)
