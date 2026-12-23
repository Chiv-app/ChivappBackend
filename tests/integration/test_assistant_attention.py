"""A quién responde el asistente, cuándo calla, qué pasa si Meta falla y cómo se responde a una duda (I2, I3, I4, I5, I6)."""

import json
import uuid
from datetime import datetime, timedelta

import pytest

from app.api.v1.endpoints import assistant as assistant_endpoints
from app.core.config import settings
from app.models.booking_link import BookingLink
from app.models.musician_assistant import (
    AssistantConversation,
    AssistantKnowledgeEntry,
    MusicianAssistantConfig,
    MusicianWhatsAppChannel,
)
from app.models.notification import Notification
from app.services import assistant_training as training
from app.services import whatsapp_cloud
from app.services.musician_assistant import get_lima_now
from tests.integration.test_assistant_limits import (
    APP_SECRET,
    _connect_channel,
    _conversation,
    _echo_payload,
    _login,
    _musician,
    _payload,
    _post_webhook,
    _sign,
    _text_message,
    sent_messages,  # noqa: F401
)

pytestmark = pytest.mark.db
PHONE = "999111222"
EVENT_DATE = (get_lima_now().date() + timedelta(days=40)).isoformat()


@pytest.fixture
def ready(client, db_session, monkeypatch):
    monkeypatch.setattr(settings, "META_WHATSAPP_APP_SECRET", APP_SECRET)
    user, profile = _musician(db_session)
    _connect_channel(db_session, user)
    db_session.add(
        MusicianAssistantConfig(
            profile_id=profile.id,
            enabled=True,
            packages=[{"id": "p", "name": "Show", "members_count": 4, "duration_hours": 2.0, "price": 450.0}],
            zone_surcharges=[{"zone": "Lima", "surcharge": 0.0}, {"zone": "Comas", "surcharge": 50.0}],
        )
    )
    db_session.commit()
    _login(client, user)
    return user, profile


def _receive(client, text="Hola, ¿cuánto cobran?"):
    body = _payload(_text_message(f"wamid.{uuid.uuid4().hex}", text))
    res = _post_webhook(client, body, _sign(body))
    assert res.status_code == 200
    return res.json()["processed"]


def _receive_raw(client, message):
    body = _payload({"from": "51999111222", "id": f"wamid.{uuid.uuid4().hex}", **message})
    assert _post_webhook(client, body, _sign(body)).status_code == 200


def _channel(db_session, user):
    db_session.expire_all()
    return db_session.query(MusicianWhatsAppChannel).filter_by(user_id=user.id).one()


def _listed(client):
    return client.get("/api/v1/assistant/conversations").json()[0]


def _status(client, conv_id, status):
    return client.patch(f"/api/v1/assistant/conversations/{conv_id}/status", json={"status": status})


def _meta_error(monkeypatch, status, code, message="error"):
    """El envío real de la app, con Meta reemplazada por una respuesta fija."""
    from types import SimpleNamespace

    box = {"status": status, "code": code}

    class FakeClient:
        def __init__(self, *a, **k):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def post(self, *a, **k):
            body = {"error": {"code": box["code"], "message": message}}
            return SimpleNamespace(status_code=box["status"], text=json.dumps(body), json=lambda: body)

    monkeypatch.setattr(whatsapp_cloud.httpx, "Client", FakeClient)
    return box


# --- I2 ---


def test_un_mensaje_que_parece_personal_se_responde(client, db_session, ready, sent_messages):  # noqa: F811
    _receive(client, "Amor ya llegué a casa, vamos a almorzar con mamá")
    assert len(sent_messages) == 1


def test_un_chat_silenciado_por_el_filtro_viejo_vuelve_a_atenderse(client, db_session, ready, sent_messages):  # noqa: F811
    user, profile = ready
    db_session.add(
        AssistantConversation(
            user_id=user.id, profile_id=profile.id, channel="whatsapp", client_phone=PHONE, status="ignored_personal",
            escalation_reason="Mensaje detectado como conversación personal/familiar",
        )
    )
    db_session.commit()
    _receive(client)
    assert len(sent_messages) == 1
    assert _conversation(db_session, user).status == "bot_active"


