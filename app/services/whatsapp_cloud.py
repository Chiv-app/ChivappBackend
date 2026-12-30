"""Cliente oficial de WhatsApp Cloud API (Meta) para Chivapp.

Soporta mensajes gratuitos dentro de la ventana de servicio de 24 h:
1. Indicador "escribiendo..." + confirmación de lectura (✓✓).
2. Botón CTA URL (`cta_url`) para enlaces de reserva/pago (`/p/<token>`).
3. Botones de respuesta rápida (`button`, máx. 3).
4. Listas interactivas (`list`, hasta 10 opciones).
5. Solicitud nativa de ubicación GPS (`location_request_message`).
6. Envío de fotos del portafolio del músico (`image`).

Cada formato interactivo hace fallback automático a texto plano si Meta rechaza el payload,
para que el cliente nunca se quede sin respuesta.
"""

from __future__ import annotations

import contextvars
import logging
from dataclasses import dataclass
from typing import Any

import httpx

from app.core.config import settings
from app.services.whatsapp_contacts import is_user_id

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class WhatsAppSendError:
    """Por qué Meta no aceptó un envío."""

    http_status: int | None = None
    code: str | None = None
    message: str = ""


# Resultado del último envío de este contexto (cada petición corre en el suyo). None = Meta lo aceptó.
_LAST_SEND_ERROR: contextvars.ContextVar[WhatsAppSendError | None] = contextvars.ContextVar(
    "whatsapp_last_send_error", default=None
)


# Id que Meta le dio al último mensaje aceptado: con él avisa después si no pudo entregarlo.
_LAST_SENT_ID: contextvars.ContextVar[str | None] = contextvars.ContextVar("whatsapp_last_sent_id", default=None)


def reset_send_error() -> None:
    _LAST_SEND_ERROR.set(None)
    _LAST_SENT_ID.set(None)


def last_sent_ids() -> list[str]:
    sent_id = _LAST_SENT_ID.get()
    return [sent_id] if sent_id else []


def _parse_sent_id(resp: httpx.Response) -> str | None:
    try:
        return str(resp.json()["messages"][0]["id"])[:200] or None
    except Exception:
        return None


def last_send_error() -> WhatsAppSendError | None:
    return _LAST_SEND_ERROR.get()


def _parse_send_error(resp: httpx.Response) -> WhatsAppSendError:
    code: str | None = None
    message = ""
    try:
        error = (resp.json() or {}).get("error") or {}
        code = str(error["code"]) if error.get("code") is not None else None
        details = error.get("error_data") if isinstance(error.get("error_data"), dict) else {}
        message = str(details.get("details") or error.get("message") or "")
    except Exception:
        message = ""
    return WhatsAppSendError(http_status=resp.status_code, code=code, message=message[:300])


def _graph_messages_url(phone_number_id: str) -> str:
    version = getattr(settings, "META_GRAPH_API_VERSION", "v25.0") or "v25.0"
    return f"https://graph.facebook.com/{version}/{phone_number_id}/messages"


def _recipient(address: str) -> dict[str, str]:
    """A un cliente que no muestra su número se le escribe con su identificador de Meta, en otro campo."""
    return {"recipient": address} if is_user_id(address) else {"to": address}


