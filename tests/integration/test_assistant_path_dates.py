"""Fechas especiales y camino de respuesta que define el músico, en los dos motores."""

from datetime import date, datetime, timedelta

import pytest

from app.models.musician_assistant import MusicianAssistantConfig
from app.models.notification import Notification
from app.services import assistant_agent as agent
from app.services import assistant_dates as dates
from app.services import assistant_path as path
from app.services import musician_assistant as svc
from tests.integration.test_assistant_agent import _calls, _result_of, _text, engine  # noqa: F401
from tests.integration.test_assistant_attention import _receive, ready  # noqa: F401
from tests.integration.test_assistant_limits import sent_messages  # noqa: F401
from tests.integration.test_assistant_pause import _chat

pytestmark = pytest.mark.db
DAY = svc.get_lima_now().date() + timedelta(days=40)
FULL = f"Cumpleaños el {DAY.day} de {svc._MONTH_NAMES[DAY.month - 1]} a las 8pm en Av. Arequipa 123, Lima"
CATALOG = "https://ejemplo.pe/precios"


@pytest.fixture(autouse=True)
def daytime(monkeypatch):
    noon = datetime.combine(svc.get_lima_now().date(), datetime.min.time()).replace(hour=12)
    clock = {"now": noon}
    monkeypatch.setattr(svc, "get_lima_now", lambda: clock["now"])
    return clock


def _save(client, **config):
    return client.put("/api/v1/assistant/config", json=config)


def _path(client, cases=(), phone="999888777", **steps):
    res = _save(client, reply_path={"steps": steps, "cases": list(cases), "phone": phone})
    assert res.status_code == 200, res.text
    return res.json()


def _own(**extra):
    return {"id": "a", "name": "Aniversario del barrio", "start_date": DAY.isoformat(), "yearly": False, **extra}


def _last(sent):
    return sent[-1]["text"]


# --- Fechas ---


def _config(*entries, percent=20):
    return MusicianAssistantConfig(special_dates=list(entries), special_date_surcharge_percent=percent)


@pytest.mark.parametrize(
    ("day", "name"),
    [
        (date(2027, 5, 9), "Día de la Madre"),
        (date(2027, 5, 8), "Día de la Madre"),
        (date(2022, 5, 7), "Día de la Madre"),  # víspera antes del 8
        (date(2022, 5, 14), None),  # sábado siguiente al Día de la Madre
        (date(2027, 6, 20), "Día del Padre"),
        (date(2027, 12, 25), "Navidad"),
        (date(2027, 3, 3), None),
    ],
)
def test_fechas_conocidas(day, name):
    special = dates.special_date_for(_config(), day)
    assert (special and special["name"]) == name


def test_lo_que_define_el_musico_gana():
    config = _config(
        {"name": "Fiestas", "start_date": "2026-12-20", "end_date": "2027-01-03", "yearly": True, "surcharge_kind": "percent", "surcharge_value": 50},
        {"name": "Mi santo", "start_date": "2026-12-26", "yearly": True, "surcharge_kind": "amount", "surcharge_value": 80},
        {"name": "Día del Padre", "holiday": "dia_padre", "surcharge_kind": "none"},
    )
    cost = lambda d: dates.surcharge_for(config, dates.special_date_for(config, d), 1000)  # noqa: E731
    assert cost(date(2028, 1, 2)) == 500  # rango que cruza el año, todos los años
    assert cost(date(2028, 12, 26)) == 80  # la más corta gana
    assert cost(date(2027, 6, 20)) == 0
    assert cost(date(2027, 5, 9)) == 200  # las demás conservan el recargo general
    assert dates.special_date_for(config, date(2028, 1, 4)) is None


def test_guarda_y_devuelve_las_fechas_y_quedan_en_las_versiones(client, db_session, ready):  # noqa: F811
    saved = _save(client, special_dates=[_own(surcharge_kind="amount", surcharge_value=100), {"id": "m", "holiday": "dia_madre"}])
    assert saved.status_code == 200, saved.text
    assert [d["name"] for d in saved.json()["special_dates"]] == ["Aniversario del barrio", "Día de la Madre"]
    _save(client, special_dates=[])
    versions = client.get("/api/v1/assistant/versions").json()
    first = min(v["number"] for v in versions)
    assert client.post(f"/api/v1/assistant/versions/{first}/restore").status_code == 200
    assert len(client.get("/api/v1/assistant/config").json()["special_dates"]) == 2


@pytest.mark.parametrize(
    "bad",
    [
        {"start_date": None},
        {"name": " "},
        {"end_date": (DAY - timedelta(days=1)).isoformat()},
        {"holiday": "otra"},
        {"surcharge_kind": "percent", "surcharge_value": 301},
    ],
)
def test_no_guarda_fechas_incompletas(client, ready, bad):  # noqa: F811
    assert _save(client, special_dates=[{**_own(), **bad}]).status_code == 422


