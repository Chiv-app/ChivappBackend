"""Conectar WhatsApp con Embedded Signup: el código de Meta se cambia por token en el servidor y el número queda suscrito."""

from __future__ import annotations

import hashlib
import hmac
import json
import uuid
from datetime import datetime

import pytest
from sqlalchemy.orm import Session

import app.services.musician_assistant as assistant_svc
from app.core.config import settings
from app.core.jwt import create_access_token
from app.models.musician_assistant import MusicianWhatsAppChannel
from app.models.user import User, UserRole
from app.services import whatsapp_embedded_signup as signup

pytestmark = pytest.mark.db

URL = "/api/v1/assistant/whatsapp/embedded-signup"
WABA_ID = "222333444555"
PHONE_ID = "109876543210"
BUSINESS_TOKEN = "EAAB-business-token"
CODE = "AQD-codigo-de-un-solo-uso"


def _musician(db: Session) -> User:
    user = User(
        email=f"es_{uuid.uuid4().hex[:8]}@test.com",
        fullname="Carlos",
        role=UserRole.musician,
        is_active=True,
        is_verified=True,
        email_verified_at=datetime.utcnow(),
    )
    db.add(user)
    db.commit()
    return user


def _login(client, user: User) -> None:
    client.cookies.clear()
    client.cookies.set(
        "access_token",
        create_access_token(subject=str(user.id), role=user.role.value, version=user.token_version or 0),
    )


@pytest.fixture
def configured(monkeypatch):
    monkeypatch.setattr(settings, "META_WHATSAPP_APP_ID", "1234567890")
    monkeypatch.setattr(settings, "META_WHATSAPP_APP_SECRET", "test-meta-app-secret")
    monkeypatch.setattr(settings, "META_WHATSAPP_CONFIG_ID", "9988776655")


@pytest.fixture
def graph(monkeypatch):
    """Meta simulada: registra cada llamada a la Graph API y devuelve respuestas de un número ya registrado."""
    calls: list[dict] = []

    def fake_request(method, path, *, token=None, params=None, json_body=None):
        calls.append({"method": method, "path": path, "token": token, "params": params, "json": json_body})
        if path == f"{PHONE_ID}/smb_app_data":
            return {"messaging_product": "whatsapp", "request_id": "req-1"}
        if path == "oauth/access_token":
            return {"access_token": BUSINESS_TOKEN, "token_type": "bearer"}
        if path == f"{WABA_ID}/phone_numbers":
            return {"data": [{"id": PHONE_ID, "display_phone_number": "+51 987 654 321"}]}
        if path == PHONE_ID:
            return {"id": PHONE_ID, "display_phone_number": "+51 987 654 321"}
        if path == f"{WABA_ID}/subscribed_apps":
            return {"success": True}
        raise AssertionError(f"Llamada inesperada a Meta: {method} {path}")

    monkeypatch.setattr(signup, "_request", fake_request)
    return calls


def test_connect_stores_encrypted_token_and_subscribes_the_waba(client, db_session, configured, graph):
    user = _musician(db_session)
    _login(client, user)

    res = client.post(URL, json={"code": CODE, "waba_id": WABA_ID})

    assert res.status_code == 200, res.text
    body = res.json()
    assert body["connected"] is True
    assert body["phone_number_id"] == PHONE_ID
    assert body["waba_id"] == WABA_ID
    assert body["display_phone_number"] == "+51 987 654 321"
    assert body["has_access_token"] is True
    assert BUSINESS_TOKEN not in res.text

    channel = db_session.query(MusicianWhatsAppChannel).filter_by(user_id=user.id).one()
    assert channel.access_token_encrypted != BUSINESS_TOKEN
    assert assistant_svc.decrypt_whatsapp_token(channel.access_token_encrypted) == BUSINESS_TOKEN

    exchange = next(c for c in graph if c["path"] == "oauth/access_token")
    assert exchange["params"]["code"] == CODE
    assert exchange["params"]["client_secret"] == "test-meta-app-secret"
    subscribe = next(c for c in graph if c["path"] == f"{WABA_ID}/subscribed_apps")
    assert subscribe["method"] == "POST"
    assert subscribe["token"] == BUSINESS_TOKEN
    # Coexistencia: el número ya está registrado, nunca se llama a /register.
    assert not any(c["path"].endswith("/register") for c in graph)


def test_connect_uses_the_phone_number_id_when_the_browser_sends_it(client, db_session, configured, graph):
    _login(client, _musician(db_session))

    res = client.post(URL, json={"code": CODE, "waba_id": WABA_ID, "phone_number_id": PHONE_ID})

    assert res.status_code == 200, res.text
    assert res.json()["phone_number_id"] == PHONE_ID
    assert not any(c["path"].endswith("/phone_numbers") for c in graph)


