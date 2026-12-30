"""Bandeja de conversaciones y reglas de atención: bloqueados, audios, agenda sin verificar, archivar y eliminar."""

import json
import uuid
from datetime import datetime, timedelta

import pytest

from app.api.v1.endpoints import assistant as endpoints
from app.models.booking_link import BookingLink
from app.models.musician_assistant import AssistantConversation, AssistantPendingQuestion, MusicianAssistantConfig
from app.models.notification import Notification
from app.models.profile_status import ProfileStatus
from app.services import assistant_agent as agent
from app.services import musician_assistant as svc
from app.services import whatsapp_cloud, whatsapp_queue
from app.services.assistant_guard import check_reply
from app.services.assistant_training import match_faq
from app.services.assistant_usage import get_user_usage
from app.services.calendar_service import BusyResult
from tests.integration.test_assistant_agent import _calls, _text, engine  # noqa: F401
from tests.integration.test_assistant_attention import (  # noqa: F401
    EVENT_DATE,
    PHONE,
    _channel,
    _receive,
    _receive_raw,
    ready,
)
from tests.integration.test_assistant_limits import (  # noqa: F401
    PHONE_NUMBER_ID,
    _echo_payload,
    _payload,
    _post_webhook,
    _set_limits,
    _sign,
    gemini_calls,
    sent_messages,
)

pytestmark = pytest.mark.db
URL = "/api/v1/assistant/conversations"


def _block(db_session, user):
    _channel(db_session, user).ignored_phones = [PHONE]
    db_session.commit()


@pytest.fixture
def downloads(monkeypatch):
    calls = []
    monkeypatch.setattr(endpoints, "_download_whatsapp_audio_base64", lambda *a: calls.append(a) or ("QUJD", "audio/ogg"))
    return calls


def _chats(db_session):
    db_session.expire_all()
    return db_session.query(AssistantConversation).all()


def _view(client, view, **params):
    return client.get(URL, params={"view": view, **params}).json()


def _bulk(client, action, *ids):
    return client.post(f"{URL}/bulk", json={"ids": [str(i) for i in ids], "action": action})


# --- Bloqueados ---


def test_de_un_bloqueado_no_se_descarga_ni_se_guarda_nada(client, db_session, ready, sent_messages, gemini_calls, downloads):  # noqa: F811
    user, _ = ready
    _block(db_session, user)
    _receive(client, "hola hijo")
    _receive_raw(client, {"type": "audio", "audio": {"id": "a1"}})
    _receive_raw(client, {"type": "image", "image": {"id": "i1"}})
    echo = _echo_payload("wamid.eco-bloqueado")
    _post_webhook(client, echo, _sign(echo))
    assert _chats(db_session) == [] and downloads == [] and gemini_calls == [] and sent_messages == []


# --- Audios y cupos ---


def test_con_la_ia_apagada_el_audio_no_se_descarga_ni_se_paga(client, db_session, ready, sent_messages, gemini_calls, downloads):  # noqa: F811
    user, profile = ready
    db_session.query(MusicianAssistantConfig).filter_by(profile_id=profile.id).one().enabled = False
    db_session.commit()
    _receive_raw(client, {"type": "audio", "audio": {"id": "a1"}})
    assert downloads == [] and gemini_calls == []
    assert [m["text"] for m in _chats(db_session)[0].messages] == ["🎤 Audio"]


def test_el_antispam_se_revisa_antes_de_transcribir(client, db_session, ready, sent_messages, gemini_calls, downloads):  # noqa: F811
    user, _ = ready
    _set_limits(db_session, spam_per_hour=2)
    for i in range(4):
        _receive_raw(client, {"type": "audio", "audio": {"id": f"a{i}"}})
    assert get_user_usage(db_session, user.id).audio_used == 2
    assert _chats(db_session)[0].status == "paused_by_musician"


def test_si_el_tope_global_se_agota_no_se_descuenta_al_musico(client, db_session, ready):
    user, _ = ready
    _set_limits(db_session, global_daily=0)
    from app.services.assistant_usage import consume_ai_call

    assert consume_ai_call(db_session, user.id, audio=True) is False
    usage = get_user_usage(db_session, user.id)
    assert (usage.ai_calls_used, usage.audio_used) == (0, 0)


