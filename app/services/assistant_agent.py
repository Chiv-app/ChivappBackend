"""Motor del asistente con memoria y herramientas (Gemini, Interactions API con function calling).

El modelo conversa con el cliente y, cuando necesita algo exacto, pide una herramienta que ejecuta el código:

- `update_reservation`: valida y guarda los datos de la reserva que dio el cliente.
- `quote`: cotiza con los paquetes, zonas y recargos del músico (el precio nunca lo decide el modelo).
- `check_availability`: revisa la agenda de Chivapp y Google Calendar.
- `search_knowledge`: busca en el contrato, la política de cancelación y el perfil (pgvector).
- `create_booking_link`: crea o actualiza el enlace de pago precargado.
- `handoff_to_musician`: deriva la conversación al músico y le avisa.

Memoria: se envían los últimos mensajes de la conversación más el estado de la reserva. El historial lo guardamos
y recortamos nosotros (`store=false`).

Cupo: el turno completo cuenta como una respuesta del músico; las vueltas adicionales solo cuentan en el tope
global diario. Si el cupo, la clave o el modelo fallan, `run_agent_turn` devuelve None y el motor por reglas
atiende el turno como siempre. Lo mismo si la respuesta no pasa la validación (`assistant_guard`).
"""

from __future__ import annotations

import contextvars
import json
import logging
import re
import time as _time
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from typing import Any

import httpx
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.booking_link import BookingLink
from app.services import assistant_guard
from app.services.assistant_knowledge import search_knowledge
from app.services.assistant_media import (
    MAX_ITEMS,
    already_sent,
    find_songs,
    profile_photos,
    profile_videos,
    public_profile_url,
)
from app.services import assistant_path as reply_path
from app.services.assistant_dates import closed_reason, dates_prompt, note_texts, special_date_for
from app.services.assistant_reservation import (
    clear_location_results,
    end_time_for,
    reconcile_changes,
)
from app.services.assistant_resume import CONTINUE_INPUT, PausedStretch, resume_instructions
from app.services.assistant_training import (
    escalation_reason,
    get_escalation_rules,
    register_pending_question,
    tone_prompt,
)
from app.services.assistant_usage import consume_ai_call, consume_extra_call

logger = logging.getLogger(__name__)

MAX_ROUNDS = 6
# Momento (time.monotonic) en que el turno actual debe terminar. Cada petición corre en su propio contexto.
_DEADLINE: contextvars.ContextVar[float | None] = contextvars.ContextVar("assistant_agent_deadline", default=None)
_MAX_CALL_SECONDS = 25.0
_MIN_CALL_SECONDS = 3.0
# Incluye lo que escribió el músico: con menos, tras una pausa larga se perdía de qué evento hablaban.
HISTORY_MESSAGES = 24
# Cuando el músico le devuelve el chat, lee más atrás.
RESUME_HISTORY_MESSAGES = 60
INTERACTIONS_URL = "https://generativelanguage.googleapis.com/v1beta/interactions"
# Aviso único al cliente cuando el chat pasa al músico (después de esto el asistente calla en WhatsApp).
HANDOFF_REPLY = "Ya le avisé al músico: te responderá por aquí en cuanto pueda."
_REQUIRED_FIELDS = ("event_date", "start_time", "event_type", "location_address")

TOOL_DECLARATIONS: list[dict[str, Any]] = [
    {
        "type": "function",
        "name": "update_reservation",
        "description": (
            "Guarda los datos de la reserva que el cliente acaba de dar (solo los que dijo en este mensaje) y los "
            "valida. Devuelve lo guardado, los problemas a aclarar con el cliente y lo que aún falta."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "event_date": {"type": "string", "description": "Fecha del evento en formato YYYY-MM-DD."},
                "weekday_mentioned": {
                    "type": "string",
                    "description": "Día de la semana que dijo el cliente junto a la fecha (lunes, martes, etc.), si lo dijo.",
                },
                "start_time": {"type": "string", "description": "Hora de inicio en formato 24 h HH:MM."},
                "duration_hours": {"type": "number", "description": "Duración en horas."},
                "event_type": {"type": "string", "description": "Tipo de evento: cumpleaños, boda, serenata, etc."},
                "location_address": {"type": "string", "description": "Calle y número o lugar exacto."},
                "district": {"type": "string", "description": "Distrito o ciudad del evento."},
                "members_count": {"type": "integer", "description": "Cantidad de integrantes que pide el cliente."},
                "guests_count": {"type": "integer", "description": "Cantidad de invitados del evento, si la dijo."},
                "client_fullname": {"type": "string"},
                "client_email": {"type": "string"},
            },
        },
    },
    {
        "type": "function",
        "name": "quote",
        "description": (
            "Calcula el precio con las reglas del músico usando los datos guardados. Es la única fuente de precios: "
            "nunca des un monto que no salga de aquí."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "wants_cheaper": {
                    "type": "boolean",
                    "description": "El cliente pide algo más económico: primero se ofrece el paquete más barato.",
                },
                "wants_discount": {"type": "boolean", "description": "El cliente pide expresamente un descuento."},
            },
        },
    },
    {
        "type": "function",
        "name": "check_availability",
        "description": "Revisa si el músico está libre en la fecha y hora guardadas. Requiere fecha y hora.",
        "parameters": {"type": "object", "properties": {}},
    },
    {
        "type": "function",
        "name": "search_knowledge",
        "description": (
            "Busca en el contrato del músico, la política de cancelación de Chivapp y su perfil. Úsala para pagos, "
            "cancelaciones, qué incluye el show, repertorio, equipo y llegada. No inventes nada fuera de lo que devuelva."
        ),
        "parameters": {
            "type": "object",
            "properties": {"query": {"type": "string", "description": "La pregunta del cliente, con sus palabras."}},
            "required": ["query"],
        },
    },
    {
        "type": "function",
        "name": "create_booking_link",
        "description": (
            "Crea (o actualiza) el enlace de pago con todos los datos precargados. Solo funciona si hay fecha, hora, "
            "tipo de evento, dirección y distrito, y el músico está libre. Incluye el enlace tal cual en tu respuesta."
        ),
        "parameters": {"type": "object", "properties": {}},
    },
    {
        "type": "function",
        "name": "ask_musician",
        "description": (
            "Anota una duda del cliente que no pudiste responder con `search_knowledge` (algo que el músico debe "
            "contestar una vez para que el asistente lo aprenda). Después dile al cliente que el músico se lo confirmará."
        ),
        "parameters": {
            "type": "object",
            "properties": {"question": {"type": "string", "description": "La duda del cliente, en una frase."}},
            "required": ["question"],
        },
    },
    {
        "type": "function",
        "name": "handoff_to_musician",
        "description": (
            "Deriva la conversación al músico y le avisa. Úsala cuando el evento sea fuera de cobertura, la fecha sea "
            "especial para él, el cliente pida algo que no sabes o el cliente quiera hablar con una persona."
        ),
        "parameters": {
            "type": "object",
            "properties": {"reason": {"type": "string", "description": "Motivo corto para el músico."}},
            "required": ["reason"],
        },
    },
    {
        "type": "function",
        "name": "reset_reservation",
        "description": (
            "Limpia los datos de la reserva anterior y desvincula el enlace previo cuando el mismo cliente indica que "
            "quiere cotizar un evento NUEVO o distinto (no modificar el anterior)."
        ),
        "parameters": {"type": "object", "properties": {}},
    },
    {
        "type": "function",
        "name": "check_booking_status",
        "description": (
            "Consulta el estado real del enlace de reserva o del pago del cliente (si ya pagó, si está activo o si venció). "
            "Úsala cuando el cliente pregunte si ya se confirmó su pago o el estado de su reserva."
        ),
        "parameters": {"type": "object", "properties": {}},
    },
    {
        "type": "function",
        "name": "send_portfolio_photos",
        "description": (
            "Envía hasta 3 fotos reales de la galería del músico directamente por WhatsApp. Úsala siempre que el cliente "
            "pida fotos, imágenes o ver cómo lucen en sus presentaciones."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "limit": {
                    "type": "integer",
                    "description": "Cantidad de fotos a enviar (1 a 3, por defecto 2).",
                }
            },
        },
    },
    {
        "type": "function",
        "name": "send_videos",
        "description": (
            "Envía videos reales del músico por WhatsApp. Úsala cuando el cliente pida videos o quiera ver u oír cómo "
            "tocan. Si pide más, llámala otra vez: no repite los que ya recibió."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "limit": {"type": "integer", "description": "Cantidad de videos a enviar (1 a 3, por defecto 1)."}
            },
        },
    },
    {
        "type": "function",
        "name": "find_song",
        "description": (
            "Busca una canción en el repertorio del músico y, si tiene video, lo envía. Úsala cuando el cliente pregunte "
            "si tocan una canción o quiera escucharla."
        ),
        "parameters": {
            "type": "object",
            "properties": {"title": {"type": "string", "description": "Título de la canción, sin el artista."}},
            "required": ["title"],
        },
    },
    {
        "type": "function",
        "name": "follow_path",
        "description": (
            "Aplica lo que el músico definió para un momento o caso de la conversación. Úsala solo cuando el camino del "
            "músico te lo indique."
        ),
        "parameters": {
            "type": "object",
            "properties": {"moment": {"type": "string", "description": "«call» o el caso, por ejemplo «case_1»."}},
            "required": ["moment"],
        },
    },
    {
        "type": "function",
        "name": "request_callback",
        "description": "Avisa al músico cuándo debe llamar al cliente. Úsala cuando el cliente diga el día o la hora para la llamada.",
        "parameters": {
            "type": "object",
            "properties": {
                "when": {"type": "string", "description": "Cuándo llamarlo, con sus palabras, y el número si dio otro."}
            },
            "required": ["when"],
        },
    },
]