def test_phone_already_linked_to_another_musician_is_refused(client, db_session, configured, graph):
    other = _musician(db_session)
    db_session.add(MusicianWhatsAppChannel(user_id=other.id, phone_number_id=PHONE_ID, is_active=True))
    db_session.commit()
    _login(client, _musician(db_session))

    res = client.post(URL, json={"code": CODE, "waba_id": WABA_ID})

    assert res.status_code == 409
    # No se suscribe la cuenta si el número ya es de otro.
    assert not any(c["path"].endswith("/subscribed_apps") for c in graph)


def test_without_meta_configuration_the_endpoint_answers_503(client, db_session, monkeypatch, graph):
    monkeypatch.setattr(settings, "META_WHATSAPP_APP_ID", "")
    monkeypatch.setattr(settings, "FACEBOOK_APP_ID", "")
    monkeypatch.setattr(settings, "META_WHATSAPP_CONFIG_ID", "")
    _login(client, _musician(db_session))

    res = client.post(URL, json={"code": CODE, "waba_id": WABA_ID})

    assert res.status_code == 503
    assert graph == []


def test_meta_rejecting_the_code_is_reported_without_saving_anything(client, db_session, configured, monkeypatch):
    def rejecting(method, path, *, token=None, params=None, json_body=None):
        raise signup.EmbeddedSignupError("Meta rechazó la solicitud: código vencido (código 100)", status_code=400)

    monkeypatch.setattr(signup, "_request", rejecting)
    user = _musician(db_session)
    _login(client, user)

    res = client.post(URL, json={"code": CODE, "waba_id": WABA_ID})

    assert res.status_code == 400
    assert "código vencido" in res.json()["detail"]
    assert db_session.query(MusicianWhatsAppChannel).filter_by(user_id=user.id).first() is None


def test_waba_id_must_be_numeric(client, db_session, configured, graph):
    _login(client, _musician(db_session))

    res = client.post(URL, json={"code": CODE, "waba_id": "../../me"})

    assert res.status_code == 422
    assert graph == []


def test_connect_asks_meta_to_sync_contacts_and_history_once_each(client, db_session, configured, graph):
    _login(client, _musician(db_session))

    res = client.post(URL, json={"code": CODE, "waba_id": WABA_ID})

    assert res.status_code == 200, res.text
    syncs = [c for c in graph if c["path"] == f"{PHONE_ID}/smb_app_data"]
    assert [c["json"]["sync_type"] for c in syncs] == ["smb_app_state_sync", "history"]
    assert all(c["method"] == "POST" and c["token"] == BUSINESS_TOKEN for c in syncs)
    assert all(c["json"]["messaging_product"] == "whatsapp" for c in syncs)


def test_a_failed_sync_does_not_lose_the_connection(client, db_session, configured, monkeypatch):
    def flaky(method, path, *, token=None, params=None, json_body=None):
        if path == "oauth/access_token":
            return {"access_token": BUSINESS_TOKEN}
        if path == PHONE_ID:
            return {"id": PHONE_ID, "display_phone_number": "+51 987 654 321"}
        if path.endswith("/subscribed_apps"):
            return {"success": True}
        raise signup.EmbeddedSignupError("Meta rechazó la solicitud: no disponible", status_code=400)

    monkeypatch.setattr(signup, "_request", flaky)
    user = _musician(db_session)
    _login(client, user)

    res = client.post(URL, json={"code": CODE, "waba_id": WABA_ID, "phone_number_id": PHONE_ID})

    assert res.status_code == 200, res.text
    assert res.json()["connected"] is True
    assert db_session.query(MusicianWhatsAppChannel).filter_by(user_id=user.id).one().phone_number_id == PHONE_ID


def _signed_webhook(client, body: dict):
    raw = json.dumps(body).encode("utf-8")
    sig = "sha256=" + hmac.new(b"test-meta-app-secret", raw, hashlib.sha256).hexdigest()
    return client.post(
        "/api/v1/whatsapp/webhook",
        content=raw,
        headers={"Content-Type": "application/json", "X-Hub-Signature-256": sig},
    )


def _account_update(event: str, waba_id: str = WABA_ID) -> dict:
    return {
        "entry": [
            {"changes": [{"field": "account_update", "value": {"event": event, "waba_info": {"waba_id": waba_id}}}]}
        ]
    }


def test_partner_removed_unlinks_the_channel(client, db_session, configured):
    user = _musician(db_session)
    db_session.add(
        MusicianWhatsAppChannel(
            user_id=user.id,
            phone_number_id=PHONE_ID,
            waba_id=WABA_ID,
            display_phone_number="+51 987 654 321",
            access_token_encrypted=assistant_svc.encrypt_whatsapp_token(BUSINESS_TOKEN),
            is_active=True,
        )
    )
    db_session.commit()

    res = _signed_webhook(client, _account_update("PARTNER_REMOVED"))

    assert res.status_code == 200
    assert res.json()["processed"] == [{"type": "partner_removed", "user_id": str(user.id)}]
    db_session.expire_all()
    channel = db_session.query(MusicianWhatsAppChannel).filter_by(user_id=user.id).one()
    assert channel.phone_number_id is None
    assert channel.waba_id is None
    assert channel.access_token_encrypted is None