def test_la_vista_previa_usa_la_fecha_elegida(client, ready):  # noqa: F811
    config = {**client.get("/api/v1/assistant/config").json(), "special_dates": [_own(surcharge_kind="amount", surcharge_value=100)]}
    body = client.post("/api/v1/assistant/preview/quote", json={"config": config, "event_date": DAY.isoformat()}).json()
    assert body["total"] == 550 and body["lines"][-1]["label"] == "Fecha especial (Aniversario del barrio)"


def test_no_atiende_ese_dia_reglas(client, db_session, ready, sent_messages):  # noqa: F811
    _save(client, special_dates=[_own(action="closed")])
    _receive(client, FULL)
    assert "no atendemos (Aniversario del barrio)" in _last(sent_messages) and "/p/" not in _last(sent_messages)
    assert _chat(db_session).status == "bot_active"


def test_no_atiende_ese_dia_ia(client, db_session, ready, sent_messages, engine):  # noqa: F811
    _save(client, special_dates=[_own(action="closed", note="Viajamos con la banda.")])
    results = {}

    def script(_system, steps):
        for tool in ("update_reservation", "create_booking_link"):
            results[tool] = _result_of(steps, tool)
        if results["update_reservation"] is None:
            return _calls(
                ("update_reservation", {"event_date": DAY.isoformat(), "start_time": "20:00", "event_type": "Boda", "location_address": "Av. A 1", "district": "Lima"}),
                ("create_booking_link", {}),
            )
        return _text("Ese día no atendemos. ¿Te sirve otra fecha?")

    engine.use(script)
    _receive(client, "Hola")
    assert "no atiende" in results["update_reservation"]["accion"] and "error" in results["create_booking_link"]
    assert "Viajamos con la banda." in engine.seen[0]["system"] and "NO atiende" in engine.seen[0]["system"]
    assert _chat(db_session).status == "bot_active"


def test_fecha_que_atiende_el_musico(client, db_session, ready, sent_messages):  # noqa: F811
    _save(client, special_dates=[_own(action="handoff")])
    _receive(client, FULL)
    assert _chat(db_session).escalation_reason == "Fecha especial: Aniversario del barrio"


# --- Camino ---


def test_sin_camino_todo_sigue_igual(client, db_session, ready, sent_messages):  # noqa: F811
    _receive(client)
    assert "450.00" in _last(sent_messages)
    _receive(client, FULL)
    assert "/p/" in _last(sent_messages)


@pytest.mark.parametrize(
    ("steps", "cases", "phone"),
    [
        ({"price": {"action": "link", "url": "http://ejemplo.pe"}}, [], None),
        ({"price": {"action": "link", "url": "https://user@ejemplo.pe"}}, [], None),
        ({"price": {"action": "call"}}, [], None),
        ({"start": {"action": "handoff"}}, [], None),
        ({"price": {"action": "message", "message": "hola"}}, [], None),
        ({}, [{"id": "1", "when": "Es una empresa", "action": "auto"}], None),
        ({"price": {"action": "call"}}, [], "abc"),
    ],
)
def test_no_guarda_un_camino_incompleto(client, ready, steps, cases, phone):  # noqa: F811
    res = _save(client, reply_path={"steps": steps, "cases": cases, "phone": phone})
    assert res.status_code == 422


def test_precio_con_llamada_en_horario_y_fuera_de_horario(client, db_session, ready, sent_messages, daytime):  # noqa: F811
    _path(client, price={"action": "call", "message": "Cada show es distinto, conversemos."})
    _receive(client)
    assert "Cada show es distinto" in _last(sent_messages) and "999 888 777, de 9:00 a. m. a 9:00 p. m." in _last(sent_messages)
    assert "450" not in _last(sent_messages)
    assert _chat(db_session).status == "bot_active"

    daytime["now"] = daytime["now"].replace(hour=23)
    _receive(client, "¿Y cuánto cuesta entonces?")
    assert "a qué hora te podemos llamar" in _last(sent_messages) and "888" not in _last(sent_messages)
    _receive(client, "Mañana a las 10 am")
    chat = _chat(db_session)
    assert chat.status == "needs_musician" and chat.escalation_reason.startswith("Quiere que lo llames: Mañana a las 10 am · ")
    assert db_session.query(Notification).filter_by(type="assistant_escalation").count() == 1
    assert "callback_pending" not in chat.extracted_data


def test_precio_con_enlace_no_menciona_montos_y_sigue(client, db_session, ready, sent_messages):  # noqa: F811
    _path(client, price={"action": "link", "url": CATALOG, "message": "Aquí están mis precios:"})
    _receive(client)
    assert _last(sent_messages).startswith("¡Hola!") and _last(sent_messages).endswith(f"\n\nAquí están mis precios:\n👉 {CATALOG}")
    _receive(client, "Es un cumpleaños en Lima")
    assert "450" not in _last(sent_messages) and CATALOG not in _last(sent_messages)