@dataclass
class AgentTurn:
    """Contexto de un turno: lo que las herramientas leen y modifican."""

    db: Session
    user: Any
    profile: Any
    config: Any
    conversation: Any
    channel_type: str
    state: dict[str, Any]
    user_message: str = ""
    tool_results: list[Any] = field(default_factory=list)
    tools_used: list[str] = field(default_factory=list)
    knowledge_used: list[dict[str, Any]] = field(default_factory=list)
    booking_link: Any = None
    booking_link_url: str | None = None
    quote_result: dict[str, Any] | None = None
    handed_off: bool = False
    discount_counted: bool = False
    escalation: str | None = None  # motivo por el que las reglas del músico piden derivar
    resume: Any = None  # `PausedStretch` si el músico le devolvió el chat y pidió retomarlo
    calendar_unverified: bool = False  # no se pudo leer su Google Calendar: no se confirma ninguna fecha
    whatsapp_actions: dict[str, Any] = field(default_factory=dict)
    path_texts: list[str] = field(default_factory=list)  # lo que el músico escribió para este momento, tal cual
    path_ran: dict[str, dict[str, Any]] = field(default_factory=dict)


# --- Herramientas ---


def _missing(turn: AgentTurn) -> list[str]:
    from app.services.musician_assistant import _has_district

    names = {
        "event_date": "fecha del evento",
        "start_time": "hora de inicio",
        "event_type": "tipo de evento",
        "location_address": "dirección exacta",
    }
    missing = [names[f] for f in _REQUIRED_FIELDS if not turn.state.get(f)]
    if turn.state.get("location_address") and not _has_district(turn.state, turn.profile, turn.config):
        missing.append("distrito o ciudad")
    return missing


def _parse_date(value: Any) -> date | None:
    try:
        return date.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None


def _parse_time(value: Any) -> time | None:
    try:
        parts = [int(x) for x in str(value).split(":")[:2]]
        return time(parts[0], parts[1] if len(parts) > 1 else 0)
    except (TypeError, ValueError, IndexError):
        return None


def tool_update_reservation(turn: AgentTurn, args: dict[str, Any]) -> dict[str, Any]:
    from app.services.musician_assistant import (
        _MONTH_NAMES,
        _WEEKDAY_MAP,
        _WEEKDAY_NAMES,
        _human_date,
        get_lima_now,
    )

    problems: list[str] = []
    state = turn.state
    before = dict(state)
    provided: dict[str, Any] = {}

    raw_date = args.get("event_date")
    if raw_date:
        parsed = _parse_date(raw_date)
        weekday = str(args.get("weekday_mentioned") or "").strip().lower()
        today = get_lima_now().date()
        if parsed is None:
            problems.append("La fecha no tiene un formato válido; pídele la fecha completa.")
        elif parsed < today:
            problems.append(f"El {_human_date(parsed.isoformat())} ya pasó; pídele una fecha futura.")
        elif weekday and weekday in _WEEKDAY_MAP and parsed.weekday() != _WEEKDAY_MAP[weekday]:
            delta = (_WEEKDAY_MAP[weekday] - parsed.weekday()) % 7
            if delta > 3:
                delta -= 7
            other = parsed + timedelta(days=delta)
            problems.append(
                f"El cliente dijo «{weekday} {parsed.day} de {_MONTH_NAMES[parsed.month - 1]}», pero el {parsed.day} cae "
                f"{_WEEKDAY_NAMES[parsed.weekday()]}. No guardé la fecha: pregúntale si se refiere al "
                f"{_human_date(parsed.isoformat())} o al {_human_date(other.isoformat())}."
            )
            state.pop("event_date", None)
        else:
            state["event_date"] = parsed.isoformat()
            state.pop("date_conflict", None)

    if args.get("start_time"):
        parsed_time = _parse_time(args["start_time"])
        if parsed_time is None:
            problems.append("La hora no tiene un formato válido; pídele la hora de inicio.")
        else:
            state["start_time"] = parsed_time.strftime("%H:%M")
            provided["start_time"] = state["start_time"]

    if args.get("duration_hours") is not None:
        try:
            hours = float(args["duration_hours"])
            if 0.5 <= hours <= 12:
                state["duration_hours"] = hours
                provided["duration_hours"] = hours
            else:
                problems.append("La duración debe estar entre 0,5 y 12 horas.")
        except (TypeError, ValueError):
            problems.append("La duración no es un número válido.")

    if args.get("members_count") is not None:
        try:
            members = int(args["members_count"])
            if 1 <= members <= 60:
                state["members_count"] = members
        except (TypeError, ValueError):
            pass

    if args.get("guests_count") is not None:
        try:
            guests = int(args["guests_count"])
            if 1 <= guests <= 100000:
                state["guests_count"] = guests
        except (TypeError, ValueError):
            pass

    for key_arg, key_state, limit in (
        ("event_type", "event_type", 120),
        ("location_address", "location_address", 300),
        ("district", "location_city", 120),
        ("client_fullname", "client_fullname", 120),
        ("client_email", "client_email", 160),
    ):
        value = str(args.get(key_arg) or "").strip()
        if value:
            state[key_state] = value[:limit]
            provided[key_state] = state[key_state]

    # Una dirección o un horario nuevos no conservan coordenadas, recargo ni hora de fin de los anteriores.
    reconcile_changes(before, state, provided)

    if state.get("event_date") and state.get("start_time"):
        # La fecha o la hora cambiaron: la disponibilidad anterior ya no vale.
        state.pop("availability_ok", None)

    result: dict[str, Any] = {
        "saved": {k: state.get(k) for k in (*_REQUIRED_FIELDS, "location_city", "members_count", "duration_hours", "client_fullname") if state.get(k)},
        "problems": problems,
        "missing": _missing(turn),
    }
    # Reglas del músico: algunos eventos (muy grandes, en fechas especiales) los atiende él personalmente.
    turn.escalation = escalation_reason(
        get_escalation_rules(turn.config),
        guests_count=state.get("guests_count"),
        event_date=_parse_date(state.get("event_date")),
        config=turn.config,
    )
    special = special_date_for(turn.config, _parse_date(state.get("event_date")))
    if special:
        result["fecha_especial"] = {"nombre": special["name"], "nota": special["note"] or None}
    if special and special["action"] == "closed":
        turn.escalation = None
        result["accion"] = "El músico no atiende ese día: díselo y ofrécele otra fecha. No lo derives ni cotices."
    if turn.escalation:
        result["accion"] = f"{turn.escalation}. El músico atiende este evento personalmente: llama a handoff_to_musician."
    return result