def test_bloquear_y_desbloquear_desde_el_chat(client, db_session, ready, sent_messages):  # noqa: F811
    user, _ = ready
    _receive(client)
    conv_id = _listed(client)["id"]

    blocked = client.post(f"/api/v1/assistant/conversations/{conv_id}/block-contact").json()
    assert blocked["is_blocked"] is True
    assert client.get("/api/v1/assistant/whatsapp").json()["ignored_contact_labels"] == {PHONE: "Ana"}
    _receive(client)
    assert len(sent_messages) == 1
    assert _status(client, conv_id, "bot_active").status_code == 409

    free = client.delete(f"/api/v1/assistant/conversations/{conv_id}/block-contact").json()
    assert free["is_blocked"] is False and free["status"] == "bot_active"
    _receive(client)
    assert len(sent_messages) == 2


def test_quitar_un_numero_de_la_lista_reactiva_su_chat(client, db_session, ready, sent_messages):  # noqa: F811
    user, _ = ready
    client.patch("/api/v1/assistant/whatsapp/settings", json={"ignored_phones": ["+51 999 111 222"]})
    _receive(client)
    assert sent_messages == [] and _conversation(db_session, user).status == "ignored_personal"
    client.patch("/api/v1/assistant/whatsapp/settings", json={"ignored_phones": []})
    assert _conversation(db_session, user).status == "bot_active"


def test_no_se_bloquea_un_chat_del_simulador(client, db_session, ready):
    turn = client.post("/api/v1/assistant/simulate", json={"message": "Hola"}).json()
    assert client.post(f"/api/v1/assistant/conversations/{turn['conversation_id']}/block-contact").status_code == 422


# --- I3 ---


def test_al_derivar_la_ia_avisa_una_vez_y_calla_hasta_que_la_reactiven(client, db_session, ready, sent_messages):  # noqa: F811
    user, _ = ready
    _receive(client, "Quiero una serenata en Arequipa")
    assert len(sent_messages) == 1 and "director" in sent_messages[0]["text"]
    assert _conversation(db_session, user).status == "needs_musician"
    note = db_session.query(Notification).filter_by(user_id=user.id, type="assistant_escalation").one()
    assert note.meta["link"] == f"/musician/assistant?id={_listed(client)['id']}"

    _receive(client, "¿Aló?")
    echo = _echo_payload("wamid.echo-needs")
    _post_webhook(client, echo, _sign(echo))
    _receive(client, "¿Y el precio?")
    conv = _conversation(db_session, user)
    assert len(sent_messages) == 1
    assert conv.status == "needs_musician" and conv.paused_until is None

    # Responder desde Chivapp tampoco convierte la derivación en una pausa que vence sola.
    res = client.post(f"/api/v1/assistant/conversations/{conv.id}/reply", json={"message": "Yo te atiendo"})
    assert res.json()["status"] == "needs_musician"

    active = _status(client, conv.id, "bot_active").json()
    assert active["status"] == "bot_active" and active["escalation_reason"] is None
    sent_messages.clear()
    _receive(client, "¿Qué incluye el show?")
    assert len(sent_messages) == 1
    assert _conversation(db_session, user).status == "bot_active"  # no se deriva otra vez por lo mismo
    _receive(client, "Mejor en Cusco")
    assert _conversation(db_session, user).status == "needs_musician"


def test_el_eco_del_musico_pausa_tambien_un_chat_con_enlace_enviado(client, db_session, ready, sent_messages):  # noqa: F811
    user, _ = ready
    _receive(client)
    conv = _conversation(db_session, user)
    conv.status = "link_sent"
    db_session.commit()
    echo = _echo_payload("wamid.echo-link")
    _post_webhook(client, echo, _sign(echo))
    conv = _conversation(db_session, user)
    assert conv.status == "paused_by_musician" and conv.paused_until is not None


