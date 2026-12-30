"""Clientes con nombre de usuario de WhatsApp: un solo chat por persona, bloqueo de la persona y respuesta sin número."""

import json
import uuid

import pytest

from app.models.booking_link import BookingLink
from app.models.musician_assistant import AssistantConversation, WhatsAppContact
from app.services import whatsapp_cloud, whatsapp_queue
from app.services.whatsapp_contacts import contact_key, is_user_id
from tests.integration.test_assistant_attention import EVENT_DATE, PHONE, _channel, ready  # noqa: F401
from tests.integration.test_assistant_limits import (  # noqa: F401
    PHONE_NUMBER_ID,
    _post_webhook,
    _sign,
    gemini_calls,
    sent_messages,
)

pytestmark = pytest.mark.db
URL = "/api/v1/assistant/conversations"
SETTINGS = "/api/v1/assistant/whatsapp/settings"
WA_PHONE = f"51{PHONE}"
META_ID = "PE.13491208655302741918"
NEW_ID = "PE.99991208655302740000"


def _webhook(client, **value):
    body = {"entry": [{"changes": [{"value": {"metadata": {"phone_number_id": PHONE_NUMBER_ID}, **value}}]}]}
    raw = json.dumps(body).encode()
    assert _post_webhook(client, raw, _sign(raw)).status_code == 200


def _write(client, text="Hola, ¿cuánto cobran?", *, phone=None, meta_id=META_ID, username="ana.lopez", name="Ana"):
    contact = {"user_id": meta_id, "profile": {"name": name}}
    message = {"id": f"wamid.{uuid.uuid4().hex}", "type": "text", "text": {"body": text}, "from_user_id": meta_id}
    if username:
        contact["profile"]["username"] = username
    if phone:
        contact["wa_id"] = message["from"] = phone
    _webhook(client, contacts=[contact], messages=[message])


def _write_by_phone(client, text="Hola"):
    message = {"id": f"wamid.{uuid.uuid4().hex}", "type": "text", "text": {"body": text}, "from": WA_PHONE}
    _webhook(client, contacts=[{"wa_id": WA_PHONE, "profile": {"name": "Ana"}}], messages=[message])


def _echo(client, **to):
    _webhook(client, message_echoes=[{"id": f"wamid.{uuid.uuid4().hex}", "type": "text", "text": {"body": "Yo sigo"}, **to}])


def _chats(db_session):
    db_session.expire_all()
    return db_session.query(AssistantConversation).filter_by(channel="whatsapp").all()


def _texts(chat):
    return [m["text"] for m in chat.messages if m["sender"] == "client"]


def test_un_dato_de_contacto_tiene_una_sola_forma():
    assert contact_key("+51 999 111 222") == contact_key("51999111222") == PHONE
    assert contact_key("@Ana.Lopez ") == "@ana.lopez"
    assert contact_key(META_ID) == META_ID and is_user_id("US.ENT.11815799212886844830")
    assert contact_key("@a b") is None and contact_key("") is None and not is_user_id(WA_PHONE)


# --- Reconocer a la persona ---


def test_con_y_sin_numero_es_el_mismo_chat(client, db_session, ready, sent_messages):  # noqa: F811
    _write(client, "uno", phone=WA_PHONE)
    _write(client, "dos")
    [chat] = _chats(db_session)
    assert _texts(chat) == ["uno", "dos"]
    assert (chat.client_phone, chat.client_wa_user_id, chat.client_username) == (PHONE, META_ID, "ana.lopez")
    assert {m["to_phone"] for m in sent_messages} == {WA_PHONE}


def test_dos_chats_de_la_misma_persona_se_unen_al_conocer_su_numero(client, db_session, ready, sent_messages):  # noqa: F811
    _write_by_phone(client, "uno")
    [by_phone] = _chats(db_session)
    client.patch(f"{URL}/{by_phone.id}/status", json={"status": "paused_by_musician"})
    _write(client, "dos")
    assert len(_chats(db_session)) == 2
    sent = len(sent_messages)
    _write(client, "tres", phone=WA_PHONE)
    [chat] = _chats(db_session)
    assert _texts(chat) == ["uno", "dos", "tres"] and chat.client_phone == PHONE
    # La pausa que puso el músico en uno de los dos vale para la persona.
    assert chat.status == "paused_by_musician" and len(sent_messages) == sent