def _escalate(turn: AgentTurn, reason: str) -> None:
    from app.services.musician_assistant import escalate_to_musician

    escalate_to_musician(
        turn.db,
        user=turn.user,
        conversation=turn.conversation,
        reason=reason,
        message=f"Un cliente ({turn.conversation.client_name or turn.conversation.client_phone or 'Chat'}): {reason}",
    )
    turn.handed_off = True


def _follow_path(turn: AgentTurn, key: str, *, asked_now: bool = False) -> dict[str, Any] | None:
    """Aplica una sola vez por turno lo que el músico definió para ese momento. None = sigue lo automático."""
    from app.services.musician_assistant import get_lima_now

    if key in turn.path_ran:
        return turn.path_ran[key]
    outcome = reply_path.run_step(
        turn.config, turn.conversation, turn.state, key, now=get_lima_now(), asked_now=asked_now and turn.resume is None
    )
    if outcome is None:
        return None
    if outcome.text and outcome.text not in turn.path_texts:
        turn.path_texts.append(outcome.text)
    if outcome.handoff and not turn.handed_off:
        _escalate(turn, outcome.handoff)
    turn.path_ran[key] = {"camino_del_musico": key, "accion": reply_path.instruction(outcome, key)}
    return turn.path_ran[key]


def tool_follow_path(turn: AgentTurn, args: dict[str, Any]) -> dict[str, Any]:
    key = str(args.get("moment") or "").strip()
    if key != "call" and not key.startswith("case_"):
        return {"error": "Ese momento no existe."}
    return _follow_path(turn, key, asked_now=key == "call") or {"error": "El músico no definió nada para ese momento."}


def tool_request_callback(turn: AgentTurn, args: dict[str, Any]) -> dict[str, Any]:
    when = str(args.get("when") or "").strip()
    if not when:
        return {"error": "Falta cuándo llamarlo: pregúntaselo."}
    turn.state.pop("callback_pending", None)
    _escalate(turn, reply_path.callback_reason(turn.conversation, when))
    return {"ok": True, "aviso": "Ya se le avisó al músico: dile al cliente que lo llamará en ese momento."}


def tool_quote(turn: AgentTurn, args: dict[str, Any]) -> dict[str, Any]:
    """El precio, o lo que el músico definió para cuando pidan el precio o una rebaja."""
    if args.get("wants_discount") and reply_path.step_action(turn.config, "discount") != "auto":
        return _follow_path(turn, "discount", asked_now=True) or {}
    if not reply_path.hides_price(turn.config):
        return _calculate_quote(turn, args)
    # Se calcula solo para saber si está fuera de sus zonas: el monto no llega al modelo.
    if _calculate_quote(turn, {}).get("accion"):
        return {"fuera_de_cobertura": True, "accion": "El evento está fuera de las zonas del músico: llama a handoff_to_musician."}
    return _follow_path(turn, "price", asked_now=reply_path.asks_price(turn.user_message)) or {}


def _calculate_quote(turn: AgentTurn, args: dict[str, Any]) -> dict[str, Any]:
    from app.services.musician_assistant import (
        calculate_smart_quote,
        cheaper_option,
        compute_driving_route_google,
        geocode_address_google,
    )

    state = turn.state
    has_rings = bool(
        list(getattr(turn.config, "coverage_rings", None) or [])
        or list(getattr(turn.profile, "coverage_rings", None) or [])
    )
    if (
        has_rings
        and (state.get("event_lat") is None or state.get("event_lng") is None)
        and (state.get("location_address") or state.get("location_city"))
    ):
        addr_query = ", ".join(
            p
            for p in (
                str(state.get("location_address") or "").strip(),
                str(state.get("location_city") or "").strip(),
            )
            if p
        )
        geo = geocode_address_google(addr_query)
        if geo is not None:
            state["event_lat"], state["event_lng"] = geo
            state["coords_source"] = "geocode"

    c_lat = (
        turn.config.coverage_center_lat
        if getattr(turn.config, "coverage_center_lat", None) is not None
        else getattr(turn.profile, "coverage_center_lat", None)
    )
    c_lng = (
        turn.config.coverage_center_lng
        if getattr(turn.config, "coverage_center_lng", None) is not None
        else getattr(turn.profile, "coverage_center_lng", None)
    )
    if (
        c_lat is not None
        and c_lng is not None
        and state.get("event_lat") is not None
        and state.get("event_lng") is not None
    ):
        route_key = f"{float(c_lat):.4f},{float(c_lng):.4f}->{float(state['event_lat']):.4f},{float(state['event_lng']):.4f}"
        if state.get("route_coords_key") != route_key:
            route = compute_driving_route_google(
                float(c_lat),
                float(c_lng),
                float(state["event_lat"]),
                float(state["event_lng"]),
            )
            state["route_coords_key"] = route_key
            state.pop("driving_distance_km", None)
            state.pop("driving_duration_minutes", None)
            if route is not None:
                state["driving_distance_km"], state["driving_duration_minutes"] = route
    note: str | None = None
    asks_discount = bool(args.get("wants_discount"))
    if args.get("wants_cheaper"):
        option = cheaper_option(
            turn.profile, turn.config, members_count=state.get("members_count"), duration_hours=state.get("duration_hours")
        )
        if option:
            state["members_count"] = option["members_count"]
            note = f"Se ofrece un paquete más económico: {option['package_name']}."
        elif float(turn.config.max_discount_amount or 0) > 0 or float(turn.config.max_discount_percent or 0) > 0:
            if reply_path.step_action(turn.config, "discount") != "auto":
                return _follow_path(turn, "discount", asked_now=True) or {}
            asks_discount = True
            note = "No hay un paquete más económico."
        else:
            note = "No hay un paquete más económico ni descuentos: este es el mejor precio."
    if asks_discount and not turn.discount_counted:
        # Una sola ronda por mensaje del cliente, aunque el modelo cotice varias veces.
        turn.discount_counted = True
        state["requested_discount"] = True
        state["discount_round"] = int(state.get("discount_round") or 0) + 1

    ev_date = _parse_date(state.get("event_date"))
    start = _parse_time(state.get("start_time"))
    quote = calculate_smart_quote(
        turn.profile,
        turn.config,
        members_count=state.get("members_count"),
        duration_hours=state.get("duration_hours"),
        zone_or_city=state.get("location_city"),
        address=state.get("location_address"),
        event_lat=state.get("event_lat"),
        event_lng=state.get("event_lng"),
        driving_distance_km=state.get("driving_distance_km"),
        driving_duration_minutes=state.get("driving_duration_minutes"),
        start_time=start,
        event_date=ev_date,
        requested_discount=bool(state.get("requested_discount")),
        discount_round=int(state.get("discount_round") or 0),
    )
    state["calculated_price"] = quote["final_price"]
    state["quote_summary"] = quote["summary"]
    turn.quote_result = quote
    result: dict[str, Any] = {
        "total": quote["final_price"],
        "paquete": quote["package_name"],
        "resumen": quote["summary"],
        "fuera_de_cobertura": bool(quote.get("out_of_coverage")),
        "descuento_aplicado": quote.get("discount_applied") or 0,
    }
    if quote.get("driving_duration_minutes"):
        result["tiempo_viaje_min"] = quote["driving_duration_minutes"]
        result["distancia_carretera_km"] = quote["driving_distance_km"]
    if quote.get("negotiation_note"):
        note = f"{note} {quote['negotiation_note']}".strip() if note else quote["negotiation_note"]
    if note:
        result["nota"] = note
    if quote.get("out_of_coverage") and not _handoff_already_seen(turn, _out_of_coverage_reason()):
        result["accion"] = "El evento está fuera de las zonas del músico: llama a handoff_to_musician."
    return result