# --- I7 en el flujo completo ---


def test_el_enlace_lleva_la_hora_de_fin_y_se_corrige_con_la_duracion(client, db_session, ready, sent_messages):  # noqa: F811
    _receive(client, f"Quiero un show de cumpleaños el {EVENT_DATE} a las 8 pm en Jr. Los Pinos 123, Comas")
    link = db_session.query(BookingLink).one()
    assert link.end_time.strftime("%H:%M") == "22:00"  # duración del paquete
    assert float(link.price) == 500.0
    _receive(client, "Mejor que sean 3 horas")
    db_session.expire_all()
    assert db_session.query(BookingLink).one().end_time.strftime("%H:%M") == "23:00"


# --- I4 ---


def test_un_guardado_incompleto_no_borra_el_entrenamiento(client, db_session, ready):
    url = "/api/v1/assistant/config"
    before = client.get(url).json()
    assert client.put(url, json={"tone": "breve"}).status_code == 200
    after = client.get(url).json()
    assert after["packages"] == before["packages"] and after["zone_surcharges"] == before["zone_surcharges"]
    assert client.put(url, json={"packages": []}).status_code == 422
    stale = client.put(url, json={"tone": "formal", "base_updated_at": before["updated_at"]})
    assert stale.status_code == 409
    assert client.put(url, json={"tone": "formal", "base_updated_at": after["updated_at"]}).status_code == 200


# --- I5 ---


def test_si_meta_rechaza_el_acceso_se_avisa_una_vez_y_el_mensaje_queda_sin_responder(
    client, db_session, ready, monkeypatch
):
    user, _ = ready
    box = _meta_error(monkeypatch, 401, 190, "Error validating access token")
    _receive(client)
    _receive(client, "¿Siguen ahí?")
    channel = client.get("/api/v1/assistant/whatsapp").json()
    assert channel["needs_reconnect"] is True and "access token" in channel["last_error_message"]
    notes = db_session.query(Notification).filter_by(user_id=user.id, type="assistant_whatsapp_error").all()
    assert [n.title for n in notes] == ["Reconecta tu WhatsApp"]
    chat = _listed(client)
    assert chat["unanswered"] is True
    assert [m.get("delivery") for m in chat["messages"]] == [None, "failed", None, "failed"]

    box.update(status=200)
    _receive(client, "Hola de nuevo")
    assert client.get("/api/v1/assistant/whatsapp").json()["needs_reconnect"] is False
    assert _listed(client)["unanswered"] is False


def test_sin_token_valido_el_mensaje_no_se_pierde(client, db_session, ready):
    user, _ = ready
    channel = _channel(db_session, user)
    channel.access_token_encrypted = None
    db_session.commit()
    _receive(client)
    assert _listed(client)["unanswered"] is True
    assert client.get("/api/v1/assistant/whatsapp").json()["needs_reconnect"] is True


def test_un_fallo_interno_conserva_el_mensaje_y_avisa(client, db_session, ready, sent_messages, monkeypatch):  # noqa: F811
    user, _ = ready

    def boom(*_a, **_k):
        raise RuntimeError("falla simulada")

    monkeypatch.setattr(assistant_endpoints, "process_assistant_turn", boom)
    _receive(client, "¿Tienen fecha?")
    chat = _listed(client)
    assert chat["messages"][-1]["text"] == "¿Tienen fecha?" and chat["unanswered"] is True
    assert db_session.query(Notification).filter_by(user_id=user.id, type="assistant_whatsapp_error").count() == 1


def test_fotos_y_videos_quedan_en_el_chat(client, db_session, ready, sent_messages):  # noqa: F811
    _receive_raw(client, {"type": "image", "image": {"id": "1"}})
    _receive_raw(client, {"type": "video", "video": {"id": "2"}})
    _receive_raw(client, {"type": "reaction", "reaction": {"emoji": "👍"}})
    texts = [m["text"] for m in _listed(client)["messages"] if m["sender"] == "client"]
    assert texts == ["📷 Foto", "🎬 Video"]
    assert len(sent_messages) == 2


