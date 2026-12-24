"""El asistente no pierde mensajes, no se contradice con el precio y reconoce al cliente que ya reservó."""

import json
import threading
import time as clock
from datetime import datetime, time, timedelta
from types import SimpleNamespace

import pytest

import app.services.musician_assistant as svc
from app.api import deps
from app.api.v1.endpoints import assistant as endpoints
from app.core.config import settings
from app.core.timezone import now_peru
from app.main import app
from app.models.booking import BookingStatus
from app.models.musician_assistant import (
    AssistantConversation,
    MusicianAssistantConfig,
    MusicianWhatsAppChannel,
    WhatsAppPendingMessage,
)
from app.models.notification import Notification
from app.models.user import User
from app.services import assistant_agent, assistant_usage, whatsapp_cloud, whatsapp_queue
from app.services.assistant_training import register_pending_question
from app.services.assistant_usage import claim_whatsapp_message, finish_whatsapp_message

from tests.conftest import TestingSessionLocal
from tests.integration.test_assistant_limits import (
    APP_SECRET,
    PHONE_NUMBER_ID,
    _connect_channel,
    _echo_payload,
    _musician,
    _payload,
    _post_webhook,
    _sign,
    _text_message,
)
from tests.integration.test_booking_flow_dec23 import World

pytestmark = pytest.mark.db

PHONE = "999111222"
PACKAGES = [
    {"id": "a", "name": "Dúo", "members_count": 2, "duration_hours": 1.0, "price": 300.0},
    {"id": "b", "name": "Cuarteto", "members_count": 4, "duration_hours": 2.0, "price": 600.0},
    {"id": "c", "name": "Banda", "members_count": 8, "duration_hours": 1.0, "price": 900.0},
]


@pytest.fixture
def sent(monkeypatch):
    """Lo que se enviaría a Meta; cada envío aceptado recibe un id."""
    out: list[str] = []

    def fake(*, payload, **_kw):
        if payload.get("typing_indicator"):
            return True
        out.append((payload.get("text") or {}).get("body") or json.dumps(payload, ensure_ascii=False))
        whatsapp_cloud._LAST_SENT_ID.set(f"wamid.out{len(out)}")
        return True

    monkeypatch.setattr(whatsapp_cloud, "_post_whatsapp_payload", fake)
    monkeypatch.setattr(settings, "META_WHATSAPP_APP_SECRET", APP_SECRET)
    return out


@pytest.fixture
def channel_user(db_session, sent):
    user, _ = _musician(db_session)
    _connect_channel(db_session, user)
    return user


@pytest.fixture
def parallel(client):
    """Cada petición con su propia sesión, como en producción."""

    def own_session():
        session = TestingSessionLocal()
        try:
            yield session
        finally:
            session.close()

    app.dependency_overrides[deps.get_db] = own_session
    return client


def _post(client, *messages):
    body = _payload(*messages)
    return _post_webhook(client, body, _sign(body))


def _chat(user) -> AssistantConversation:
    with TestingSessionLocal() as db:
        return db.query(AssistantConversation).filter_by(user_id=user.id).one()


# ── Mensajes seguidos ───────────────────────────────────────────────────────


def _in_threads(*calls):
    threads = [threading.Thread(target=c) for c in calls]
    for t in threads:
        t.start()
    return threads


def test_a_burst_gets_one_reply_and_keeps_every_message(parallel, channel_user, sent, monkeypatch):
    monkeypatch.setattr(settings, "WHATSAPP_DEBOUNCE_SECONDS", 0.6)
    results = []
    threads = []
    for i, body in enumerate(["Hola", "Quiero una serenata", "para el sábado en Lima"]):
        threads += _in_threads(lambda i=i, b=body: results.append(_post(parallel, _text_message(f"wamid.b{i}", b))))
        clock.sleep(0.2)
    for t in threads:
        t.join()

    assert [r.status_code for r in results] == [200, 200, 200]
    assert len(sent) == 1
    messages = _chat(channel_user).messages
    assert [m["sender"] for m in messages] == ["client", "assistant"]
    assert messages[0]["text"] == "Hola\nQuiero una serenata\npara el sábado en Lima"