def test_el_audio_del_simulador_gasta_pruebas(client, db_session, ready, gemini_calls):  # noqa: F811
    user, _ = ready
    client.post("/api/v1/assistant/simulate", json={"audio_base64": "QUJD"})
    usage = get_user_usage(db_session, user.id)
    assert usage.audio_used == 0 and usage.ai_calls_used == 0 and usage.sim_calls_used >= 1


# --- A quién no se le promete nada ---


@pytest.mark.parametrize("result", [BusyResult(connected=True, needs_reconnect=True), BusyResult(connected=True, failed=True)])
def test_sin_poder_leer_google_calendar_no_se_confirma_la_fecha(client, db_session, ready, sent_messages, monkeypatch, result):  # noqa: F811
    monkeypatch.setattr(svc, "get_busy_blocks", lambda *_a: result)
    _receive(client, f"Quiero un show de cumpleaños el {EVENT_DATE} a las 8 pm en Jr. Los Pinos 123, Comas")
    chat = _chats(db_session)[0]
    assert chat.status == "needs_musician" and "Google Calendar" in chat.escalation_reason
    assert db_session.query(BookingLink).count() == 0
    assert "libre" not in sent_messages[-1]["text"]


def test_un_perfil_sin_publicar_no_atiende_y_avisa_una_vez(client, db_session, ready, sent_messages):  # noqa: F811
    user, profile = ready
    profile.status = ProfileStatus.draft
    db_session.commit()
    _receive(client)
    _receive(client, "¿Siguen ahí?")
    assert sent_messages == [] and len(_chats(db_session)[0].messages) == 2
    assert db_session.query(Notification).filter(Notification.title.like("Publica tu perfil%")).count() == 1


# --- Motor con herramientas ---

FULL = {"event_date": EVENT_DATE, "start_time": "20:00", "event_type": "cumpleaños", "location_address": "Jr. Los Pinos 123", "district": "Lima"}


def _script(*responses):
    pending = list(responses)
    return lambda _system, _steps: pending.pop(0) if pending else None


def _simulate(client, message, conversation_id=None):
    return client.post("/api/v1/assistant/simulate", json={"message": message, "conversation_id": conversation_id}).json()


def test_derivar_siempre_gana_al_enlace(client, db_session, ready, engine):  # noqa: F811
    engine.use(
        _script(
            _calls(("update_reservation", FULL), ("handoff_to_musician", {"reason": "Pide una persona"}), ("create_booking_link", {})),
            _text("El músico te responderá por aquí."),
        )
    )
    res = _simulate(client, "Quiero hablar con una persona")
    assert res["status"] == "needs_musician" and res["booking_link_url"] is None


def test_si_el_modelo_falla_tras_crear_el_enlace_el_cliente_lo_recibe(client, db_session, ready, engine):  # noqa: F811
    engine.use(_script(_calls(("update_reservation", FULL), ("create_booking_link", {}))))
    res = _simulate(client, "Quiero reservar")
    assert res["booking_link_url"] in res["reply"] and "450.00" in res["reply"]
    assert res["extracted_data"]["event_type"] == "cumpleaños"


def test_un_evento_que_atiende_el_musico_no_genera_enlace_tras_reactivar(client, db_session, ready, engine):  # noqa: F811
    _user, profile = ready
    config = db_session.query(MusicianAssistantConfig).filter_by(profile_id=profile.id).one()
    config.escalation_rules = {"big_event_on": True, "big_event_guests": 100}
    db_session.commit()
    engine.use(_script(_calls(("update_reservation", {**FULL, "guests_count": 500})), _text("El músico te escribirá.")))
    first = _simulate(client, "Somos 500")
    client.patch(f"{URL}/{first['conversation_id']}/status", json={"status": "bot_active"})
    engine.use(_script(_calls(("create_booking_link", {})), _text("El músico te enviará el enlace.")))
    second = _simulate(client, "¿Y el enlace?", first["conversation_id"])
    assert second["booking_link_url"] is None and db_session.query(BookingLink).count() == 0


def test_el_precio_que_acordo_el_musico_se_respeta(client, db_session, ready, engine):  # noqa: F811
    first_script = _script(_calls(("update_reservation", FULL)), _text("¿Algo más?"))
    engine.use(first_script)
    first = _simulate(client, "Mi evento")
    client.post(f"{URL}/{first['conversation_id']}/reply", json={"message": "Te lo dejo en 400"})
    engine.use(_script(_calls(("create_booking_link", {})), _text("Le aviso al músico.")))
    second = _simulate(client, "Ok, mándame el enlace", first["conversation_id"])
    assert "Te lo dejo en 400" in engine.seen[-2]["system"]
    assert db_session.query(BookingLink).count() == 0 and second["booking_link_url"] is None