def _out_of_coverage_reason() -> str:
    from app.services.musician_assistant import OUT_OF_COVERAGE_REASON

    return OUT_OF_COVERAGE_REASON


def _handoff_already_seen(turn: AgentTurn, reason: str) -> bool:
    """El músico ya vio esta derivación y reactivó la IA, y el cliente no cambió los datos del evento en este turno."""
    return turn.state.get("escalation_seen") == reason[:255] and "update_reservation" not in turn.tools_used


def _compute_end_time(state: dict[str, Any], start: time | None, default_hours: float = 1.0) -> time | None:
    return _parse_time(state.get("end_time")) or end_time_for(start, state.get("duration_hours") or default_hours)


def _event_end(turn: AgentTurn, start: time | None) -> time | None:
    """Hora de fin del evento: la que dijo el cliente, la de su duración o la del paquete que se le cotiza."""
    from app.services.musician_assistant import calculate_smart_quote

    package = calculate_smart_quote(turn.profile, turn.config, members_count=turn.state.get("members_count"))
    return _compute_end_time(turn.state, start, package["duration_hours"])


def tool_check_availability(turn: AgentTurn, _args: dict[str, Any]) -> dict[str, Any]:
    from app.services.musician_assistant import CALENDAR_UNVERIFIED, check_profile_availability_summary

    ev_date = _parse_date(turn.state.get("event_date"))
    start = _parse_time(turn.state.get("start_time"))
    if not ev_date or not start:
        return {"error": "Faltan la fecha y la hora para revisar la agenda.", "missing": _missing(turn)}
    end = _event_end(turn, start)
    ok, reason = check_profile_availability_summary(turn.db, turn.profile, ev_date, start, end, turn.config)
    if reason == CALENDAR_UNVERIFIED:
        return _calendar_unverified(turn)
    turn.state["availability_ok"] = bool(ok)
    if not ok:
        own = _own_booking(turn, ev_date, start, end)
        if own:
            return own
    return {"disponible": bool(ok), "detalle": reason}


def _calendar_unverified(turn: AgentTurn) -> dict[str, Any]:
    turn.calendar_unverified = True
    turn.state.pop("availability_ok", None)
    return {
        "error": "No se pudo revisar la agenda del músico.",
        "accion": "No confirmes ni niegues la disponibilidad: llama a handoff_to_musician.",
    }


def musician_offer(conversation: Any, limit: int = HISTORY_MESSAGES) -> list[float]:
    """Montos que el músico escribió al cliente después del último enlace: pudo acordar otro precio con él."""
    amounts: list[float] = []
    for message in (conversation.messages or [])[-limit:]:
        if not isinstance(message, dict):
            continue
        if message.get("booking_link_token"):
            amounts = []
        elif message.get("sender") == "musician":
            amounts += assistant_guard.musician_amounts(str(message.get("text") or ""))
    return amounts


def _own_booking(turn: AgentTurn, ev_date: date, start: time, end: time | None) -> dict[str, Any] | None:
    """Respuesta de herramienta cuando la hora está ocupada por la reserva ya pagada de este mismo cliente."""
    from app.services.musician_assistant import client_own_booking, own_booking_message

    booking = client_own_booking(
        turn.db, profile=turn.profile, conversation=turn.conversation, event_date=ev_date, start_time=start, end_time=end
    )
    if booking is None:
        return None
    return {
        "reserva_propia": True,
        "aviso": "Esa hora está ocupada por la reserva que este cliente ya pagó. No le digas que no está disponible ni "
        "le crees otro enlace.",
        "detalle": own_booking_message(booking),
    }


def tool_search_knowledge(turn: AgentTurn, args: dict[str, Any]) -> dict[str, Any]:
    query = str(args.get("query") or "").strip()
    found, mode = search_knowledge(turn.db, turn.profile, turn.config, query, k=5)
    turn.knowledge_used.extend({"source": f["source"], "ref": f["ref"], "score": f["score"]} for f in found)
    if mode == "vacio":
        return {"fragmentos": [], "aviso": "No encontré nada sobre eso en el contrato ni en el perfil. No lo inventes."}
    return {"fragmentos": [{"origen": f["source"], "texto": f["content"]} for f in found]}