def _post_whatsapp_payload(
    *,
    phone_number_id: str,
    access_token: str | None,
    payload: dict[str, Any],
    timeout: float = 15.0,
) -> bool:
    if not phone_number_id or not access_token:
        _LAST_SEND_ERROR.set(WhatsAppSendError(code="token_missing", message="El canal no tiene un acceso válido."))
        return False
    try:
        with httpx.Client(timeout=timeout) as client:
            resp = client.post(
                _graph_messages_url(phone_number_id),
                headers={
                    "Authorization": f"Bearer {access_token}",
                    "Content-Type": "application/json",
                },
                json=payload,
            )
            if resp.status_code >= 400:
                logger.warning(
                    "WhatsApp Cloud API rechazó el envío (phone_number_id=%s, HTTP %s): %s",
                    phone_number_id,
                    resp.status_code,
                    (resp.text or "")[:300],
                )
                _LAST_SEND_ERROR.set(_parse_send_error(resp))
                return False
            _LAST_SEND_ERROR.set(None)
            _LAST_SENT_ID.set(_parse_sent_id(resp))
            return True
    except (httpx.ReadTimeout, httpx.WriteTimeout, httpx.RemoteProtocolError, httpx.ReadError) as exc:
        # Meta pudo recibirlo: no se sabe si llegó, así que no se reenvía de otra forma.
        logger.warning("WhatsApp Cloud API no confirmó el envío: %s", exc)
        _LAST_SEND_ERROR.set(WhatsAppSendError(code="unconfirmed", message="WhatsApp no confirmó si el mensaje llegó."))
        return False
    except Exception as exc:
        logger.warning("Fallo enviando mensaje a WhatsApp Cloud API: %s", exc)
        _LAST_SEND_ERROR.set(WhatsAppSendError(code="network", message="No se pudo contactar a WhatsApp."))
        return False


def _maybe_delivered() -> bool:
    """El último envío quedó sin confirmar: repetirlo como texto podría duplicarle el mensaje al cliente."""
    error = _LAST_SEND_ERROR.get()
    return error is not None and error.code == "unconfirmed"


def send_typing_indicator(
    *,
    phone_number_id: str,
    access_token: str | None,
    message_id: str | None,
) -> bool:
    """Marca el mensaje entrante como leído (✓✓) y activa el indicador 'escribiendo...' en WhatsApp."""
    if not phone_number_id or not access_token or not message_id:
        return False
    payload = {
        "messaging_product": "whatsapp",
        "status": "read",
        "message_id": message_id,
        "typing_indicator": {"type": "text"},
    }
    return _post_whatsapp_payload(
        phone_number_id=phone_number_id,
        access_token=access_token,
        payload=payload,
        timeout=5.0,
    )


def send_text_message(
    *,
    phone_number_id: str,
    access_token: str | None,
    to_phone: str,
    text: str,
) -> bool:
    if not to_phone or not text:
        return False
    return _post_whatsapp_payload(
        phone_number_id=phone_number_id,
        access_token=access_token,
        payload={
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            **_recipient(to_phone),
            "type": "text",
            "text": {"preview_url": True, "body": text[:4096]},
        },
    )


def send_cta_url_message(
    *,
    phone_number_id: str,
    access_token: str | None,
    to_phone: str,
    body_text: str,
    button_text: str,
    url: str,
    footer_text: str | None = "Pago protegido en Chivapp",
) -> bool:
    """Envía un mensaje con botón nativo CTA URL. Si falla, hace fallback a texto plano."""
    if not to_phone or not body_text or not url:
        return False
    interactive: dict[str, Any] = {
        "type": "cta_url",
        "body": {"text": body_text[:1024]},
        "action": {
            "name": "cta_url",
            "parameters": {
                "display_text": (button_text or "Reservar ahora")[:20],
                "url": url,
            },
        },
    }
    if footer_text:
        interactive["footer"] = {"text": footer_text[:60]}

    ok = _post_whatsapp_payload(
        phone_number_id=phone_number_id,
        access_token=access_token,
        payload={
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            **_recipient(to_phone),
            "type": "interactive",
            "interactive": interactive,
        },
    )
    if not ok and _maybe_delivered():
        return False
    if not ok:
        fallback_text = body_text if url in body_text else f"{body_text}\n\n👉 {url}"
        return send_text_message(
            phone_number_id=phone_number_id,
            access_token=access_token,
            to_phone=to_phone,
            text=fallback_text,
        )
    return True