def test_a_message_that_arrives_during_a_turn_is_answered_after_it(parallel, channel_user, sent, monkeypatch):
    started, release = threading.Event(), threading.Event()
    original = svc._build_assistant_reply

    def slow(**kwargs):
        if not started.is_set():
            started.set()
            release.wait(5)
        return original(**kwargs)

    monkeypatch.setattr(svc, "_build_assistant_reply", slow)
    (first,) = _in_threads(lambda: _post(parallel, _text_message("wamid.s1", "Hola, quiero cotizar")))
    assert started.wait(5)
    _post(parallel, _text_message("wamid.s2", "¿Cuánto cuesta?"))  # el chat está ocupado: responde de inmediato
    assert sent == []
    release.set()
    first.join()

    assert len(sent) == 2
    assert [m["sender"] for m in _chat(channel_user).messages] == ["client", "assistant", "client", "assistant"]
    with TestingSessionLocal() as db:
        assert db.query(WhatsAppPendingMessage).count() == 0


def test_the_musician_answering_from_the_phone_stops_the_reply_in_progress(parallel, channel_user, sent, monkeypatch):
    original = svc._build_assistant_reply

    def musician_is_faster(**kwargs):
        body = _echo_payload("wamid.echo", "Yo te atiendo")
        assert _post_webhook(parallel, body, _sign(body)).status_code == 200
        return original(**kwargs)

    monkeypatch.setattr(svc, "_build_assistant_reply", musician_is_faster)
    _post(parallel, _text_message("wamid.m1", "Hola, quiero cotizar"))

    chat = _chat(channel_user)
    assert sent == []
    assert [m["text"] for m in chat.messages] == ["Hola, quiero cotizar", "Yo te atiendo"]
    assert chat.status == "paused_by_musician"


def test_a_message_left_in_the_queue_is_answered_when_meta_retries(client, db_session, channel_user, sent):
    claim_whatsapp_message(db_session, "wamid.cut")
    finish_whatsapp_message(db_session, "wamid.cut")
    whatsapp_queue.enqueue(db_session, user_id=channel_user.id, client_phone="51999111222", client_name="Ana", body="Hola")

    _post(client, _text_message("wamid.cut", "Hola"))
    _post(client, _text_message("wamid.cut", "Hola"))

    assert len(sent) == 1


def test_a_message_that_could_not_be_stored_is_taken_again(client, channel_user, sent, monkeypatch):
    original = whatsapp_queue.enqueue
    monkeypatch.setattr(whatsapp_queue, "enqueue", lambda *a, **k: 1 / 0)
    with pytest.raises(ZeroDivisionError):
        _post(client, _text_message("wamid.r1", "Hola"))
    monkeypatch.setattr(whatsapp_queue, "enqueue", original)

    assert _post(client, _text_message("wamid.r1", "Hola")).status_code == 200
    assert len(sent) == 1


def test_an_audio_whose_request_died_is_recovered(client, db_session, channel_user, sent, monkeypatch):
    monkeypatch.setattr(svc, "extract_booking_fields_from_text_or_audio", lambda **_k: {})
    audio = {"from": "51999111222", "id": "wamid.a9", "type": "audio", "audio": {"data_base64": "AAAA"}}
    claim_whatsapp_message(db_session, "wamid.a9")

    # Mientras otra petición puede tenerlo se pide a Meta que insista; no se da por recibido.
    assert _post(client, audio).status_code == 503 and sent == []
    monkeypatch.setattr(assistant_usage, "MESSAGE_LEASE_SECONDS", 0)
    assert _post(client, audio).status_code == 200
    assert _post(client, audio).status_code == 200
    assert len(sent) == 1


def test_a_failure_after_saving_does_not_repeat_the_message(client, channel_user, sent, monkeypatch):
    monkeypatch.setattr(endpoints, "_deliver_turn", lambda *a, **k: 1 / 0)
    _post(client, _text_message("wamid.d1", "Hola"))
    assert [m["text"] for m in _chat(channel_user).messages if m["sender"] == "client"] == ["Hola"]


def test_a_chat_is_attended_by_one_request_and_a_dead_one_does_not_block_it(db_session, channel_user, monkeypatch):
    chat = {"user_id": channel_user.id, "client_phone": PHONE}
    assert whatsapp_queue.try_lock_chat(db_session, **chat)
    assert not whatsapp_queue.try_lock_chat(db_session, **chat)
    monkeypatch.setattr(whatsapp_queue, "TURN_LEASE_SECONDS", 0)
    assert whatsapp_queue.try_lock_chat(db_session, **chat)
    whatsapp_queue.unlock_chat(db_session, **chat)


