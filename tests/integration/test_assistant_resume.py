"""El músico devuelve el chat y la IA retoma sola, con lo que se habló mientras estaba en pausa."""

from datetime import datetime, timedelta

import pytest

import app.services.assistant_agent as agent
from app.api.v1.endpoints import assistant as endpoints
from app.core.config import settings
from app.models.musician_assistant import MusicianAssistantConfig
from app.models.profile_status import ProfileStatus
from app.services import musician_assistant as svc
from app.services import whatsapp_queue
from tests.integration.test_assistant_agent import _text, engine  # noqa: F401
from tests.integration.test_assistant_attention import EVENT_DATE, _channel, _receive, _receive_raw, ready  # noqa: F401
from tests.integration.test_assistant_limits import sent_messages  # noqa: F401
from tests.integration.test_assistant_pause import FULL, URL, _chat, _echo

pytestmark = pytest.mark.db


def _says(db_session, user, text):
    _echo(db_session, user, {"type": "text", "text": {"body": text}})


def _resume(client, db_session):
    return client.post(f"{URL}/{_chat(db_session).id}/resume")


def _history(call):
    return [
        (s["type"], s["content"] if isinstance(s["content"], str) else s["content"][0]["text"])
        for s in call["steps"]
        if s["type"] in ("user_input", "model_output")
    ]


@pytest.fixture
def paused(client, db_session, ready, sent_messages, engine):  # noqa: F811
    """Un chat donde la IA saludó, el músico tomó el control y el cliente dejó una pregunta."""
    user, _ = ready
    engine.use(lambda *_: _text("¡Hola! ¿Qué fecha tienes en mente?"))
    _receive(client, "Hola")
    _says(db_session, user, "Soy Carlos, te lo dejo en S/ 400")
    _receive(client, f"Es para el {EVENT_DATE} a las 8 pm")
    _receive(client, "¿Incluye sonido?")
    engine.seen.clear()
    sent_messages.clear()
    return user


def test_retoma_con_todo_lo_hablado_en_la_pausa(client, db_session, paused, sent_messages, engine):  # noqa: F811
    engine.use(lambda *_: _text("Sí, incluye sonido por S/ 400."))
    before = len(_chat(db_session).messages)
    res = _resume(client, db_session)
    assert res.status_code == 200, res.text
    assert res.json()["status"] == "bot_active" and res.json()["unanswered"] is False
    assert [m["text"] for m in sent_messages] == ["Sí, incluye sonido por S/ 400."]
    # No se repite el mensaje del cliente: solo se agrega la respuesta.
    assert len(_chat(db_session).messages) == before + 1
    call = engine.seen[0]
    assert _history(call) == [
        ("user_input", "Hola"),
        ("model_output", "¡Hola! ¿Qué fecha tienes en mente?"),
        ("model_output", "Soy Carlos, te lo dejo en S/ 400"),
        ("user_input", f"Es para el {EVENT_DATE} a las 8 pm\n¿Incluye sonido?"),
    ]
    assert "te lo devuelve" in call["system"] and "«Soy Carlos, te lo dejo en S/ 400»" in call["system"]


def test_un_turno_normal_tambien_ve_lo_que_escribio_el_musico(client, db_session, ready, sent_messages, engine):  # noqa: F811
    user, _ = ready
    engine.use(lambda *_: _text("¡Hola!"))
    _receive(client, "Hola")
    _says(db_session, user, "Ese día puedo")
    chat = _chat(db_session)
    client.patch(f"{URL}/{chat.id}/status", json={"status": "bot_active"})
    _receive(client, "Perfecto")
    assert ("model_output", "Ese día puedo") in _history(engine.seen[-1])
    assert "te lo devuelve" not in engine.seen[-1]["system"]


def test_si_el_musico_ya_contesto_la_ia_continua_sin_inventar_un_mensaje(  # noqa: F811
    client, db_session, paused, sent_messages, engine  # noqa: F811
):
    _says(db_session, paused, "Sí, incluye sonido")
    engine.use(lambda *_: _text("¿Me das la dirección del evento?"))
    res = _resume(client, db_session)
    assert res.status_code == 200, res.text
    assert _history(engine.seen[0])[-1] == ("user_input", agent.CONTINUE_INPUT)
    assert "no ha escrito nada nuevo" in engine.seen[0]["system"]
    assert agent.CONTINUE_INPUT not in [m["text"] for m in _chat(db_session).messages]
    # Una segunda vez no insiste: ahora le toca al cliente.
    assert _resume(client, db_session).status_code == 409
    assert len(sent_messages) == 1


def test_sin_modelo_no_contradice_al_musico(client, db_session, paused, sent_messages, engine):  # noqa: F811
    """El respaldo por reglas no lee lo que habló el músico: cotizaría S/ 450 cuando él ofreció S/ 400."""
    engine.use(lambda *_: None)
    res = _resume(client, db_session)
    assert res.status_code == 409 and "quedó atento" in res.json()["detail"]
    assert _chat(db_session).status == "bot_active" and not sent_messages


def test_sin_modelo_contesta_si_el_musico_solo_pauso(client, db_session, ready, sent_messages, engine):  # noqa: F811
    engine.use(lambda *_: None)
    _receive(client, "Hola")
    client.patch(f"{URL}/{_chat(db_session).id}/status", json={"status": "paused_by_musician"})
    _receive(client, FULL)
    sent_messages.clear()
    assert _resume(client, db_session).status_code == 200
    assert _chat(db_session).extracted_data["event_date"] == EVENT_DATE and len(sent_messages) == 1