def tool_create_booking_link(turn: AgentTurn, _args: dict[str, Any]) -> dict[str, Any]:
    from app.services.musician_assistant import (
        CALENDAR_UNVERIFIED,
        _create_or_update_prefilled_booking_link,
        check_profile_availability_summary,
    )

    if turn.handed_off:
        return {"error": "La conversación ya pasó al músico: él enviará el enlace."}

    missing = _missing(turn)
    if missing:
        return {"error": "Todavía faltan datos para crear el enlace.", "missing": missing}
    if turn.escalation:
        return {"error": f"{turn.escalation}: lo atiende el músico; usa handoff_to_musician."}
    if escalation_reason(
        get_escalation_rules(turn.config),
        guests_count=turn.state.get("guests_count"),
        event_date=_parse_date(turn.state.get("event_date")),
        config=turn.config,
    ) and not closed_reason(turn.config, _parse_date(turn.state.get("event_date"))):
        # Aunque el músico haya reactivado la IA, el precio de este evento lo acuerda él.
        return {"error": "Este evento lo atiende el músico: no crees el enlace. Dile al cliente que él se lo enviará."}
    if turn.quote_result is None or turn.quote_result.get("out_of_coverage"):
        quote_result = _calculate_quote(turn, {})
        if quote_result.get("fuera_de_cobertura"):
            return {"error": "El evento está fuera de cobertura: usa handoff_to_musician."}
    ev_date = _parse_date(turn.state.get("event_date"))
    start = _parse_time(turn.state.get("start_time"))
    end = _event_end(turn, start)
    ok, reason = check_profile_availability_summary(turn.db, turn.profile, ev_date, start, end, turn.config)
    if reason == CALENDAR_UNVERIFIED:
        return _calendar_unverified(turn)
    turn.state["availability_ok"] = bool(ok)
    if not ok:
        own = _own_booking(turn, ev_date, start, end)
        if own:
            return own
        return {"error": f"El músico no está libre en ese horario: {reason}"}
    path = _follow_path(turn, "booking", asked_now="update_reservation" in turn.tools_used)
    if path is not None:
        return path
    # El precio del enlace siempre sale de una cotización con los datos actuales.
    quote_result = _calculate_quote(turn, {})
    offered = musician_offer(turn.conversation, _history_limit(turn))
    if offered and round(float(turn.quote_result["final_price"]), 2) not in offered:
        return {
            "error": "El músico le escribió al cliente otro precio: no crees el enlace ni confirmes un monto. "
            "Usa handoff_to_musician para que él lo envíe."
        }
    link = _create_or_update_prefilled_booking_link(
        turn.db,
        profile=turn.profile,
        conversation=turn.conversation,
        extracted=turn.state,
        quote=turn.quote_result,
        source="assistant_whatsapp" if turn.channel_type == "whatsapp" else "assistant_simulator",
    )
    frontend_base = (getattr(settings, "FRONTEND_URL", None) or "https://chiv.app").rstrip("/")
    turn.booking_link = link
    turn.booking_link_url = f"{frontend_base}/p/{link.token}"
    turn.conversation.status = "link_sent"
    return {
        "enlace": turn.booking_link_url,
        "total": quote_result["total"],
        "resumen": quote_result["resumen"],
        "vence_en_horas": 24,
    }


def tool_ask_musician(turn: AgentTurn, args: dict[str, Any]) -> dict[str, Any]:
    if not get_escalation_rules(turn.config).get("unknown_question_on"):
        return {"aviso": "El músico no quiere que le anotes dudas: dile con amabilidad que no tienes ese dato."}
    question = str(args.get("question") or "").strip()
    if not question:
        return {"error": "Falta la duda del cliente."}
    pending = register_pending_question(
        turn.db, turn.profile, turn.conversation, question, turn.user_message, notify=turn.user
    )
    return {"ok": True, "aviso": "Anoté la duda para el músico. Dile al cliente que él se lo confirmará por aquí.", "veces": pending.asked_count}


def tool_handoff(turn: AgentTurn, args: dict[str, Any]) -> dict[str, Any]:
    if turn.path_ran and not turn.handed_off and not turn.escalation and not (turn.quote_result or {}).get("out_of_coverage"):
        return {"error": "El músico ya definió qué hacer aquí: sigue esa indicación, sin derivar."}
    if not turn.escalation and reply_path.wants_call(turn.user_message):
        path = _follow_path(turn, "call", asked_now=True)
        if path is not None:
            return path
    _escalate(turn, str(args.get("reason") or "El asistente necesita tu ayuda.").strip()[:255])
    return {"ok": True, "aviso": "Ya se le avisó al músico; dile al cliente que le responderá por aquí."}


def tool_reset_reservation(turn: AgentTurn, _args: dict[str, Any]) -> dict[str, Any]:
    clear_location_results(turn.state)
    for key in (
        "event_date",
        "start_time",
        "end_time",
        "duration_hours",
        "event_type",
        "location_address",
        "location_city",
        "members_count",
        "guests_count",
        "availability_ok",
        "calculated_price",
        "quote_summary",
        "requested_discount",
        "discount_round",
        "date_conflict",
        "escalation_seen",
        "callback_pending",
    ):
        turn.state.pop(key, None)
    turn.state["path_done"] = [k for k in turn.state.get("path_done") or [] if k == "start"]
    turn.conversation.last_booking_link_id = None
    turn.booking_link = None
    turn.booking_link_url = None
    turn.quote_result = None
    return {
        "ok": True,
        "aviso": "Reserva anterior limpiada. Pide al cliente la fecha, hora, tipo de evento y dirección del nuevo show.",
    }


def tool_check_booking_status(turn: AgentTurn, _args: dict[str, Any]) -> dict[str, Any]:
    from app.models.booking import Booking, BookingStatus
    from app.models.booking_link import BookingLinkStatus

    link_id = getattr(turn.conversation, "last_booking_link_id", None)
    if not link_id:
        return {"tiene_enlace": False, "estado": "sin_enlace", "detalle": "Aún no se generó un enlace de reserva en este chat."}
    link = turn.db.get(BookingLink, link_id)
    if link is None:
        return {"tiene_enlace": False, "estado": "sin_enlace", "detalle": "No se encontró el enlace anterior."}
    frontend_base = (getattr(settings, "FRONTEND_URL", None) or "https://chiv.app").rstrip("/")
    url = f"{frontend_base}/p/{link.token}"
    if link.status == BookingLinkStatus.completed and link.booking_id:
        booking = turn.db.get(Booking, link.booking_id)
        booking_status = booking.status.value if booking and hasattr(booking.status, "value") else str(getattr(booking, "status", "confirmada"))
        if booking is not None and booking.status == BookingStatus.cancelled:
            return {
                "tiene_enlace": True,
                "estado": "reserva_cancelada",
                "estado_reserva": booking_status,
                "detalle": "Esa reserva fue cancelada. El detalle y el reembolso, si corresponde, están en su reserva en Chivapp.",
            }
        return {
            "tiene_enlace": True,
            "estado": "pagado_y_confirmado",
            "estado_reserva": booking_status,
            "fecha": booking.event_date.isoformat() if booking else (link.event_date.isoformat() if link.event_date else None),
            "detalle": "El cliente ya completó el pago y la reserva quedó registrada en Chivapp.",
        }
    now = datetime.utcnow()
    is_expired = link.status == BookingLinkStatus.expired or (link.expires_at is not None and link.expires_at < now)
    if is_expired:
        return {
            "tiene_enlace": True,
            "estado": "expirado",
            "detalle": "El enlace anterior venció; podemos generar uno nuevo si confirmas fecha y horario.",
        }
    return {
        "tiene_enlace": True,
        "estado": "pendiente_de_pago",
        "enlace": url,
        "detalle": "El enlace sigue activo y pendiente de firma/pago para asegurar la fecha.",
    }


