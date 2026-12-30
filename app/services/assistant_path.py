"""El camino de respuesta que define el músico: qué hace el asistente en cada momento de la conversación.

Momentos: `start` (primer mensaje), `price` (toca dar el precio), `discount` (pide rebaja), `booking` (ya están todos
los datos) y `call` (pide hablar o que lo llamen), más los casos propios que escribe el músico. En cada uno elige:

- `auto`: lo de siempre;
- `link`: enviar un enlace suyo;
- `call`: dar su teléfono (fuera de su horario se pregunta cuándo llamar);
- `callback`: preguntar cuándo llamar y avisarle;
- `message`: enviar un texto suyo (solo casos propios);
- `handoff`: pasarle la conversación.

Los textos, teléfonos y enlaces los agrega el código tal como los escribió el músico: el modelo no los redacta.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any

STEP_ACTIONS: dict[str, tuple[str, ...]] = {
    "start": ("auto", "link", "call"),
    "price": ("auto", "link", "call", "callback", "handoff"),
    "discount": ("auto", "call", "callback", "handoff"),
    "booking": ("auto", "call", "callback", "handoff"),
    "call": ("auto", "call", "callback"),
}
CASE_ACTIONS = ("message", "link", "call", "callback", "handoff")
_AUTO = {"action": "auto", "message": None, "url": None}
_REASONS = {
    "price": "Te toca dar el precio",
    "discount": "Pide una rebaja",
    "booking": "Ya dio todos los datos para reservar",
    "call": "Quiere hablar contigo",
}

_PRICE = re.compile(r"\b(?:precios?|cu[aá]nto|cotiz\w*|costos?|cuestan?|tarifas?|cobran?|presupuesto)\b", re.IGNORECASE)
_CALL = re.compile(
    r"\bme (?:pueden |puedes |puede |podr[ií]an? |podr[ií]as )?llam(?:a|as|an|ar)\b(?! la atenci)|"
    r"\bll[aá]m(?:ame|enme|eme|arme|arlos|arles|arte)\b|\b(?:una|por) llamada\b|"
    r"\bn[uú]mero (?:de tel[eé]fono|para llamar)\b|"
    r"\bhablar (?:directamente )?con (?:el (?:m[uú]sico|encargado|director|due[ñn]o)|una persona|alguien)\b",
    re.IGNORECASE,
)
_WHEN = re.compile(
    r"\d|\b(?:ahora|ya|hoy|ma[ñn]ana|tarde|noche|mediod[ií]a|lunes|martes|mi[eé]rcoles|jueves|viernes|s[aá]bado|"
    r"domingo|cualquier (?:hora|momento)|cuando (?:puedan?|gusten?|quieran?))\b",
    re.IGNORECASE,
)


def get_reply_path(config: Any) -> dict[str, Any]:
    """Camino vigente, siempre completo: lo guardado sobre «automático»."""
    stored = getattr(config, "reply_path", None) or {}
    steps = stored.get("steps") or {}
    return {
        "steps": {
            key: {**_AUTO, **steps[key]}
            if isinstance(steps.get(key), dict) and steps[key].get("action") in actions
            else dict(_AUTO)
            for key, actions in STEP_ACTIONS.items()
        },
        "cases": [c for c in (stored.get("cases") or []) if isinstance(c, dict) and c.get("action") in CASE_ACTIONS],
        "phone": stored.get("phone") or None,
        "call_from": stored.get("call_from") or "09:00",
        "call_to": stored.get("call_to") or "21:00",
    }


def step_action(config: Any, key: str) -> str:
    """Qué hace el asistente en ese momento.

    Si el precio lo da el músico, tampoco se crea el enlace de pago: llevaría un monto que él no acordó.
    """
    steps = get_reply_path(config)["steps"]
    action = steps[key]["action"]
    if key == "booking" and action == "auto" and steps["price"]["action"] in ("call", "callback", "handoff"):
        return "handoff"
    return action


def hides_price(config: Any) -> bool:
    return step_action(config, "price") != "auto"


def path_urls(config: Any) -> list[str]:
    path = get_reply_path(config)
    return [s["url"] for s in [*path["steps"].values(), *path["cases"]] if s.get("url")]


def asks_price(text: str) -> bool:
    return bool(_PRICE.search(text or ""))


def wants_call(text: str) -> bool:
    return bool(_CALL.search(text or ""))


def answers_callback(text: str) -> bool:
    """¿El cliente dijo cuándo llamarlo? Una pregunta suelta no cuenta."""
    return "?" not in (text or "") and bool(_WHEN.search(text or ""))


@dataclass
class Outcome:
    action: str
    text: str | None = None  # se agrega tal cual a la respuesta
    handoff: str | None = None  # motivo para pasarle la conversación
    repeated: bool = False  # ya se hizo antes en este chat


def _call_text(path: dict[str, Any]) -> str:
    from app.services.musician_assistant import _human_time

    phone = path["phone"]
    pretty = f"{phone[:3]} {phone[3:6]} {phone[6:]}" if re.fullmatch(r"9\d{8}", phone) else phone
    return f"📞 Llámanos al {pretty}, de {_human_time(path['call_from'])} a {_human_time(path['call_to'])}"


def run_step(
    config: Any, conversation: Any, state: dict[str, Any], key: str, *, now: datetime, asked_now: bool = False
) -> Outcome | None:
    """Aplica lo que el músico eligió para ese momento (`case_1`, `case_2`… para sus casos). None = automático.

    Cada momento se cumple una vez por evento, salvo que el cliente lo vuelva a pedir (`asked_now`).
    """
    path = get_reply_path(config)
    if key.startswith("case_"):
        number = int(key[5:]) if key[5:].isdigit() else 0
        if not 1 <= number <= len(path["cases"]):
            return None
        step = path["cases"][number - 1]
        action, reason = step["action"], f"Tu caso: {step.get('when')}"
        done_key = f"case_{step.get('id') or number}"
    else:
        step, action, reason, done_key = path["steps"][key], step_action(config, key), _REASONS.get(key, ""), key
    if action == "auto":
        return None
    if action == "call":
        if not path["phone"]:
            action = "handoff"
        elif not path["call_from"] <= now.strftime("%H:%M") <= path["call_to"]:
            action = "callback"
    if step["action"] != action:
        step = {**step, "message": None}  # su texto era para otra acción

    done = list(state.get("path_done") or [])
    if done_key in done and not asked_now:
        return Outcome(action, repeated=True)
    state["path_done"] = [*(k for k in done if k != done_key), done_key]
    message = (step.get("message") or "").strip()
    if action == "handoff":
        return Outcome(action, message or None, handoff=reason)
    if action == "callback":
        state["callback_pending"] = True
        text = message or "¿Qué día y a qué hora te podemos llamar?"
        if not getattr(conversation, "client_phone", None):
            text += " Indícanos también a qué número."
        return Outcome(action, text)
    if action == "call":
        return Outcome(action, f"{message}\n{_call_text(path)}".strip())
    if action == "link":
        return Outcome(action, f"{message or 'Aquí puedes ver más información:'}\n👉 {step.get('url')}")
    return Outcome(action, message or None)


def callback_reason(conversation: Any, when: str) -> str:
    phone = getattr(conversation, "client_phone", None)
    clean = " ".join(when.split())[:150]
    return f"Quiere que lo llames: {clean}{f' · {phone}' if phone else ''}"[:255]


_INSTRUCTIONS = {
    "message": "El sistema agrega a tu respuesta el mensaje del músico: no lo repitas.",
    "link": "El sistema agrega a tu respuesta el mensaje y el enlace del músico: no los escribas.",
    "call": "El sistema agrega a tu respuesta el teléfono y el horario del músico: no los escribas.",
    "callback": "El sistema le pregunta en tu respuesta cuándo llamarlo: no lo repitas. Cuando lo diga, usa `request_callback`.",
    "handoff": "Ya se le avisó al músico: dile al cliente que él le responderá por aquí.",
}
_REPEATED = {
    "message": "El cliente ya recibió ese mensaje del músico.",
    "link": "El cliente ya recibió el enlace del músico en este chat.",
    "call": "El cliente ya recibió el teléfono del músico en este chat: recuérdale que puede llamar.",
    "callback": "Ya se le preguntó cuándo llamarlo.",
    "handoff": "El músico ya sabe que esto le toca a él: dile al cliente que él se lo confirmará.",
}


def instruction(outcome: Outcome, key: str) -> str:
    text = (_REPEATED if outcome.repeated else _INSTRUCTIONS)[outcome.action]
    if key == "price":
        text += " No des ningún precio."
    if key == "discount":
        text += " No ofrezcas ningún descuento."
    if key == "booking":
        text += " No hay enlace de pago automático: no lo prometas."
    return text


def path_prompt(config: Any, state: dict[str, Any]) -> str:
    """Lo que el modelo debe saber del camino; lo exacto lo aplica el código."""
    path = get_reply_path(config)
    lines: list[str] = []
    if hides_price(config):
        lines.append("- Precio: no lo das tú. Cuando lo pidan, llama a `quote` y sigue su indicación.")
    if step_action(config, "discount") != "auto":
        lines.append("- Rebajas: no las ofreces tú. Cuando la pidan, llama a `quote` con wants_discount y sigue su indicación.")
    if step_action(config, "booking") != "auto":
        lines.append("- Reserva: con todos los datos llama a `create_booking_link` y sigue su indicación; no prometas un enlace.")
    if step_action(config, "call") != "auto":
        lines.append("- Si pide hablar con alguien o que lo llamen: llama a `follow_path` con moment «call».")
    for number, case in enumerate(path["cases"], 1):
        lines.append(f"- Si se cumple «{case.get('when')}»: llama a `follow_path` con moment «case_{number}».")
    if state.get("callback_pending"):
        lines.append("- Le preguntaste cuándo llamarlo: si ya lo dijo, llama a `request_callback`.")
    return "Camino que definió el músico (tiene prioridad sobre las reglas de arriba):\n" + "\n".join(lines) + "\n" if lines else ""