def test_sin_modelo_un_turno_normal_deriva_si_el_musico_dio_otro_precio(  # noqa: F811
    client, db_session, paused, sent_messages, engine  # noqa: F811
):
    client.patch(f"{URL}/{_chat(db_session).id}/status", json={"status": "bot_active"})
    engine.use(lambda *_: None)
    _receive(client, "En Jr. Los Pinos 123, Lima, es un cumpleaños")
    assert _chat(db_session).status == "needs_musician"
    assert len(sent_messages) == 1 and "450" not in sent_messages[0]["text"] and not sent_messages[0]["booking_link_url"]


@pytest.mark.parametrize("offer", ["Te lo puedo dejar en 400", "Te hago 400", "400", "Serían 400 soles"])
def test_reconoce_el_precio_que_dio_el_musico(client, db_session, paused, sent_messages, engine, offer):  # noqa: F811
    chat = _chat(db_session)
    chat.messages = [{**m, "text": offer} if m["sender"] == "musician" else m for m in chat.messages]
    db_session.commit()
    engine.use(lambda *_: _text("Quedamos en S/ 400, ¿me das la dirección?"))
    assert _resume(client, db_session).status_code == 200
    assert sent_messages[0]["text"].startswith("Quedamos en S/ 400")


def test_escucha_los_audios_que_llegaron_en_la_pausa(  # noqa: F811
    client, db_session, paused, sent_messages, engine, monkeypatch  # noqa: F811
):
    _receive_raw(client, {"type": "audio", "audio": {"id": "media-1"}})
    assert _chat(db_session).messages[-1]["text"] == "🎤 Audio"
    monkeypatch.setattr(endpoints, "_download_whatsapp_audio_base64", lambda media_id, _t: ("QUJD", "audio/ogg"))
    monkeypatch.setattr(
        svc, "extract_booking_fields_from_text_or_audio", lambda **_kw: {"transcript": "¿Y cuántos músicos van?"}
    )
    engine.use(lambda *_: _text("Van 4 músicos."))
    assert _resume(client, db_session).status_code == 200
    assert _history(engine.seen[0])[-1][1].endswith("¿Y cuántos músicos van?")
    heard = [m for m in _chat(db_session).messages if m["media_type"] == "audio"]
    assert [m["text"] for m in heard] == ["¿Y cuántos músicos van?"] and "wa_media_id" not in heard[0]


def test_si_solo_hay_algo_que_no_puede_leer_no_responde_a_ciegas(  # noqa: F811
    client, db_session, ready, sent_messages, engine, monkeypatch  # noqa: F811
):
    user, _ = ready
    engine.use(lambda *_: _text("¡Hola!"))
    _receive(client, "Hola")
    _says(db_session, user, "Mándame la foto del local")
    _receive_raw(client, {"type": "image", "image": {"id": "i"}})
    sent_messages.clear()
    res = _resume(client, db_session)
    assert res.status_code == 409 and "Respóndele tú" in res.json()["detail"]
    assert _chat(db_session).status == "paused_by_musician" and not sent_messages


@pytest.mark.parametrize("case", ["bloqueado", "whatsapp apagado", "perfil apagado", "perfil oculto", "admin", "24 h", "ocupado"])
def test_no_retoma_cuando_no_corresponde(client, db_session, paused, sent_messages, engine, case):  # noqa: F811
    chat = _chat(db_session)
    channel = _channel(db_session, paused)
    profile_id = chat.profile_id
    if case == "bloqueado":
        assert client.post(f"{URL}/{chat.id}/block-contact").status_code == 200
    elif case == "whatsapp apagado":
        channel.is_active = False
    elif case == "admin":
        channel.admin_paused = True
    elif case == "perfil apagado":
        db_session.query(MusicianAssistantConfig).filter_by(profile_id=profile_id).one().enabled = False
    elif case == "perfil oculto":
        chat.profile.status = ProfileStatus.draft
    elif case == "24 h":
        old = (datetime.utcnow() - timedelta(hours=25)).isoformat()
        chat.messages = [{**m, "created_at": old} for m in chat.messages]
    else:
        assert whatsapp_queue.try_lock_chat(db_session, user_id=paused.id, client_phone=svc.conversation_address(chat))
    db_session.commit()
    status = _chat(db_session).status
    res = _resume(client, db_session)
    assert res.status_code == 409, res.text
    assert _chat(db_session).status == status and not sent_messages and not engine.seen


def test_si_el_musico_escribe_mientras_redacta_no_se_envia(  # noqa: F811
    client, db_session, paused, sent_messages, engine  # noqa: F811
):
    def script(*_):
        _says(db_session, paused, "Mejor le contesto yo")
        return _text("Sí, incluye sonido.")

    engine.use(script)
    assert _resume(client, db_session).status_code == 409
    assert _chat(db_session).status == "paused_by_musician" and not sent_messages


def test_no_se_puede_retomar_el_chat_de_otro_musico(client, db_session, paused, sent_messages):  # noqa: F811
    from tests.integration.test_assistant_limits import _login, _musician

    chat_id = _chat(db_session).id
    other, _ = _musician(db_session)
    _login(client, other)
    assert client.post(f"{URL}/{chat_id}/resume").status_code == 404