def test_an_internal_failure_keeps_the_message_and_frees_the_chat(client, db_session, channel_user, sent, monkeypatch):
    original = endpoints.process_assistant_turn
    monkeypatch.setattr(endpoints, "process_assistant_turn", lambda *a, **k: 1 / 0)
    assert _post(client, _text_message("wamid.f1", "Hola")).status_code == 200
    assert _chat(channel_user).messages[-1]["text"] == "Hola"
    assert db_session.query(Notification).filter_by(type="assistant_whatsapp_error").count() == 1

    monkeypatch.setattr(endpoints, "process_assistant_turn", original)
    _post(client, _text_message("wamid.f2", "¿Hola?"))
    assert len(sent) == 1


# ── Mensajes que Meta no entrega ────────────────────────────────────────────


def _status(wa_id, code=131026):
    value = {
        "metadata": {"phone_number_id": PHONE_NUMBER_ID},
        "statuses": [{"id": wa_id, "status": "failed", "recipient_id": "51999111222",
                      "errors": [{"code": code, "title": "Message undeliverable"}]}],
    }
    return json.dumps({"entry": [{"changes": [{"field": "messages", "value": value}]}]}).encode()


def test_an_undelivered_reply_is_marked_and_the_musician_is_told_once(client, db_session, channel_user, sent):
    _post(client, _text_message("wamid.d1", "Hola"))
    assert _chat(channel_user).messages[-1]["wa_ids"] == ["wamid.out1"]

    for wa_id in ("wamid.otro", "wamid.out1", "wamid.out1"):
        assert _post_webhook(client, _status(wa_id), _sign(_status(wa_id))).status_code == 200

    assert _chat(channel_user).messages[-1]["delivery"] == "failed"
    notices = db_session.query(Notification).filter_by(user_id=channel_user.id, type="assistant_whatsapp_error").all()
    assert [n.title for n in notices] == ["Un cliente quedó sin respuesta"]


def test_the_id_meta_returns_is_read_from_the_response():
    ok = SimpleNamespace(json=lambda: {"messages": [{"id": "wamid.X"}]})
    assert whatsapp_cloud._parse_sent_id(ok) == "wamid.X"
    assert whatsapp_cloud._parse_sent_id(SimpleNamespace(json=lambda: {})) is None


# ── Audio que no se entiende ────────────────────────────────────────────────


def test_an_audio_that_cannot_be_understood_is_asked_again(client, channel_user, sent, monkeypatch):
    monkeypatch.setattr(svc, "extract_booking_fields_from_text_or_audio", lambda **_k: {})
    audio = {"from": "51999111222", "id": "wamid.a1", "type": "audio", "audio": {"data_base64": "AAAA"}}

    _post(client, audio)

    assert sent == [svc.AUDIO_NOT_UNDERSTOOD_REPLY]
    assert _chat(channel_user).messages[0]["media_type"] == "audio"


# ── Precios ─────────────────────────────────────────────────────────────────


def _config(profile, **extra) -> MusicianAssistantConfig:
    values = {"packages": PACKAGES, "zone_surcharges": [], "max_discount_amount": 0, "max_discount_percent": 0, **extra}
    return MusicianAssistantConfig(profile_id=profile.id, enabled=True, **values)


def test_without_members_the_duration_chooses_the_package(db_session):
    _, profile = _musician(db_session)
    config = _config(profile)
    assert svc.calculate_smart_quote(profile, config, duration_hours=2)["package_name"] == "Cuarteto"
    assert svc.calculate_smart_quote(profile, config, duration_hours=1)["package_name"] == "Banda"


def test_the_cheaper_option_really_costs_less_for_the_same_hours(db_session):
    _, profile = _musician(db_session)
    config = _config(profile)
    members, prices = 8, []
    while option := svc.cheaper_option(profile, config, members_count=members, duration_hours=1):
        prices.append(option["final_price"])
        members = option["members_count"]
    assert prices == sorted(prices, reverse=True) and prices[-1] == 300
    assert max(prices) < 900


def test_the_first_request_for_a_discount_does_not_give_the_maximum(db_session):
    _, profile = _musician(db_session)
    config = _config(
        profile, max_discount_amount=100, max_discount_percent=0, negotiation_rules={"stepped_discount": True}
    )

    def discount(round_):
        return svc.calculate_smart_quote(
            profile, config, members_count=8, requested_discount=True, discount_round=round_
        )["discount_applied"]

    assert discount(0) == discount(1) == 0 < discount(2) < discount(3) == 100


