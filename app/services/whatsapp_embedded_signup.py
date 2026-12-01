"""Embedded Signup de WhatsApp (Meta): intercambia el código del músico por un token y deja el número listo.

El músico pulsa "Conectar WhatsApp" en Chivapp, Meta le muestra su propio flujo y el navegador nos entrega un
`code` de un solo uso (vive 5 minutos). Aquí, siempre desde el servidor, ese código se cambia por el token del
negocio, se localiza el número y se suscribe la app de Chivapp a la cuenta (WABA) para recibir sus webhooks.

Solo se atienden números que ya usan la app WhatsApp Business (coexistencia): el número ya está registrado,
así que no se llama a `/register`.
"""

from __future__ import annotations

import logging
from typing import Any

import httpx

from app.core.config import settings

logger = logging.getLogger(__name__)

GRAPH_TIMEOUT_SECONDS = 15.0


class EmbeddedSignupError(Exception):
    """Fallo al hablar con Meta; `status_code` es el que debe devolver el endpoint."""

    def __init__(self, message: str, status_code: int = 502):
        super().__init__(message)
        self.message = message
        self.status_code = status_code


def meta_app_id() -> str:
    return (
        (getattr(settings, "META_WHATSAPP_APP_ID", None) or "").strip()
        or (getattr(settings, "FACEBOOK_APP_ID", None) or "").strip()
    )


def embedded_signup_config_id() -> str:
    return (getattr(settings, "META_WHATSAPP_CONFIG_ID", None) or "").strip()


def is_embedded_signup_configured() -> bool:
    return bool(
        meta_app_id()
        and embedded_signup_config_id()
        and (getattr(settings, "META_WHATSAPP_APP_SECRET", None) or "").strip()
    )


def _graph_url(path: str) -> str:
    version = getattr(settings, "META_GRAPH_API_VERSION", "v25.0") or "v25.0"
    return f"https://graph.facebook.com/{version}/{path.lstrip('/')}"


def _meta_error_text(resp: httpx.Response) -> str:
    """Motivo que explica Meta, sin devolver el cuerpo completo (puede traer datos del negocio)."""
    try:
        err = (resp.json() or {}).get("error") or {}
        message = str(err.get("message") or "").strip()
        code = err.get("code")
        if message:
            return f"{message} (código {code})" if code is not None else message
    except Exception:
        pass
    return (resp.text or "")[:200]


def _request(
    method: str,
    path: str,
    *,
    token: str | None = None,
    params: dict[str, Any] | None = None,
    json_body: dict[str, Any] | None = None,
) -> dict[str, Any]:
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    try:
        with httpx.Client(timeout=GRAPH_TIMEOUT_SECONDS) as client:
            resp = client.request(method, _graph_url(path), headers=headers, params=params, json=json_body)
    except Exception as exc:
        logger.warning("No se pudo contactar a Meta (%s %s): %s", method, path, exc)
        raise EmbeddedSignupError("No se pudo contactar a Meta. Intenta de nuevo en un momento.") from exc
    if resp.status_code >= 400:
        reason = _meta_error_text(resp)
        logger.warning("Meta rechazó %s %s (HTTP %s): %s", method, path, resp.status_code, reason)
        raise EmbeddedSignupError(f"Meta rechazó la solicitud: {reason}", status_code=400)
    try:
        return resp.json() or {}
    except Exception as exc:
        raise EmbeddedSignupError("Meta devolvió una respuesta inesperada.") from exc


def exchange_code_for_token(code: str) -> str:
    """Cambia el `code` de Embedded Signup por el token del negocio. El secreto de la app nunca sale del servidor."""
    data = _request(
        "GET",
        "oauth/access_token",
        params={
            "client_id": meta_app_id(),
            "client_secret": (settings.META_WHATSAPP_APP_SECRET or "").strip(),
            "code": code,
        },
    )
    token = str(data.get("access_token") or "").strip()
    if not token:
        raise EmbeddedSignupError("Meta no devolvió un token. Vuelve a iniciar la conexión.")
    return token


def list_waba_phone_numbers(waba_id: str, token: str) -> list[dict[str, Any]]:
    data = _request(
        "GET",
        f"{waba_id}/phone_numbers",
        token=token,
        params={"fields": "id,display_phone_number,verified_name"},
    )
    return [row for row in (data.get("data") or []) if isinstance(row, dict) and row.get("id")]


def get_phone_number_info(phone_number_id: str, token: str) -> dict[str, Any]:
    return _request(
        "GET",
        phone_number_id,
        token=token,
        params={"fields": "id,display_phone_number,verified_name"},
    )


def subscribe_app_to_waba(waba_id: str, token: str) -> None:
    """Hace que Meta envíe a nuestro webhook los mensajes y ecos de esa cuenta."""
    data = _request("POST", f"{waba_id}/subscribed_apps", token=token)
    if data.get("success") is not True:
        raise EmbeddedSignupError("Meta no confirmó la suscripción de la cuenta de WhatsApp.")


COEXISTENCE_SYNC_TYPES = ("smb_app_state_sync", "history")


def request_app_data_sync(phone_number_id: str, token: str, sync_type: str) -> bool:
    """Pide a Meta la sincronización de contactos (`smb_app_state_sync`) o del historial (`history`).

    Meta exige pedirla dentro de las 24 horas siguientes a la conexión; si no, la cuenta debe desconectarse y
    repetir el flujo. Solo se puede pedir una vez por tipo. Chivapp no guarda lo que llega por esos webhooks
    (el endpoint solo procesa `messages` y ecos), pero la solicitud es obligatoria para mantener la conexión.
    Un fallo no impide la conexión: se registra y se devuelve False.
    """
    try:
        _request(
            "POST",
            f"{phone_number_id}/smb_app_data",
            token=token,
            json_body={"messaging_product": "whatsapp", "sync_type": sync_type},
        )
        return True
    except EmbeddedSignupError as exc:
        logger.warning("No se pudo pedir la sincronización '%s' (phone_number_id=%s): %s", sync_type, phone_number_id, exc.message)
        return False


def unsubscribe_app_from_waba(waba_id: str, token: str) -> bool:
    """Deja de recibir webhooks de esa cuenta. Si falla se registra y el resto de la desconexión sigue."""
    try:
        _request("DELETE", f"{waba_id}/subscribed_apps", token=token)
        return True
    except EmbeddedSignupError:
        return False