def test_no_se_unen_mientras_uno_se_esta_atendiendo(client, db_session, ready, sent_messages):  # noqa: F811
    user, _ = ready
    _write_by_phone(client, "uno")
    _write(client, "dos")
    assert whatsapp_queue.try_lock_chat(db_session, user_id=user.id, client_phone=META_ID)
    _write(client, "tres", phone=WA_PHONE)
    assert len(_chats(db_session)) == 2
    whatsapp_queue.unlock_chat(db_session, user_id=user.id, client_phone=META_ID)
    _write(client, "cuatro")
    [chat] = _chats(db_session)
    assert _texts(chat) == ["uno", "dos", "tres", "cuatro"]


def test_un_numero_reasignado_no_mezcla_los_datos_de_dos_personas(client, db_session, ready, sent_messages):  # noqa: F811
    _write(client, phone=WA_PHONE)
    _write(client, phone=WA_PHONE, meta_id=NEW_ID, username="otro.dueno")
    rows = {c.wa_user_id: (c.phone, c.username) for c in db_session.query(WhatsAppContact)}
    assert rows == {META_ID: (None, "ana.lopez"), NEW_ID: (PHONE, "otro.dueno")}


# --- Bloquear a la persona ---


@pytest.mark.parametrize("entry", [PHONE, META_ID, "@ana.lopez"])
def test_bloqueada_por_cualquier_dato_no_se_le_responde_nunca(client, db_session, ready, sent_messages, gemini_calls, entry):  # noqa: F811
    user, _ = ready
    assert client.patch(SETTINGS, json={"ignored_phones": [entry]}).status_code == 200
    _write(client, phone=WA_PHONE)
    _write(client)
    _echo(client, to_user_id=META_ID)
    _echo(client, to=WA_PHONE)
    assert _chats(db_session) == [] and sent_messages == [] and gemini_calls == []


def test_bloquear_por_usuario_sigue_a_la_persona_si_lo_cambia(client, db_session, ready, sent_messages):  # noqa: F811
    user, _ = ready
    client.patch(SETTINGS, json={"ignored_phones": ["@Ana.Lopez"], "ignored_contact_labels": {"@Ana.Lopez": "Mamá"}})
    _write(client)
    channel = _channel(db_session, user)
    assert channel.ignored_phones == [META_ID] and channel.ignored_contact_labels == {META_ID: "Mamá (@ana.lopez)"}
    _write(client, username="ana.nueva")
    assert _chats(db_session) == []
    # Quien tome después ese nombre de usuario es otra persona.
    _write(client, meta_id=NEW_ID, username="ana.lopez")
    assert len(_chats(db_session)) == 1


def test_bloquear_y_desbloquear_desde_el_chat_a_quien_no_muestra_su_numero(client, db_session, ready, sent_messages):  # noqa: F811
    user, _ = ready
    _write(client)
    chat = _chats(db_session)[0]
    res = client.post(f"{URL}/{chat.id}/block-contact")
    assert res.status_code == 200 and res.json()["is_blocked"] is True
    assert _channel(db_session, user).ignored_contact_labels == {META_ID: "Ana (@ana.lopez)"}
    assert [c["id"] for c in client.get(URL, params={"view": "blocked"}).json()] == [str(chat.id)]
    assert client.get(URL, params={"view": "inbox"}).json() == []
    sent = len(sent_messages)
    _write(client)
    _write(client, phone=WA_PHONE)
    assert len(sent_messages) == sent
    res = client.delete(f"{URL}/{chat.id}/block-contact")
    assert res.json()["is_blocked"] is False and _channel(db_session, user).ignored_phones == []
    _write(client)
    assert len(sent_messages) == sent + 1


def test_bloquear_varios_chats_a_la_vez(client, db_session, ready, sent_messages):  # noqa: F811
    user, _ = ready
    _write(client)
    _write_by_phone(client)
    ids = [str(c.id) for c in _chats(db_session)]
    assert client.post(f"{URL}/bulk", json={"ids": ids, "action": "block"}).json()["ids"]
    assert set(_channel(db_session, user).ignored_phones) == {META_ID, PHONE}
    assert len(client.get(URL, params={"view": "blocked"}).json()) == 2


@pytest.mark.parametrize("new_phone", ["51988777666", None])
def test_si_cambia_de_numero_siguen_su_bloqueo_y_su_nombre(client, db_session, ready, sent_messages, new_phone):  # noqa: F811
    user, _ = ready
    client.patch(SETTINGS, json={"ignored_phones": [PHONE], "ignored_contact_labels": {PHONE: "Mamá"}})
    _write(client, phone=WA_PHONE)
    system = {"type": "user_changed_number", "user_id": NEW_ID, "previous_user_id": META_ID}
    if new_phone:
        system["wa_id"] = new_phone
    _webhook(client, messages=[{"id": "wamid.sys", "type": "system", "from_user_id": NEW_ID, "system": system}])
    key = "988777666" if new_phone else NEW_ID
    channel = _channel(db_session, user)
    assert channel.ignored_phones == [key] and channel.ignored_contact_labels == {key: "Mamá"}
    _write(client, meta_id=NEW_ID)
    assert _chats(db_session) == [] and sent_messages == []


