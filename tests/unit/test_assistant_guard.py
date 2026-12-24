"""Validador de respuestas del modelo: montos, enlaces y fechas con día de la semana."""

from datetime import date

from app.services import assistant_guard as guard


TODAY = date(2026, 11, 16)  # lunes


def test_amounts_must_come_from_the_tools_or_the_musicians_prices():
    ok = guard.check_reply(
        "El show cuesta S/ 450.00 y la hora extra S/ 200.",
        tool_results=[{"total": 450.0}],
        configured_amounts=[200.0],
    )
    bad = guard.check_reply("Te lo dejo en S/ 199.00", tool_results=[{"total": 450.0}])

    assert ok == []
    assert bad == ["monto no respaldado por el sistema: S/ 199.00"]


def test_amount_formats_are_understood():
    assert guard.amounts_in("S/ 1,200.50 y S/450 y S/. 80,5") == [1200.5, 450.0, 80.5]


def test_links_must_be_generated_by_the_system():
    result = {"enlace": "https://chiv.app/pay/abc"}

    assert guard.check_reply("Paga aquí: https://chiv.app/pay/abc.", tool_results=[result]) == []
    assert guard.check_reply("Paga aquí: https://otro.example/x", tool_results=[result]) != []
    assert guard.check_reply("https://chiv.app/pay/abc/", tool_results=[], allowed_urls=["https://chiv.app/pay/abc"]) == []


def test_weekday_that_does_not_match_the_date_is_rejected():
    # 20 de noviembre de 2026 cae viernes
    assert guard.check_reply("Reservamos el viernes 20 de noviembre.", tool_results=[], today=TODAY) == []
    bad = guard.check_reply("Reservamos el sábado 20 de noviembre.", tool_results=[], today=TODAY)

    assert len(bad) == 1 and "sábado 20 de noviembre" in bad[0]


def test_weekday_check_uses_next_year_for_dates_already_past():
    # 5 de enero: ya pasó en 2026, el próximo es el de 2027 (martes)
    assert guard.check_reply("El martes 5 de enero.", tool_results=[], today=TODAY) == []
    assert guard.check_reply("El lunes 5 de enero.", tool_results=[], today=TODAY) != []


def test_dates_without_weekday_or_invalid_dates_are_not_flagged():
    assert guard.check_reply("El 20 de noviembre a las 8 pm. También el sábado 31 de febrero.", tool_results=[], today=TODAY) == []


def test_a_weekday_date_quoted_by_a_tool_can_be_repeated_when_clarifying():
    tool = {"problems": ["El cliente dijo «sábado 20 de noviembre», pero el 20 cae viernes."]}

    quoting = guard.check_reply("Me dices sábado 20 de noviembre, pero cae viernes. ¿Cuál prefieres?", tool_results=[tool], today=TODAY)
    inventing = guard.check_reply("Te esperamos el sábado 20 de noviembre.", tool_results=[], today=TODAY)

    assert quoting == [] and inventing != []


def test_reasoning_leak_is_rejected():
    leaked = (
        "Hoy es lunes 30 de noviembre de 2026.\n"
        "El cliente dice: \"que te parece este fin de semana\".\n"
        "Debo preguntarle qué día prefiere.\n"
        "¡Me parece genial! ¿Sería para este sábado 5 o domingo 6?"
    )
    problems = guard.check_reply(leaked, tool_results=[], today=date(2026, 11, 30))

    assert any("pensamiento interno" in p for p in problems)


def test_final_text_filters_thought_blocks():
    from app.services.assistant_agent import _final_text

    resp = {
        "steps": [
            {
                "type": "model_output",
                "content": [
                    {"type": "thought", "text": "Razonamiento interno que no debe salir"},
                    {"type": "text", "thought": True, "text": "Otro pensamiento interno"},
                    {"type": "text", "text": "¡Hola! ¿Para qué fecha deseas reservar?"},
                ],
            }
        ]
    }
    assert _final_text(resp) == "¡Hola! ¿Para qué fecha deseas reservar?"


def test_compute_end_time_uses_duration_hours():
    from datetime import time
    from app.services.assistant_agent import _compute_end_time

    assert _compute_end_time({"duration_hours": 3}, time(19, 0)) == time(22, 0)
    assert _compute_end_time({"duration_hours": 1.5}, time(20, 0)) == time(21, 30)
    assert _compute_end_time({}, time(19, 0)) == time(20, 0)


def test_profile_chunks_include_public_profile_slug_and_yape_policy():
    from types import SimpleNamespace
    from app.services.assistant_knowledge import policy_chunk, profile_chunks

    profile = SimpleNamespace(
        slug="mariachi-america-ayacucho",
        stage_name="Mariachi América Ayacucho",
        bio="Show en vivo",
        genres=["Mariachi"],
        repertoire=[],
        details={},
        profile_type="group",
        group_size="4-5",
        location_city="Ayacucho",
    )
    config = SimpleNamespace(packages=[], custom_instructions=None)

    chunks = profile_chunks(profile, config)
    assert any("mariachi-america-ayacucho" in c.content for c in chunks)
    assert "Yape" in policy_chunk().content


def test_amounts_written_without_the_symbol_are_also_checked():
    assert guard.amounts_in("Son 450 soles, o PEN 1,200.50, no 2 horas") == [450.0, 1200.5]
    assert guard.check_reply("Te lo dejo en 300 soles", tool_results=[{"total": 450.0}])
    assert guard.check_reply("Son 450 soles", tool_results=[{"total": 450.0}]) == []