def send_reply_buttons_message(
    *,
    phone_number_id: str,
    access_token: str | None,
    to_phone: str,
    body_text: str,
    buttons: list[dict[str, str]],
    footer_text: str | None = None,
) -> bool:
    """Envía hasta 3 botones de respuesta rápida (título máx. 20 caracteres)."""
    cleaned: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for idx, btn in enumerate(buttons[:3]):
        title = str(btn.get("title") or "").strip()[:20]
        if not title:
            continue
        btn_id = str(btn.get("id") or f"btn_{idx + 1}").strip()[:256]
        if btn_id in seen_ids:
            btn_id = f"{btn_id}_{idx + 1}"
        seen_ids.add(btn_id)
        cleaned.append({"type": "reply", "reply": {"id": btn_id, "title": title}})

    if not cleaned:
        return send_text_message(
            phone_number_id=phone_number_id,
            access_token=access_token,
            to_phone=to_phone,
            text=body_text,
        )

    interactive: dict[str, Any] = {
        "type": "button",
        "body": {"text": body_text[:1024]},
        "action": {"buttons": cleaned},
    }
    if footer_text:
        interactive["footer"] = {"text": footer_text[:60]}

    ok = _post_whatsapp_payload(
        phone_number_id=phone_number_id,
        access_token=access_token,
        payload={
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            **_recipient(to_phone),
            "type": "interactive",
            "interactive": interactive,
        },
    )
    if not ok and _maybe_delivered():
        return False
    if not ok:
        return send_text_message(
            phone_number_id=phone_number_id,
            access_token=access_token,
            to_phone=to_phone,
            text=body_text,
        )
    return True


def send_list_message(
    *,
    phone_number_id: str,
    access_token: str | None,
    to_phone: str,
    body_text: str,
    button_label: str,
    section_title: str,
    rows: list[dict[str, str]],
    footer_text: str | None = None,
) -> bool:
    """Envía una lista desplegable interactiva (hasta 10 filas) con fallback a texto plano."""
    cleaned_rows: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for idx, row in enumerate(rows[:10]):
        title = str(row.get("title") or "").strip()[:24]
        if not title:
            continue
        row_id = str(row.get("id") or f"row_{idx + 1}").strip()[:200]
        if row_id in seen_ids:
            row_id = f"{row_id}_{idx + 1}"
        seen_ids.add(row_id)
        entry: dict[str, Any] = {"id": row_id, "title": title}
        desc = str(row.get("description") or "").strip()[:72]
        if desc:
            entry["description"] = desc
        cleaned_rows.append(entry)

    if not cleaned_rows:
        return send_text_message(
            phone_number_id=phone_number_id,
            access_token=access_token,
            to_phone=to_phone,
            text=body_text,
        )

    interactive: dict[str, Any] = {
        "type": "list",
        "body": {"text": body_text[:1024]},
        "action": {
            "button": (button_label or "Ver opciones")[:20],
            "sections": [
                {
                    "title": (section_title or "Opciones")[:24],
                    "rows": cleaned_rows,
                }
            ],
        },
    }
    if footer_text:
        interactive["footer"] = {"text": footer_text[:60]}

    ok = _post_whatsapp_payload(
        phone_number_id=phone_number_id,
        access_token=access_token,
        payload={
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            **_recipient(to_phone),
            "type": "interactive",
            "interactive": interactive,
        },
    )
    if not ok and _maybe_delivered():
        return False
    if not ok:
        return send_text_message(
            phone_number_id=phone_number_id,
            access_token=access_token,
            to_phone=to_phone,
            text=body_text,
        )
    return True


def send_location_request_message(
    *,
    phone_number_id: str,
    access_token: str | None,
    to_phone: str,
    body_text: str,
) -> bool:
    """Envía el botón nativo de WhatsApp 'Enviar ubicación' para capturar el pin GPS del evento."""
    if not to_phone or not body_text:
        return False
    ok = _post_whatsapp_payload(
        phone_number_id=phone_number_id,
        access_token=access_token,
        payload={
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            **_recipient(to_phone),
            "type": "interactive",
            "interactive": {
                "type": "location_request_message",
                "body": {"text": body_text[:1024]},
                "action": {"name": "send_location"},
            },
        },
    )
    if not ok and _maybe_delivered():
        return False
    if not ok:
        return send_text_message(
            phone_number_id=phone_number_id,
            access_token=access_token,
            to_phone=to_phone,
            text=body_text,
        )
    return True