def _attach(turn: AgentTurn, kind: str, items: list[tuple[str, str | None]]) -> list[str]:
    """Deja listos los que el cliente aún no recibió (máx. 3 por tipo) y devuelve cuáles son."""
    attached = turn.whatsapp_actions.setdefault("attachments", [])
    skip = already_sent(turn.conversation) | {a["url"] for a in attached}
    room = MAX_ITEMS - sum(a["type"] == kind for a in attached)
    fresh = [(url, title) for url, title in items if url not in skip][: max(0, room)]
    attached += [{"type": kind, "url": url, "title": title} for url, title in fresh]
    return [url for url, _ in fresh]


def _limit(args: dict[str, Any], default: int) -> int:
    try:
        return max(1, min(MAX_ITEMS, int(args.get("limit") or default)))
    except (TypeError, ValueError):
        return default


def _send_from_profile(turn: AgentTurn, kind: str, urls: list[str], args: dict[str, Any], name: str) -> dict[str, Any]:
    profile_url = public_profile_url(turn.profile)
    if not urls:
        return {"ok": False, "enviados": 0, "perfil": profile_url, "aviso": f"El músico aún no cargó {name}. No digas que las envías."}
    sent = already_sent(turn.conversation)
    pending = [u for u in urls if u not in sent][: _limit(args, 2 if kind == "image" else 1)]
    title = None if kind == "image" else f"Video de {getattr(turn.profile, 'stage_name', None) or 'la agrupación'}"
    fresh = _attach(turn, kind, [(u, title) for u in pending])
    if not fresh:
        return {
            "ok": False,
            "enviados": 0,
            "perfil": profile_url,
            "aviso": f"El cliente ya recibió en este chat todo lo que hay de {name}: díselo y compártele el perfil.",
        }
    return {
        "ok": True,
        "enviados": len(fresh),
        "perfil": profile_url,
        "aviso": f"El sistema envía {len(fresh)} de {name} junto con tu respuesta. No escribas sus enlaces.",
    }


def tool_send_portfolio_photos(turn: AgentTurn, args: dict[str, Any]) -> dict[str, Any]:
    return _send_from_profile(turn, "image", profile_photos(turn.db, turn.profile), args, "fotos")


def tool_send_videos(turn: AgentTurn, args: dict[str, Any]) -> dict[str, Any]:
    return _send_from_profile(turn, "video", profile_videos(turn.db, turn.profile), args, "videos")


def tool_find_song(turn: AgentTurn, args: dict[str, Any]) -> dict[str, Any]:
    found = find_songs(turn.profile, str(args.get("title") or ""))
    if not found:
        return {
            "encontradas": [],
            "aviso": "No figura en el repertorio guardado, que puede no estar completo: no digas que la tocan ni que no. "
            "Llama a `ask_musician`.",
        }
    sent = already_sent(turn.conversation)
    fresh = _attach(turn, "video", [(str(s["url"]), s["title"]) for s in found if s["url"]])
    return {
        "encontradas": [
            {"titulo": s["title"], "video": "se envía ahora" if s["url"] in fresh else "ya lo recibió" if s["url"] in sent else "no tiene"}
            for s in found
        ],
        "aviso": "Sí está en su repertorio."
        + (" El sistema envía el video junto con tu respuesta: no escribas su enlace." if fresh else ""),
    }


TOOL_FUNCTIONS = {
    "update_reservation": tool_update_reservation,
    "quote": tool_quote,
    "check_availability": tool_check_availability,
    "search_knowledge": tool_search_knowledge,
    "ask_musician": tool_ask_musician,
    "create_booking_link": tool_create_booking_link,
    "handoff_to_musician": tool_handoff,
    "reset_reservation": tool_reset_reservation,
    "check_booking_status": tool_check_booking_status,
    "send_portfolio_photos": tool_send_portfolio_photos,
    "send_videos": tool_send_videos,
    "find_song": tool_find_song,
    "follow_path": tool_follow_path,
    "request_callback": tool_request_callback,
}


def execute_tool(turn: AgentTurn, name: str, args: dict[str, Any]) -> dict[str, Any]:
    function = TOOL_FUNCTIONS.get(name)
    if function is None:
        return {"error": f"Herramienta desconocida: {name}"}
    try:
        result = function(turn, args if isinstance(args, dict) else {})
    except Exception as exc:  # una herramienta que falla no debe tumbar el turno
        logger.exception("Falló la herramienta %s del asistente", name)
        result = {"error": f"No se pudo ejecutar {name}: {type(exc).__name__}"}
    turn.tools_used.append(name)
    turn.tool_results.append(result)
    return result


# --- Mensaje del sistema e historial ---


def _history_limit(turn: AgentTurn) -> int:
    return RESUME_HISTORY_MESSAGES if turn.resume else HISTORY_MESSAGES


def build_system_prompt(turn: AgentTurn) -> str:
    from app.services.musician_assistant import _WEEKDAY_NAMES, _human_date, get_lima_now

    profile, config = turn.profile, turn.config
    today = get_lima_now().date()
    packages = "; ".join(
        f"{p.get('name')} ({p.get('members_count')} integrantes, {p.get('duration_hours')} h)"
        for p in (config.packages or [])
        if isinstance(p, dict) and p.get("name")
    )
    from_musician = [
        str(m.get("text") or "").strip()[:300]
        for m in (turn.conversation.messages or [])[-_history_limit(turn):]
        if isinstance(m, dict) and m.get("sender") == "musician" and str(m.get("text") or "").strip()
    ]
    musician_line = (
        "Lo que el músico ya le escribió personalmente a este cliente (respétalo y no lo contradigas; si acordó otro "
        f"precio, usa handoff_to_musician): {' | '.join(f'«{t}»' for t in from_musician[-10:])}\n"
        if from_musician
        else ""
    )
    hidden = {"quote_summary", "path_done", "callback_pending"}
    if reply_path.hides_price(config):
        hidden.add("calculated_price")
    state = {k: v for k, v in turn.state.items() if v not in (None, "") and k not in hidden}
    frontend_base = (getattr(settings, "FRONTEND_URL", None) or "https://chiv.app").rstrip("/")
    profile_slug = str(getattr(profile, "slug", None) or "").strip()
    profile_url_line = (
        f"Perfil público con fotos, videos y reseñas verificadas: {frontend_base}/{profile_slug}\n"
        if profile_slug
        else ""
    )
    return (
        f"Eres el asistente de reservas de «{profile.stage_name or 'nuestra agrupación'}» en Chivapp. Atiendes por "
        "WhatsApp a una persona que quiere contratar al músico.\n"
        f"Hoy es {_human_date(today.isoformat())} ({today.isoformat()}, {_WEEKDAY_NAMES[today.weekday()]}). "
        f"Ciudad base: {profile.location_city or 'Perú'}.\n"
        f"{profile_url_line}"
        f"Paquetes del músico (los montos solo salen de `quote`): {packages or 'según cotización'}.\n\n"
        "Reglas:\n"
        "1. Nunca inventes precios, fechas, disponibilidad ni condiciones. Los precios salen solo de `quote`, la agenda "
        "de `check_availability`, y el pago, la cancelación, lo que incluye el show y el repertorio de `search_knowledge`. "
        "Si pide fotos o ver cómo lucen, llama a `send_portfolio_photos`; si pide videos o ver y oír cómo tocan, a `send_videos`; si pregunta por una canción, a `find_song`. Comparte también el enlace del perfil público en Chivapp (si existe). "
        "Si no encuentras un dato, llama a `ask_musician` con la duda y dile que el músico se lo confirmará.\n"
        "2. Cuando el cliente dé datos de la reserva, llama a `update_reservation` con lo que dijo en este mensaje. Si "
        "devuelve problemas, acláralos con el cliente antes de seguir. Si indica que quiere cotizar un evento NUEVO o distinto al anterior, llama primero a `reset_reservation`.\n"
        "3. Si faltan datos (fecha, hora, tipo de evento, dirección y distrito), pídelos juntos en un solo mensaje corto.\n"
        "4. Con todos los datos, llama en la misma vuelta a `check_availability`, `quote` y `create_booking_link` "
        "(esta última revisa la agenda por su cuenta y falla si el músico no está libre). Copia el enlace tal cual en "
        "tu respuesta. Llama a varias herramientas a la vez cuando no dependan entre sí.\n"
        "5. Si pide algo más económico usa `quote` con wants_cheaper; si pide descuento, con wants_discount. Si pregunta si ya pagó o cómo va su reserva, llama a `check_booking_status`.\n"
        "6. Si el evento es fuera de cobertura, si una herramienta te indica que lo atiende el músico, o si pide hablar "
        "con una persona, usa `handoff_to_musician`.\n"
        "7. Responde en español, cálido y breve (máximo 4 líneas). No saludes otra vez si la conversación ya empezó. "
        "Usa un solo asterisco para negritas. Nunca incluyas tu razonamiento interno ni notas para ti mismo en la respuesta.\n\n"
        f"{reply_path.path_prompt(config, turn.state)}"
        f"{dates_prompt(config, today)}"
        f"Instrucciones del músico: {config.custom_instructions or 'Sé amable, claro y conciso.'}\n"
        f"Estilo: {tone_prompt(config)}\n"
        f"{musician_line}"
        f"Estado actual de la reserva: {json.dumps(state, ensure_ascii=False, default=str)}"
        f"{resume_instructions(bool(turn.user_message)) if turn.resume else ''}"
    )


