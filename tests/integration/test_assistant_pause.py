"""La IA calla cuando el músico envía un mensaje, pausa o bloquea; también si lo hace mientras ella redacta."""

import pytest
from sqlalchemy.orm import Session

from app.api.v1.endpoints import assistant as endpoints
from app.models.musician_assistant import AssistantConversation, MusicianAssistantConfig, MusicianWhatsAppChannel
from app.models.user import User
from app.services import musician_assistant as svc
from app.services.calendar_service import BusyResult
from tests.integration.test_assistant_attention import EVENT_DATE, _channel, _receive, ready  # noqa: F401
from tests.integration.test_assistant_limits import sent_messages  # noqa: F401

pytestmark = pytest.mark.db
FULL = f"Quiero un show de cumpleaños el {EVENT_DATE} a las 8 pm en Jr. Los Pinos 123, Comas"
URL = "/api/v1/assistant/conversations"
ECHOES = {
    "text": ({"type": "text", "text": {"body": "Yo te atiendo"}}, "Yo te atiendo"),
    "audio": ({"type": "audio", "audio": {"id": "a"}}, "🎤 Audio"),
    "image": ({"type": "image", "image": {"id": "i"}}, "📷 Foto"),
    "caption": ({"type": "image", "image": {"id": "i", "caption": "Mi lista"}}, "Mi lista"),
    "document": ({"type": "document", "document": {"id": "d"}}, "📄 Documento"),
}


def _chat(db_session):
    db_session.expire_all()
    return db_session.query(AssistantConversation).one()


def _echo(db_session, user, echo):
    endpoints._handle_musician_echo(db_session, user, _channel(db_session, user), "51999111222", echo)


@pytest.fixture
def while_writing(monkeypatch):
    """Ejecuta algo justo mientras la IA prepara la respuesta (al consultar la agenda)."""

    def arrange(action):
        done = []

        def busy(*_args):
            if not done:
                done.append(True)
                action()
            return BusyResult(connected=False)

        monkeypatch.setattr(svc, "get_busy_blocks", busy)
        return done

    return arrange


@pytest.mark.parametrize("kind", ECHOES)
@pytest.mark.parametrize("during", [False, True])
def test_un_mensaje_del_musico_calla_a_la_ia(client, db_session, ready, sent_messages, while_writing, kind, during):  # noqa: F811
    user, _ = ready
    echo, shown = ECHOES[kind]
    _receive(client, "Hola")
    sent = len(sent_messages)
    if during:
        done = while_writing(lambda: _echo(db_session, user, echo))
    else:
        _echo(db_session, user, echo)
    _receive(client, FULL)
    chat = _chat(db_session)
    assert not during or done
    assert chat.status == "paused_by_musician" and chat.paused_until is not None
    assert [m["text"] for m in chat.messages if m["sender"] == "musician"] == [shown]
    _receive(client, "¿Sigues ahí?")
    assert len(sent_messages) == sent


@pytest.mark.parametrize("action", ["pausar", "bloquear", "apagar perfil", "apagar whatsapp"])
def test_lo_que_hace_en_chivapp_mientras_la_ia_redacta_tambien_la_calla(  # noqa: F811
    client, db_session, ready, sent_messages, while_writing, action  # noqa: F811
):
    user, profile = ready
    user_id, profile_id = user.id, profile.id
    _receive(client, "Hola")
    chat_id, sent = _chat(db_session).id, len(sent_messages)

    def act():
        # Otra conexión, como en producción: el turno en curso no ve el cambio en su propia sesión.
        with Session(db_session.get_bind()) as other:
            me = other.get(User, user_id)
            if action == "pausar":
                from app.schemas.assistant import AssistantConversationStatusUpdate

                body = AssistantConversationStatusUpdate(status="paused_by_musician")
                endpoints.update_assistant_conversation_status(chat_id, body, other, me)
            elif action == "bloquear":
                endpoints.block_conversation_contact(chat_id, other, me)
            elif action == "apagar perfil":
                other.query(MusicianAssistantConfig).filter_by(profile_id=profile_id).one().enabled = False
                other.commit()
            else:
                other.query(MusicianWhatsAppChannel).filter_by(user_id=user_id).one().is_active = False
                other.commit()

    done = while_writing(act)
    _receive(client, FULL)
    assert done and len(sent_messages) == sent
    expected = {"pausar": "paused_by_musician", "bloquear": "ignored_personal"}.get(action)
    chat = _chat(db_session)
    assert expected is None or (chat.status == expected and chat.paused_until is None)
    _receive(client, "¿Sigues ahí?")
    assert len(sent_messages) == sent


@pytest.mark.parametrize("kind", ["reaction", "edit", "revoke"])
def test_reaccionar_no_pausa(client, db_session, ready, sent_messages, kind):  # noqa: F811
    user, _ = ready
    _receive(client, "Hola")
    _echo(db_session, user, {"type": kind, kind: {"emoji": "👍"}})
    assert _chat(db_session).status == "bot_active"
    sent = len(sent_messages)
    _receive(client, FULL)
    assert len(sent_messages) == sent + 1


def test_al_reactivar_vuelve_a_responder(client, db_session, ready, sent_messages):  # noqa: F811
    user, _ = ready
    _receive(client, "Hola")
    _echo(db_session, user, ECHOES["audio"][0])
    client.patch(f"{URL}/{_chat(db_session).id}/status", json={"status": "bot_active"})
    sent = len(sent_messages)
    _receive(client, FULL)
    assert len(sent_messages) == sent + 1


def test_con_la_pausa_automatica_apagada_la_ia_sigue(client, db_session, ready, sent_messages):  # noqa: F811
    user, _ = ready
    _channel(db_session, user).auto_pause_on_human_reply = False
    db_session.commit()
    _receive(client, "Hola")
    _echo(db_session, user, ECHOES["audio"][0])
    sent = len(sent_messages)
    _receive(client, FULL)
    assert len(sent_messages) == sent + 1