def test_validador_de_promesas():
    def problems(reply, amounts=(450.0,), results=()):
        return check_reply(reply, tool_results=results, configured_amounts=amounts)

    assert problems("Te hago 50 % de descuento") and problems("Tu reserva está confirmada") and problems("El total es 300")
    assert problems("El total es S/ 450.00 y dura 2 horas") == []
    assert problems("Tu fecha está reservada cuando pagues") == []
    assert problems("Tu reserva está confirmada", results=[{"estado": "pagado_y_confirmado"}]) == []
    assert problems("El evento es de 300 personas en 2027") == []


def test_repetir_un_precio_ya_dado_no_descarta_la_respuesta():
    chat = type("C", (), {"messages": [{"sender": "assistant", "text": "El total es S/ 500.00"}]})()
    assert check_reply("Son S/ 500.00", tool_results=[], configured_amounts=agent._amounts_already_said(chat)) == []


def test_una_palabra_en_comun_no_responde_otra_cosa():
    entry = type("F", (), {"question": "¿Van a matrimonios fuera de Lima?", "answer": "Sí"})()
    assert match_faq([entry], "¿Qué precio tiene para matrimonio?") is None
    assert match_faq([entry], "¿Van a matrimonios fuera de la ciudad?") is entry


def test_un_envio_sin_confirmar_no_se_repite(monkeypatch):
    sent = []

    class Client:
        def __init__(self, *a, **k): ...
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def post(self, *a, json=None, **k):
            sent.append(json["type"])
            raise whatsapp_cloud.httpx.ReadTimeout("tarde")

    monkeypatch.setattr(whatsapp_cloud.httpx, "Client", Client)
    ok = whatsapp_cloud.send_cta_url_message(
        phone_number_id="1", access_token="t", to_phone="51", body_text="Hola", button_text="Pagar", url="https://chiv.app/p/x"
    )
    assert ok is False and sent == ["interactive"]


# --- Bandeja ---


def _seed(db_session, ready, **values):
    user, profile = ready
    now = datetime.utcnow()
    chat = AssistantConversation(
        **{
            "user_id": user.id, "profile_id": profile.id, "channel": "whatsapp", "client_phone": "988777666",
            "client_name": "Rosa", "status": "bot_active", "last_message_at": now, "last_client_message_at": now,
            "messages": [{"id": "1", "sender": "client", "text": "Hola", "created_at": now.isoformat()}], **values,
        }
    )  # fmt: skip
    db_session.add(chat)
    db_session.commit()
    return chat


def test_filtros_busqueda_y_cargar_mas(client, db_session, ready):
    user, _ = ready
    _block(db_session, user)
    now = datetime.utcnow()
    for i in range(3):
        _seed(db_session, ready, client_phone=f"98800000{i}", client_name=f"Cliente {i}", last_message_at=now - timedelta(hours=i))
    _seed(db_session, ready, client_phone=PHONE, client_name="Mamá")
    _seed(db_session, ready, channel="simulator", client_phone=None, client_name="Prueba")
    _seed(db_session, ready, client_phone=None, client_name="100% Rosa", last_message_at=now - timedelta(hours=9))
    assert [c["client_name"] for c in _view(client, "inbox")] == ["Cliente 0", "Cliente 1", "Cliente 2", "100% Rosa"]
    assert [c["client_name"] for c in _view(client, "blocked")] == ["Mamá"]
    assert [c["client_name"] for c in _view(client, "simulator")] == ["Prueba"]
    page = _view(client, "inbox", limit=2)
    rest = _view(client, "inbox", before=page[-1]["last_message_at"])
    assert [c["client_name"] for c in rest] == ["Cliente 2", "100% Rosa"]
    assert [c["client_name"] for c in _view(client, "inbox", q="+51 988 000 001")] == ["Cliente 1"]
    assert [c["client_name"] for c in _view(client, "inbox", q="%")] == ["100% Rosa"]
    counts = client.get(f"{URL}/updates").json()["counts"]
    assert counts == {"inbox": 4, "unread": 4, "needs": 0, "archived": 0, "blocked": 1, "simulator": 1}