# --- I6 ---


def _age_messages(db_session, user, hours):
    conv = _conversation(db_session, user)
    old = (datetime.utcnow() - timedelta(hours=hours)).isoformat()
    conv.messages = [{**m, "created_at": old} for m in conv.messages]
    db_session.commit()
    return conv


def test_responder_al_cliente_y_ensenar(client, db_session, ready, sent_messages):  # noqa: F811
    user, profile = ready
    _receive(client)
    conv = _conversation(db_session, user)
    pending = training.register_pending_question(db_session, profile, conv, "¿Tocan en la playa?")
    db_session.commit()
    row = client.get("/api/v1/assistant/pending").json()[0]
    assert row["clients"][0]["conversation_id"] == str(conv.id) and row["clients"][0]["can_reply"] is True

    sent_messages.clear()
    res = client.post(
        f"/api/v1/assistant/pending/{pending.id}/answer", json={"answer": "Sí, con sonido propio.", "reply_to_client": True}
    )
    assert res.status_code == 201 and res.json()["clients_sent"] == 1
    assert [m["text"] for m in sent_messages] == ["Sí, con sonido propio."]
    assert _listed(client)["messages"][-1]["sender"] == "musician"
    assert db_session.query(AssistantKnowledgeEntry).count() == 1


def test_con_la_ventana_vencida_se_ensena_y_se_dice(client, db_session, ready, sent_messages):  # noqa: F811
    user, profile = ready
    _receive(client)
    conv = _age_messages(db_session, user, 25)
    pending = training.register_pending_question(db_session, profile, conv, "¿Tocan en la playa?")
    db_session.commit()
    sent_messages.clear()
    assert _listed(client)["can_reply"] is False
    res = client.post(
        f"/api/v1/assistant/pending/{pending.id}/answer", json={"answer": "Sí, con sonido.", "reply_to_client": True}
    ).json()
    assert res["clients_sent"] == 0 and "24 horas" in res["client_notice"]
    assert db_session.query(AssistantKnowledgeEntry).count() == 1
    manual = client.post(f"/api/v1/assistant/conversations/{conv.id}/reply", json={"message": "Hola"})
    assert manual.status_code == 409 and "24 horas" in manual.json()["detail"]
    assert sent_messages == []


def test_la_misma_duda_responde_a_todos_los_que_preguntaron(client, db_session, ready, sent_messages):  # noqa: F811
    user, profile = ready
    now = datetime.utcnow().isoformat()
    convs = [
        AssistantConversation(
            user_id=user.id, profile_id=profile.id, channel="whatsapp", client_phone=phone,
            messages=[{"id": "1", "sender": "client", "text": "¿?", "media_type": "text", "created_at": now}],
        )
        for phone in ("911111111", "922222222")
    ]
    db_session.add_all(convs)
    db_session.flush()
    for conv in convs:
        pending = training.register_pending_question(db_session, profile, conv, "¿Tocan en la playa?")
    db_session.commit()
    res = client.post(
        f"/api/v1/assistant/pending/{pending.id}/answer", json={"answer": "Sí tocamos.", "reply_to_client": True}
    ).json()
    assert res["clients_sent"] == 2
    assert {m["to_phone"] for m in sent_messages} == {"51911111111", "51922222222"}


def test_las_versiones_restauran_la_negociacion(client, db_session, ready):
    _, profile = ready
    url = "/api/v1/assistant/config"
    client.get("/api/v1/assistant/versions")
    client.put(url, json={"negotiation_rules": {"weekday_only_discount": True}})
    versions = client.get("/api/v1/assistant/versions").json()
    assert [v["number"] for v in versions] == [2, 1] and "negociación" in versions[0]["label"]
    client.post("/api/v1/assistant/versions/1/restore")
    config = db_session.query(MusicianAssistantConfig).filter_by(profile_id=profile.id).one()
    db_session.refresh(config)
    assert not (config.negotiation_rules or {}).get("weekday_only_discount")