def test_the_rules_engine_counts_the_discount_rounds(client, db_session, channel_user, sent):
    profile = svc.list_user_profiles(db_session, channel_user)[0]
    config = svc.get_or_create_assistant_config(db_session, profile)
    config.packages = PACKAGES[:1]
    config.max_discount_amount, config.max_discount_percent = 100, 0
    config.negotiation_rules = {"stepped_discount": True}
    db_session.commit()

    for i in range(3):
        _post(client, _text_message(f"wamid.r{i}", "¿Me haces un descuento en el precio?"))

    assert _chat(channel_user).extracted_data["discount_round"] == 3
    assert "S/ 200.00" not in sent[0] and "S/ 200.00" in sent[2]


# ── Horarios que pasan la medianoche ────────────────────────────────────────


def test_a_show_past_midnight_sees_the_whole_interval(db_session, client, monkeypatch):
    world = World(db_session, client)
    day = now_peru().date() + timedelta(days=20)
    after_midnight = datetime.combine(day + timedelta(days=1), time(1, 0))

    def busy(_user, start, end):
        block = {"start": after_midnight.isoformat(), "end": (after_midnight + timedelta(hours=1)).isoformat()}
        return SimpleNamespace(busy=[block] if start < after_midnight < end else [])

    monkeypatch.setattr(svc, "get_busy_blocks", busy)
    monkeypatch.setattr(svc, "list_calendar_events", lambda *_a: [])

    def free(end):
        return svc.check_profile_availability_summary(db_session, world.musician, day, time(23, 0), end)[0]

    assert free(time(0, 30)) is True
    assert free(time(2, 0)) is False


# ── El cliente que ya reservó ───────────────────────────────────────────────


@pytest.fixture
def booked(db_session, client, sent):
    world = World(db_session, client)
    _connect_channel(db_session, world.musician_user)
    world.client_user.phone = "+51" + PHONE
    world.show = world.booking(start=time(20, 0), end=time(21, 0))
    conversation = AssistantConversation(
        user_id=world.musician_user.id, profile_id=world.musician.id, channel="whatsapp", client_phone=PHONE,
        client_name="Ana", status="link_sent", messages=[],
        extracted_data={"event_date": world.show.event_date.isoformat(), "start_time": "20:00", "event_type": "Serenata",
                        "location_address": "Jr. Ayacucho 123", "location_city": "Lima", "duration_hours": 1},
    )
    db_session.add(conversation)
    db_session.commit()
    world.conversation = conversation
    return world


def test_a_client_who_already_paid_is_not_told_the_date_is_taken(booked, client, sent):
    _post(client, _text_message("wamid.o1", "Entonces nos vemos ese día"))
    assert "ya está confirmada" in sent[0] and "no podemos" not in sent[0]


def test_another_client_still_sees_the_date_as_taken(booked, client, sent, db_session):
    booked.client_user.phone = "988777666"
    db_session.commit()
    _post(client, _text_message("wamid.o2", "Entonces nos vemos ese día"))
    assert "no podemos" in sent[0]


def test_the_tools_recognise_the_clients_own_booking(booked, db_session):
    turn = assistant_agent.AgentTurn(
        db=db_session, user=booked.musician_user, profile=booked.musician,
        config=svc.get_or_create_assistant_config(db_session, booked.musician), conversation=booked.conversation,
        channel_type="whatsapp", state=dict(booked.conversation.extracted_data),
    )
    assert assistant_agent.tool_check_availability(turn, {})["reserva_propia"] is True
    result = assistant_agent.tool_create_booking_link(turn, {})
    assert result["reserva_propia"] is True and turn.booking_link is None

    booked.show.status = BookingStatus.cancelled
    db_session.commit()
    assert "reserva_propia" not in assistant_agent.tool_check_availability(turn, {})


# ── Dudas ───────────────────────────────────────────────────────────────────


def test_a_new_question_notifies_the_musician_only_once(booked, db_session):
    user = db_session.get(User, booked.musician_user.id)
    for _ in range(2):
        register_pending_question(
            db_session, booked.musician, booked.conversation, "¿Llevan pista?", notify=user
        )
    db_session.commit()
    notices = db_session.query(Notification).filter_by(user_id=user.id, type="assistant_pending_question").all()
    assert len(notices) == 1 and notices[0].meta["link"] == "/musician/assistant?tab=pending"