def upload_image(*, phone_number_id: str, access_token: str | None, content: bytes) -> str | None:
    """Sube un JPG a WhatsApp y devuelve su id. None si no lo aceptó.

    Con un enlace, Meta descarga la foto después de aceptar el mensaje: si no puede, nadie se entera a tiempo.
    """
    if not phone_number_id or not access_token:
        return None
    try:
        with httpx.Client(timeout=20.0) as client:
            resp = client.post(
                _graph_messages_url(phone_number_id).removesuffix("messages") + "media",
                headers={"Authorization": f"Bearer {access_token}"},
                data={"messaging_product": "whatsapp", "type": "image/jpeg"},
                files={"file": ("foto.jpg", content, "image/jpeg")},
            )
        if resp.status_code >= 400:
            logger.warning("WhatsApp no aceptó una foto (HTTP %s): %s", resp.status_code, (resp.text or "")[:300])
            return None
        return str(resp.json().get("id") or "") or None
    except Exception as exc:
        logger.warning("No se pudo subir una foto a WhatsApp: %s", exc)
        return None


def send_image_message(
    *,
    phone_number_id: str,
    access_token: str | None,
    to_phone: str,
    image_url: str | None = None,
    media_id: str | None = None,
    caption: str | None = None,
) -> bool:
    """Envía una imagen: una pública (`image_url`) o una ya subida a WhatsApp (`media_id`)."""
    if not to_phone or not (image_url or media_id):
        return False
    image_obj: dict[str, Any] = {"id": media_id} if media_id else {"link": image_url}
    if caption:
        image_obj["caption"] = caption[:1024]
    return _post_whatsapp_payload(
        phone_number_id=phone_number_id,
        access_token=access_token,
        payload={
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            **_recipient(to_phone),
            "type": "image",
            "image": image_obj,
        },
    )


def dispatch_assistant_whatsapp_reply(
    *,
    phone_number_id: str,
    access_token: str | None,
    to_phone: str,
    reply_text: str,
    booking_link_url: str | None = None,
    whatsapp_actions: dict[str, Any] | None = None,
) -> bool:
    """Orquesta el envío enriquecido por WhatsApp según las acciones del turno del asistente."""
    actions = whatsapp_actions or {}

    # Las fotos y videos van antes, con `assistant_media.send_attachments`.
    # 1. Enlace de reserva/pago -> botón nativo CTA URL
    if booking_link_url:
        return send_cta_url_message(
            phone_number_id=phone_number_id,
            access_token=access_token,
            to_phone=to_phone,
            body_text=reply_text,
            button_text="Reservar y pagar",
            url=booking_link_url,
        )

    # 2. Lista interactiva (p. ej. paquetes o tipos de evento)
    interactive_list = actions.get("list")
    if isinstance(interactive_list, dict) and interactive_list.get("rows"):
        return send_list_message(
            phone_number_id=phone_number_id,
            access_token=access_token,
            to_phone=to_phone,
            body_text=reply_text,
            button_label=str(interactive_list.get("button_label") or "Ver opciones"),
            section_title=str(interactive_list.get("section_title") or "Opciones"),
            rows=list(interactive_list["rows"]),
            footer_text=str(interactive_list.get("footer") or "") or None,
        )

    # 3. Solicitud nativa de ubicación GPS cuando solo falta la dirección
    if actions.get("request_location"):
        return send_location_request_message(
            phone_number_id=phone_number_id,
            access_token=access_token,
            to_phone=to_phone,
            body_text=reply_text,
        )

    # 4. Botones de respuesta rápida (máx. 3)
    buttons = actions.get("buttons")
    if isinstance(buttons, list) and buttons:
        return send_reply_buttons_message(
            phone_number_id=phone_number_id,
            access_token=access_token,
            to_phone=to_phone,
            body_text=reply_text,
            buttons=buttons,
        )

    # 5. Fallback estándar: texto con vista previa de enlaces
    return send_text_message(
        phone_number_id=phone_number_id,
        access_token=access_token,
        to_phone=to_phone,
        text=reply_text,
    )
