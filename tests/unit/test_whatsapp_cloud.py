"""Pruebas unitarias para los 6 formatos de WhatsApp Cloud API (typing, CTA URL, botones, listas, ubicación y fotos)."""

from app.services import whatsapp_cloud as wa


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