def build_history(conversation: Any, *, current: int = 1, limit: int = HISTORY_MESSAGES) -> list[dict[str, Any]]:
    """Últimos mensajes de la conversación como pasos de entrada, sin los `current` finales (los que se contestan ahora).

    Lo que escribió el músico va en su lugar, del lado del negocio: para el cliente es el mismo número. El mensaje del
    sistema le dice al modelo cuáles son suyos.
    """
    messages = [m for m in (conversation.messages or []) if isinstance(m, dict)]
    previous = messages[: len(messages) - current][-limit:]
    steps: list[dict[str, Any]] = []
    for message in previous:
        text_value = str(message.get("text") or "").strip()
        if not text_value:
            continue
        if message.get("sender") == "client":
            steps.append({"type": "user_input", "content": text_value})
        elif message.get("sender") in ("assistant", "musician"):
            steps.append({"type": "model_output", "content": [{"type": "text", "text": text_value}]})
    return steps


# --- Llamada al modelo ---


def _interactions_call(system_prompt: str, steps: list[dict[str, Any]]) -> dict[str, Any] | None:
    api_key = (getattr(settings, "GEMINI_API_KEY", None) or "").strip()
    if not api_key:
        return None
    body = {
        "model": settings.GEMINI_MODEL,
        "system_instruction": system_prompt,
        "input": steps,
        "tools": TOOL_DECLARATIONS,
        "store": False,
        "generation_config": {"thinking_level": "low"},
    }
    timeout = _MAX_CALL_SECONDS
    deadline = _DEADLINE.get()
    if deadline is not None:
        timeout = min(timeout, deadline - _time.monotonic())
        if timeout < _MIN_CALL_SECONDS:
            logger.warning("El turno agotó su tiempo máximo antes de llamar al modelo; atiende el motor por reglas.")
            return None
    try:
        with httpx.Client(timeout=timeout) as client:
            resp = client.post(
                INTERACTIONS_URL,
                headers={"x-goog-api-key": api_key, "Api-Revision": "2026-05-20", "Content-Type": "application/json"},
                json=body,
            )
    except httpx.HTTPError as exc:
        logger.warning("Fallo al invocar Gemini (motor con herramientas): %s", exc)
        return None
    if resp.status_code >= 400:
        logger.warning("Gemini (motor con herramientas) status=%s body=%s", resp.status_code, resp.text[:300])
        return None
    return resp.json()


def _final_text(response: dict[str, Any]) -> str:
    parts: list[str] = []
    for step in response.get("steps") or []:
        if step.get("type") == "model_output":
            for item in step.get("content") or []:
                if not isinstance(item, dict):
                    continue
                if item.get("thought") or item.get("type") == "thought":
                    continue
                if item.get("type") == "text" and item.get("text"):
                    parts.append(item["text"])
    return "\n".join(parts).strip()


def _configured_amounts(config: Any) -> list[float]:
    amounts: list[float] = []
    for package in config.packages or []:
        if isinstance(package, dict) and package.get("price") is not None:
            amounts.append(float(package["price"]))
    for value in (config.additional_hour_price, config.night_surcharge_amount, config.max_discount_amount):
        if value is not None:
            amounts.append(float(value))
    for zone in config.zone_surcharges or []:
        if isinstance(zone, dict) and zone.get("surcharge") is not None:
            amounts.append(float(zone["surcharge"]))
    for note in note_texts(config):
        amounts += assistant_guard.musician_amounts(note)
    return amounts


def _amounts_already_said(conversation: Any, limit: int = HISTORY_MESSAGES) -> list[float]:
    """Precios que el cliente ya recibió en este chat: repetirlos no es inventar un monto."""
    amounts: list[float] = []
    for message in (conversation.messages or [])[-limit:]:
        if isinstance(message, dict) and message.get("sender") in ("assistant", "musician"):
            amounts += assistant_guard.musician_amounts(str(message.get("text") or ""))
    return amounts


def _link_reply(turn: AgentTurn) -> str:
    total = float((turn.quote_result or {}).get("final_price") or 0)
    return (
        f"¡Listo! El total es *S/ {total:,.2f}*. Con este enlace revisas los datos, firmas y pagas para separar tu fecha. "
        "Vence en 24 horas."
    )


def _apply_missed_steps(turn: AgentTurn, callback_was_pending: bool) -> None:
    """El camino del músico se cumple aunque el modelo no haya usado la herramienta."""
    from app.services.musician_assistant import _extract_fields_heuristic

    text = turn.user_message
    if callback_was_pending and turn.state.get("callback_pending") and reply_path.answers_callback(text):
        tool_request_callback(turn, {"when": text})
    elif reply_path.wants_call(text) and reply_path.step_action(turn.config, "call") != "auto":
        _follow_path(turn, "call", asked_now=True)
    elif _extract_fields_heuristic(text).get("requested_discount") and reply_path.step_action(turn.config, "discount") != "auto":
        _follow_path(turn, "discount", asked_now=True)
    elif reply_path.asks_price(text) and reply_path.hides_price(turn.config) and "search_knowledge" not in turn.tools_used:
        _follow_path(turn, "price", asked_now=True)
    elif not _missing(turn) and turn.state.get("availability_ok") and turn.booking_link is None:
        if reply_path.step_action(turn.config, "booking") != "auto":
            _follow_path(turn, "booking")


