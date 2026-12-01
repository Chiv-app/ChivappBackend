"""Pruebas unitarias para los 6 formatos de WhatsApp Cloud API (typing, CTA URL, botones, listas, ubicación y fotos)."""

from types import SimpleNamespace

from app.services import whatsapp_cloud as wa
from app.services.assistant_agent import (
    AgentTurn,
    tool_send_portfolio_photos,
)


def _capture_posts(monkeypatch, responses=None):
    sent = []
    resp_iter = iter(responses or [])

    def fake_post(*, phone_number_id, access_token, payload, timeout=15.0):
        sent.append({"phone_number_id": phone_number_id, "payload": payload})
        try:
            return next(resp_iter)
        except StopIteration:
            return True

    monkeypatch.setattr(wa, "_post_whatsapp_payload", fake_post)
    return sent


def test_typing_indicator_payload(monkeypatch):
    sent = _capture_posts(monkeypatch)
    ok = wa.send_typing_indicator(
        phone_number_id="12345",
        access_token="tok",
        message_id="wamid.abc",
    )
    assert ok is True
    assert sent[0]["payload"] == {
        "messaging_product": "whatsapp",
        "status": "read",
        "message_id": "wamid.abc",
        "typing_indicator": {"type": "text"},
    }


def test_cta_url_and_fallback_to_text(monkeypatch):
    sent = _capture_posts(monkeypatch, responses=[False, True])
    ok = wa.send_cta_url_message(
        phone_number_id="12345",
        access_token="tok",
        to_phone="51999111222",
        body_text="Tu cotización es S/ 350.00",
        button_text="Reservar y pagar",
        url="https://chiv.app/p/xyz",
    )
    assert ok is True
    assert len(sent) == 2
    assert sent[0]["payload"]["type"] == "interactive"
    assert sent[0]["payload"]["interactive"]["type"] == "cta_url"
    assert sent[0]["payload"]["interactive"]["action"]["parameters"]["url"] == "https://chiv.app/p/xyz"
    assert sent[1]["payload"]["type"] == "text"
    assert "https://chiv.app/p/xyz" in sent[1]["payload"]["text"]["body"]


def test_dispatch_sends_photos_then_cta_url(monkeypatch):
    sent = _capture_posts(monkeypatch)
    ok = wa.dispatch_assistant_whatsapp_reply(
        phone_number_id="12345",
        access_token="tok",
        to_phone="51999111222",
        reply_text="Aquí tienes nuestras fotos y tu enlace.",
        booking_link_url="https://chiv.app/p/tok123",
        whatsapp_actions={
            "photos": [
                {"url": "https://chiv.app/uploads/a.jpg", "caption": "Mariachi"},
                {"url": "https://chiv.app/uploads/b.jpg", "caption": None},
            ]
        },
    )
    assert ok is True
    assert [s["payload"]["type"] for s in sent] == ["image", "image", "interactive"]
    assert sent[0]["payload"]["image"]["link"] == "https://chiv.app/uploads/a.jpg"
    assert sent[2]["payload"]["interactive"]["type"] == "cta_url"


def test_dispatch_location_request_and_quick_buttons_and_list(monkeypatch):
    sent_loc = _capture_posts(monkeypatch)
    wa.dispatch_assistant_whatsapp_reply(
        phone_number_id="12345",
        access_token="tok",
        to_phone="51999111222",
        reply_text="¿En qué dirección sería el evento?",
        whatsapp_actions={"request_location": True},
    )
    assert sent_loc[0]["payload"]["interactive"]["type"] == "location_request_message"

    sent_btns = _capture_posts(monkeypatch)
    wa.dispatch_assistant_whatsapp_reply(
        phone_number_id="12345",
        access_token="tok",
        to_phone="51999111222",
        reply_text="¿Qué prefieres hacer?",
        whatsapp_actions={
            "buttons": [
                {"id": "b1", "title": "Ver fotos"},
                {"id": "b2", "title": "Pedir descuento"},
            ]
        },
    )
    assert sent_btns[0]["payload"]["interactive"]["type"] == "button"
    assert len(sent_btns[0]["payload"]["interactive"]["action"]["buttons"]) == 2

    sent_list = _capture_posts(monkeypatch)
    wa.dispatch_assistant_whatsapp_reply(
        phone_number_id="12345",
        access_token="tok",
        to_phone="51999111222",
        reply_text="Elige un paquete:",
        whatsapp_actions={
            "list": {
                "button_label": "Ver paquetes",
                "section_title": "Paquetes",
                "rows": [
                    {"id": "p1", "title": "Estándar", "description": "S/ 350.00 · 5 integ."},
                    {"id": "p2", "title": "Reducido", "description": "S/ 280.00 · 4 integ."},
                ],
            }
        },
    )
    assert sent_list[0]["payload"]["interactive"]["type"] == "list"
    assert len(sent_list[0]["payload"]["interactive"]["action"]["sections"][0]["rows"]) == 2


def test_agent_tools_for_photos_and_packages():
    profile = SimpleNamespace(
        stage_name="Mariachi América",
        slug="mariachi-america",
        gallery_images=["/uploads/show1.jpg", "https://cdn.example/show2.jpg"],
        profile_image_url=None,
        price_per_hour=350,
        price_per_event=350,
        profile_type="group",
        group_size="4-5",
    )
    config = SimpleNamespace(
        packages=[
            {"id": "p1", "name": "Show estándar", "members_count": 5, "duration_hours": 1.0, "price": 350.0},
            {"id": "p2", "name": "Show reducido", "members_count": 4, "duration_hours": 1.0, "price": 280.0},
        ]
    )
    turn = AgentTurn(
        db=None,  # type: ignore[arg-type]
        user=None,
        profile=profile,
        config=config,
        conversation=SimpleNamespace(),
        channel_type="whatsapp",
        state={},
    )

    res_photos = tool_send_portfolio_photos(turn, {"limit": 2})
    assert res_photos["ok"] is True
    assert res_photos["enviadas"] == 2
    assert len(turn.whatsapp_actions["photos"]) == 2
    assert turn.whatsapp_actions["photos"][0]["url"].endswith("/uploads/show1.jpg")


def test_whatsapp_burst_debounce_merges_rapid_messages():
    import asyncio
    from app.services.whatsapp_debounce import clear_all_buffers, enqueue_whatsapp_burst

    flushed: list[tuple[str, dict]] = []

    async def scenario():
        enqueue_whatsapp_burst(
            key=("p1", "51999111222"),
            text="Hola",
            meta={"client_name": "Ana"},
            on_flush=lambda txt, m: flushed.append((txt, m)),
            debounce_seconds=0.08,
            max_wait_seconds=0.5,
        )
        await asyncio.sleep(0.03)
        enqueue_whatsapp_burst(
            key=("p1", "51999111222"),
            text="Quiero un mariachi el sábado",
            meta={"client_name": "Ana"},
            on_flush=lambda txt, m: flushed.append((txt, m)),
            debounce_seconds=0.08,
            max_wait_seconds=0.5,
        )
        await asyncio.sleep(0.03)
        enqueue_whatsapp_burst(
            key=("p1", "51999111222"),
            text="a las 8pm en Miraflores",
            meta={"client_name": "Ana"},
            on_flush=lambda txt, m: flushed.append((txt, m)),
            debounce_seconds=0.08,
            max_wait_seconds=0.5,
        )
        await asyncio.sleep(0.18)

    try:
        asyncio.run(scenario())
    finally:
        clear_all_buffers()

    assert len(flushed) == 1
    assert flushed[0][0] == "Hola\nQuiero un mariachi el sábado\na las 8pm en Miraflores"