def test_el_musico_cierra_la_reserva(client, db_session, ready, sent_messages):  # noqa: F811
    _path(client, booking={"action": "handoff"})
    _receive(client, FULL)
    chat = _chat(db_session)
    assert chat.status == "needs_musician" and chat.last_booking_link_id is None
    assert "/p/" not in _last(sent_messages)


def test_si_el_precio_lo_da_el_no_hay_enlace_de_pago(client, db_session, ready, sent_messages):  # noqa: F811
    _path(client, price={"action": "call"})
    _receive(client, FULL)
    assert _chat(db_session).last_booking_link_id is None and _chat(db_session).status == "needs_musician"


def test_rebaja_y_llamada_por_reglas(client, db_session, ready, sent_messages):  # noqa: F811
    _path(client, discount={"action": "handoff"}, call={"action": "call"})
    _receive(client, "¿Me puedes llamar?")
    assert "999 888 777" in _last(sent_messages)
    _receive(client, "¿Me haces un descuento?")
    assert _chat(db_session).escalation_reason == "Pide una rebaja"
    assert not _chat(db_session).extracted_data.get("requested_discount")


def test_inicio_una_sola_vez(client, db_session, ready, sent_messages):  # noqa: F811
    _path(client, start={"action": "link", "url": "https://ejemplo.pe/video", "message": "Mira nuestra presentación:"})
    _receive(client, "Hola")
    assert _last(sent_messages).endswith("Mira nuestra presentación:\n👉 https://ejemplo.pe/video")
    _receive(client, "¿Cuánto cobran?")
    assert "ejemplo.pe" not in _last(sent_messages)


def test_ia_no_ve_ni_dice_el_precio(client, db_session, ready, sent_messages, engine):  # noqa: F811
    _path(client, price={"action": "call"})
    seen = []

    def script(_system, steps):
        result = _result_of(steps, "quote")
        if result is None:
            return _calls(("quote", {}))
        seen.append(result)
        return _text("¡Con gusto! Cuesta S/ 450.00.")

    engine.use(script)
    _receive(client)
    assert "450" not in str(seen) and "No des ningún precio" in seen[0]["accion"]
    # El modelo igual inventó un precio: se descarta su texto y se envía lo que definió el músico.
    assert "450" not in _last(sent_messages) and "999 888 777" in _last(sent_messages)
    assert "450" not in engine.seen[-1]["system"]


def test_ia_cumple_el_camino_aunque_no_use_la_herramienta(client, db_session, ready, sent_messages, engine):  # noqa: F811
    _path(client, call={"action": "callback"})
    engine.use(lambda *_: _text("¡Claro que sí!"))
    _receive(client, "¿Me pueden llamar?")
    assert _last(sent_messages) == "¡Claro que sí!\n\n¿Qué día y a qué hora te podemos llamar?"
    engine.use(lambda *_: _text("Perfecto, el músico te llamará."))
    _receive(client, "Hoy a las 5")
    assert _chat(db_session).escalation_reason.startswith("Quiere que lo llames: Hoy a las 5")


def test_ia_casos_propios(client, db_session, ready, sent_messages, engine):  # noqa: F811
    _path(client, cases=[{"id": "x", "when": "El cliente es una empresa", "action": "link", "url": "https://ejemplo.pe/empresas"}])
    engine.use(lambda _s, steps: _text("Te cuento.") if _result_of(steps, "follow_path") else _calls(("follow_path", {"moment": "case_1"})))
    _receive(client, "Somos una empresa minera")
    assert "https://ejemplo.pe/empresas" in _last(sent_messages)
    assert "«El cliente es una empresa»" in engine.seen[0]["system"]


def test_ia_reserva_para_el_musico(client, db_session, ready, sent_messages, engine):  # noqa: F811
    _path(client, booking={"action": "handoff", "message": "Te escribo yo para cerrar."})
    result = {}

    def script(_system, steps):
        result["link"] = _result_of(steps, "create_booking_link")
        if result["link"] is None:
            return _calls(
                ("update_reservation", {"event_date": DAY.isoformat(), "start_time": "20:00", "event_type": "Boda", "location_address": "Av. A 1", "district": "Lima"}),
                ("create_booking_link", {}),
            )
        return _text("¡Listo!")

    engine.use(script)
    _receive(client, "Datos completos")
    assert "enlace" not in result["link"] and _chat(db_session).last_booking_link_id is None
    assert _chat(db_session).status == "needs_musician" and "Te escribo yo para cerrar." in _last(sent_messages)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("¿Me pueden llamar?", True),
        ("Llámame por favor", True),
        ("Quiero hablar con el músico", True),
        ("Me llamo Ana", False),
        ("¿Cómo se llama la canción?", False),
        ("Me llama la atención su show", False),
    ],
)
def test_reconoce_cuando_piden_una_llamada(text, expected):
    assert path.wants_call(text) is expected


def test_cada_herramienta_esta_declarada():
    assert {t["name"] for t in agent.TOOL_DECLARATIONS} == set(agent.TOOL_FUNCTIONS)