def test_si_cambia_de_numero_sigue_en_su_chat(client, db_session, ready, sent_messages):  # noqa: F811
    _write(client, "uno", phone=WA_PHONE)
    system = {"type": "user_changed_number", "user_id": NEW_ID, "previous_user_id": META_ID, "wa_id": "51988777666"}
    _webhook(client, messages=[{"id": "wamid.sys", "type": "system", "system": system}])
    _write(client, "dos", meta_id=NEW_ID)
    [chat] = _chats(db_session)
    assert _texts(chat) == ["uno", "dos"] and sent_messages[-1]["to_phone"] == "51988777666"


# --- Responder a quien solo tiene usuario ---


def test_cotiza_y_envia_el_enlace_sin_conocer_el_numero(client, db_session, ready, sent_messages):  # noqa: F811
    _write(client, f"Quiero un show de cumpleaños el {EVENT_DATE} a las 8 pm en Jr. Los Pinos 123, Comas")
    [chat] = _chats(db_session)
    assert chat.client_phone is None and chat.client_wa_user_id == META_ID
    assert sent_messages[-1]["to_phone"] == META_ID and sent_messages[-1]["booking_link_url"]
    assert db_session.query(BookingLink).one().client_phone is None


def test_el_musico_le_responde_desde_chivapp_y_desde_su_celular(client, db_session, ready, sent_messages):  # noqa: F811
    _write(client)
    chat = _chats(db_session)[0]
    listed = client.get(URL, params={"q": "@ana.lo"}).json()
    assert listed[0]["client_username"] == "ana.lopez" and listed[0]["client_phone"] is None and listed[0]["has_contact"]
    assert client.post(f"{URL}/{chat.id}/reply", json={"message": "Hola Ana"}).status_code == 200
    assert (sent_messages[-1]["to_phone"], sent_messages[-1]["text"]) == (META_ID, "Hola Ana")
    client.patch(f"{URL}/{chat.id}/status", json={"status": "bot_active"})
    _echo(client, to_user_id=META_ID)
    [chat] = _chats(db_session)
    assert chat.status == "paused_by_musician" and chat.messages[-1]["text"] == "Yo sigo"


def test_a_meta_se_le_escribe_por_identificador_o_por_numero(monkeypatch):
    payloads = []
    monkeypatch.setattr(whatsapp_cloud, "_post_whatsapp_payload", lambda **k: payloads.append(k["payload"]) or True)
    for address in (META_ID, WA_PHONE):
        whatsapp_cloud.send_text_message(phone_number_id="1", access_token="t", to_phone=address, text="Hola")
    assert payloads[0]["recipient"] == META_ID and "to" not in payloads[0]
    assert payloads[1]["to"] == WA_PHONE and "recipient" not in payloads[1]


def test_si_meta_no_entrega_el_mensaje_se_marca_el_chat(client, db_session, ready, sent_messages, monkeypatch):  # noqa: F811
    monkeypatch.setattr("app.api.v1.endpoints.assistant.last_sent_ids", lambda: ["wamid.out"])
    _write(client)
    _webhook(client, statuses=[{"id": "wamid.out", "status": "failed", "recipient_user_id": META_ID, "errors": [{"code": 1}]}])
    assert _chats(db_session)[0].messages[-1]["delivery"] == "failed"


# --- Eliminar ---


def test_eliminar_borra_los_datos_de_contacto_salvo_que_la_ia_deba_callar(client, db_session, ready, sent_messages):  # noqa: F811
    _write(client)
    chat = _chats(db_session)[0]
    client.post(f"{URL}/bulk", json={"ids": [str(chat.id)], "action": "delete"})
    assert _chats(db_session) == [] and db_session.query(WhatsAppContact).count() == 0

    _write(client)
    chat = _chats(db_session)[0]
    client.patch(f"{URL}/{chat.id}/status", json={"status": "paused_by_musician"})
    client.post(f"{URL}/bulk", json={"ids": [str(chat.id)], "action": "delete"})
    sent = len(sent_messages)
    _write(client, "sigo aquí")
    [chat] = _chats(db_session)
    assert _texts(chat) == ["sigo aquí"] and len(sent_messages) == sent


def test_un_mensaje_sin_ningun_dato_no_rompe_el_aviso_de_meta(client, db_session, ready, sent_messages):  # noqa: F811
    _webhook(client, messages=[{"id": "wamid.x", "type": "text", "text": {"body": "Hola"}}])
    assert _chats(db_session) == []