def test_leido_y_archivado_vuelven_con_un_mensaje_nuevo(client, db_session, ready, sent_messages):  # noqa: F811
    _receive(client)
    chat = _view(client, "unread")[0]
    assert _bulk(client, "read", chat["id"]).status_code == 200
    assert _view(client, "unread") == []
    _bulk(client, "archive", chat["id"])
    assert _view(client, "inbox") == [] and _view(client, "archived")[0]["is_archived"] is True
    _receive(client, "¿Siguen ahí?")
    assert _view(client, "archived") == [] and _view(client, "unread")[0]["id"] == chat["id"]


def test_las_novedades_solo_traen_lo_que_cambio(client, db_session, ready):
    old = _seed(db_session, ready)
    db_session.query(AssistantConversation).filter_by(id=old.id).update({"updated_at": datetime.utcnow() - timedelta(hours=1)})
    db_session.commit()
    since = client.get(f"{URL}/updates").json()["server_time"]
    fresh = _seed(db_session, ready, client_phone="977666555")
    assert client.get(f"{URL}/{old.id}").json()["id"] == str(old.id)
    changed = client.get(f"{URL}/updates", params={"since": since}).json()["conversations"]
    assert [c["id"] for c in changed] == [str(fresh.id)]


def test_eliminar_borra_el_chat_sus_dudas_y_avisos(client, db_session, ready):
    user, profile = ready
    chat, other = _seed(db_session, ready), _seed(db_session, ready, client_phone="977666555")
    db_session.add_all(
        [
            AssistantPendingQuestion(profile_id=profile.id, conversation_id=chat.id, conversation_ids=[str(chat.id)], question="Solo él"),
            AssistantPendingQuestion(
                profile_id=profile.id, conversation_id=chat.id, conversation_ids=[str(chat.id), str(other.id)],
                question="Ambos", context="Soy Rosa, ¿tienen parqueo?",
            ),
            Notification(user_id=user.id, type="assistant_escalation", title="x", message="Rosa", meta={"conversation_id": str(chat.id)}),
        ]
    )  # fmt: skip
    db_session.commit()
    chat_id = chat.id
    assert _bulk(client, "delete", chat_id).json() == {"ids": [str(chat_id)], "busy": 0}
    assert [c.id for c in _chats(db_session)] == [other.id]
    pending = db_session.query(AssistantPendingQuestion).one()
    assert pending.question == "Ambos" and pending.context is None and pending.conversation_ids == [str(other.id)]
    assert db_session.query(Notification).count() == 0


def test_eliminar_un_chat_que_atiende_el_musico_mantiene_callada_a_la_ia(client, db_session, ready, sent_messages):  # noqa: F811
    _receive(client)
    chat = _chats(db_session)[0]
    chat.status, chat.escalation_reason = "needs_musician", "Pide una persona"
    db_session.commit()
    sent_messages.clear()
    _bulk(client, "delete", chat.id)
    kept = _chats(db_session)[0]
    assert kept.messages == [] and kept.client_name is None and kept.extracted_data == {} and kept.escalation_reason is None
    assert _view(client, "inbox") == [] and client.patch(f"{URL}/{kept.id}/status", json={"status": "bot_active"}).status_code == 404
    _receive(client, "Hola otra vez")
    assert sent_messages == []
    assert [m["text"] for m in _view(client, "inbox")[0]["messages"]] == ["Hola otra vez"]


def test_no_se_elimina_un_chat_mientras_el_asistente_responde(client, db_session, ready):
    user, _ = ready
    chat = _seed(db_session, ready)
    whatsapp_queue.try_lock_chat(db_session, user_id=user.id, client_phone="51988777666")
    assert _bulk(client, "delete", chat.id).json() == {"ids": [], "busy": 1}
    assert len(_chats(db_session)) == 1


def test_no_se_tocan_chats_de_otra_cuenta(client, db_session, ready):
    from tests.integration.test_assistant_limits import _musician

    other_user, other_profile = _musician(db_session)
    foreign = _seed(db_session, (other_user, other_profile))
    assert _bulk(client, "delete", foreign.id).status_code == 404
    assert _bulk(client, "delete", uuid.uuid4()).status_code == 404
    assert len(_chats(db_session)) == 1


def test_estado_del_enlace(client, db_session, ready):
    _user, profile = ready
    link = BookingLink(token="t1", musician_id=profile.id, price=450, expires_at=datetime.utcnow() - timedelta(hours=1))
    db_session.add(link)
    db_session.flush()
    _seed(db_session, ready, last_booking_link_id=link.id)
    assert _view(client, "inbox")[0]["last_booking_link_status"] == "expired"