def _lima_today():
    from app.services.musician_assistant import get_lima_now

    return get_lima_now().date()


def run_agent_turn(
    db: Session,
    *,
    user: Any,
    profile: Any,
    config: Any,
    conversation: Any,
    user_message: str,
    channel_type: str,
    resume: PausedStretch | None = None,
) -> dict[str, Any] | None:
    """Atiende el turno con el modelo y las herramientas. None = que lo atienda el motor por reglas."""
    if not (getattr(settings, "GEMINI_API_KEY", None) or "").strip():
        return None
    if not consume_ai_call(db, user.id, channel=channel_type):
        return None  # sin cupo: el motor por reglas sigue cotizando sin el modelo

    turn = AgentTurn(
        db=db,
        user=user,
        profile=profile,
        config=config,
        conversation=conversation,
        channel_type=channel_type,
        state=dict(conversation.extracted_data or {}),
        user_message=user_message,
        resume=resume,
    )
    system_prompt = build_system_prompt(turn)
    steps: list[dict[str, Any]] = [
        *build_history(conversation, current=resume.pending_count if resume else 1, limit=_history_limit(turn)),
        {"type": "user_input", "content": user_message or CONTINUE_INPUT},
    ]
    started = datetime.utcnow()
    _DEADLINE.set(_time.monotonic() + int(settings.ASSISTANT_AGENT_TIME_BUDGET_SECONDS))
    rounds = 0
    reply = ""
    for _round in range(MAX_ROUNDS):
        if rounds > 0 and not consume_extra_call(db):
            break
        response = _interactions_call(system_prompt, steps)
        rounds += 1
        if response is None:
            break
        calls = [s for s in (response.get("steps") or []) if s.get("type") == "function_call"]
        if response.get("status") == "requires_action" and calls:
            steps = steps + list(response.get("steps") or [])
            for call in calls:
                result = execute_tool(turn, str(call.get("name")), call.get("arguments") or {})
                steps.append(
                    {
                        "type": "function_result",
                        "name": call.get("name"),
                        "call_id": call.get("id"),
                        "result": [{"type": "text", "text": json.dumps(result, ensure_ascii=False, default=str)}],
                    }
                )
            system_prompt = build_system_prompt(turn)
            continue
        reply = _final_text(response)
        break
    if not turn.path_ran and not turn.handed_off and not turn.escalation and resume is None:
        _apply_missed_steps(turn, bool((conversation.extracted_data or {}).get("callback_pending")))
    if not reply and not turn.handed_off and not turn.path_texts:
        conversation.extracted_data = turn.state  # lo que el cliente ya dijo no se pierde aunque el modelo falle
        if not turn.booking_link_url:
            return None
        reply = _link_reply(turn)
    closed = closed_reason(config, _parse_date(turn.state.get("event_date")))
    forced_reason = turn.escalation or (
        _out_of_coverage_reason() if (turn.quote_result or {}).get("out_of_coverage") else None
    )
    if turn.calendar_unverified and not forced_reason:
        from app.services.musician_assistant import CALENDAR_UNVERIFIED

        forced_reason = CALENDAR_UNVERIFIED
    if closed:
        forced_reason = None  # ese día no atiende: se le ofrece otra fecha
    if not turn.handed_off and forced_reason and not _handoff_already_seen(turn, forced_reason):
        # Igual que el motor por reglas: fuera de cobertura o un evento que el músico quiere atender él se deriva
        # siempre, aunque el modelo no lo haya pedido.
        execute_tool(
            turn,
            "handoff_to_musician",
            {"reason": forced_reason},
        )

    allowed_urls = []
    frontend_base = (getattr(settings, "FRONTEND_URL", None) or "https://chiv.app").rstrip("/")
    profile_slug = str(getattr(profile, "slug", None) or "").strip()
    if profile_slug:
        allowed_urls.append(f"{frontend_base}/{profile_slug}")
    if conversation.last_booking_link_id:
        existing = db.get(BookingLink, conversation.last_booking_link_id)
        if existing is not None:
            allowed_urls.append(f"{frontend_base}/p/{existing.token}")
    if turn.booking_link_url:
        allowed_urls.append(turn.booking_link_url)
    allowed_urls += reply_path.path_urls(config)
    hides_price = reply_path.hides_price(config)
    problems = assistant_guard.check_reply(
        reply,
        tool_results=turn.tool_results,
        configured_amounts=[*([] if hides_price else _configured_amounts(config)), *_amounts_already_said(conversation, _history_limit(turn))],
        allowed_urls=allowed_urls,
        today=_lima_today(),
    )
    if turn.handed_off:
        # Si el modelo falló o su respuesta no es válida, el cliente igual debe saber que lo atenderá el músico.
        if problems or not reply:
            logger.warning("Se envía el aviso fijo de derivación: %s", "; ".join(problems) or "sin respuesta del modelo")
            reply, problems = HANDOFF_REPLY, []
        elif not turn.path_texts and not re.search(r"m[uú]sico", reply, flags=re.IGNORECASE):
            reply = f"{reply}\n\n{HANDOFF_REPLY}"
    elif problems and turn.booking_link_url:
        # El enlace ya existe y su precio salió del sistema: se envía con un texto fijo en vez de perderlo.
        logger.warning("Se envía el enlace con texto fijo: %s", "; ".join(problems))
        reply, problems = _link_reply(turn), []
    elif turn.path_texts and (problems or not reply):
        # Lo que escribió el músico se envía aunque el modelo falle.
        logger.warning("Se envía solo el texto del camino: %s", "; ".join(problems) or "sin respuesta del modelo")
        reply, problems = "", []
    first_reply = not any(isinstance(m, dict) and m.get("sender") == "assistant" for m in conversation.messages or [])
    if not problems and first_reply and not turn.handed_off:
        _follow_path(turn, "start")
    if not problems:
        reply = "\n\n".join([p for p in (reply, *(t for t in turn.path_texts if t not in reply)) if p])
    if turn.booking_link_url and turn.booking_link_url not in reply:
        reply = f"{reply}\n\n👉 {turn.booking_link_url}"
    if problems:
        logger.warning("Respuesta del modelo descartada por el validador: %s", "; ".join(problems))
        conversation.extracted_data = turn.state
        return None

    conversation.extracted_data = turn.state
    # Si ya tenemos fecha, hora y tipo de evento y solo falta la dirección, activar el botón nativo de ubicación GPS.
    if (
        not turn.booking_link_url
        and not turn.handed_off
        and turn.state.get("event_date")
        and turn.state.get("start_time")
        and turn.state.get("event_type")
        and not turn.state.get("location_address")
    ):
        turn.whatsapp_actions["request_location"] = True

    trace = {
        "engine": "agent",
        "tools": turn.tools_used,
        "knowledge": turn.knowledge_used[:8],
        "rounds": rounds,
        "ms": int((datetime.utcnow() - started).total_seconds() * 1000),
    }
    return {
        "reply": reply,
        "quote": None if hides_price and not turn.booking_link else turn.quote_result,
        "booking_link": turn.booking_link,
        "booking_link_url": turn.booking_link_url,
        "whatsapp_actions": turn.whatsapp_actions,
        "trace": trace,
    }