def test_other_account_updates_leave_the_channel_alone(client, db_session, configured):
    user = _musician(db_session)
    db_session.add(MusicianWhatsAppChannel(user_id=user.id, phone_number_id=PHONE_ID, waba_id=WABA_ID, is_active=True))
    db_session.commit()

    res = _signed_webhook(client, _account_update("PARTNER_APP_INSTALLED"))

    assert res.status_code == 200
    assert res.json()["processed"] == []
    db_session.expire_all()
    assert db_session.query(MusicianWhatsAppChannel).filter_by(user_id=user.id).one().phone_number_id == PHONE_ID


def test_disconnect_unsubscribes_the_waba_and_clears_the_channel(client, db_session, configured, graph):
    user = _musician(db_session)
    _login(client, user)
    client.post(URL, json={"code": CODE, "waba_id": WABA_ID})
    graph.clear()

    res = client.delete("/api/v1/assistant/whatsapp")

    assert res.status_code == 200
    assert res.json()["connected"] is False
    unsub = next(c for c in graph if c["path"] == f"{WABA_ID}/subscribed_apps")
    assert unsub["method"] == "DELETE"
    assert unsub["token"] == BUSINESS_TOKEN


MANUAL_URL = "/api/v1/assistant/whatsapp/connect"
MANUAL_BODY = {"phone_number_id": PHONE_ID, "waba_id": WABA_ID, "access_token": BUSINESS_TOKEN}


def test_manual_connect_is_closed_by_default(client, db_session, graph):
    user = _musician(db_session)
    _login(client, user)

    res = client.post(MANUAL_URL, json=MANUAL_BODY)

    assert res.status_code == 403
    assert "Conectar WhatsApp" in res.json()["detail"]
    assert graph == []
    assert db_session.query(MusicianWhatsAppChannel).filter_by(user_id=user.id).first() is None


def test_manual_connect_when_enabled_checks_the_token_against_meta(client, db_session, graph, monkeypatch):
    monkeypatch.setattr(settings, "ASSISTANT_MANUAL_WHATSAPP_CONNECT", True)
    user = _musician(db_session)
    _login(client, user)

    res = client.post(MANUAL_URL, json=MANUAL_BODY)

    assert res.status_code == 200, res.text
    assert any(c["path"] == PHONE_ID and c["token"] == BUSINESS_TOKEN for c in graph)
    assert res.json()["phone_number_id"] == PHONE_ID


def test_manual_connect_rejects_a_token_that_cannot_see_the_number(client, db_session, monkeypatch):
    monkeypatch.setattr(settings, "ASSISTANT_MANUAL_WHATSAPP_CONNECT", True)

    def denying(method, path, *, token=None, params=None, json_body=None):
        raise signup.EmbeddedSignupError("Meta rechazó la solicitud: sin permiso", status_code=400)

    monkeypatch.setattr(signup, "_request", denying)
    user = _musician(db_session)
    _login(client, user)

    res = client.post(MANUAL_URL, json=MANUAL_BODY)

    assert res.status_code == 400
    assert db_session.query(MusicianWhatsAppChannel).filter_by(user_id=user.id).first() is None


def test_manual_connect_requires_a_token(client, db_session, graph, monkeypatch):
    monkeypatch.setattr(settings, "ASSISTANT_MANUAL_WHATSAPP_CONNECT", True)
    _login(client, _musician(db_session))

    res = client.post(MANUAL_URL, json={"phone_number_id": PHONE_ID})

    assert res.status_code == 422
    assert graph == []


def test_channel_never_exposes_the_global_verify_token(client, db_session, configured, monkeypatch):
    monkeypatch.setattr(settings, "META_WHATSAPP_VERIFY_TOKEN", "global-secret-verify")
    user = _musician(db_session)
    db_session.add(MusicianWhatsAppChannel(user_id=user.id, webhook_verify_token=None, is_active=True))
    db_session.commit()
    _login(client, user)

    res = client.get("/api/v1/assistant/whatsapp")

    assert res.status_code == 200
    assert "global-secret-verify" not in res.text


def test_channel_exposes_signup_data_for_the_button(client, db_session, configured):
    _login(client, _musician(db_session))

    body = client.get("/api/v1/assistant/whatsapp").json()

    assert body["embedded_signup_available"] is True
    assert body["embedded_signup_config_id"] == "9988776655"
    assert body["meta_app_id"] == "1234567890"
