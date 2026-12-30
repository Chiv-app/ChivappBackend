"""Fechas especiales del músico: qué cobra, si atiende y qué debe saber el asistente ese día.

Las fechas conocidas del Perú vienen incluidas con el recargo general. El músico puede ajustarlas o agregar las suyas
(`MusicianAssistantConfig.special_dates`); lo que él define siempre gana sobre lo incluido.
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any

FIXED_HOLIDAYS: dict[str, tuple[str, tuple[tuple[int, int], ...]]] = {
    "ano_nuevo": ("Año Nuevo", ((1, 1),)),
    "san_valentin": ("Día de San Valentín", ((2, 14),)),
    "fiestas_patrias": ("Fiestas Patrias", ((7, 28), (7, 29))),
    "nochebuena": ("Nochebuena", ((12, 24),)),
    "navidad": ("Navidad", ((12, 25),)),
    "fin_de_ano": ("Fin de Año", ((12, 31),)),
}
# (nombre, mes, qué domingo). Cuentan el domingo y su víspera.
SUNDAY_HOLIDAYS: dict[str, tuple[str, int, int]] = {
    "dia_madre": ("Día de la Madre", 5, 2),
    "dia_padre": ("Día del Padre", 6, 3),
}
HOLIDAY_KEYS = (*FIXED_HOLIDAYS, *SUNDAY_HOLIDAYS)


def holiday_name(key: str) -> str:
    return (FIXED_HOLIDAYS.get(key) or SUNDAY_HOLIDAYS[key])[0]


def _nth_sunday(year: int, month: int, nth: int) -> date:
    first = date(year, month, 1)
    return first + timedelta(days=(6 - first.weekday()) % 7 + 7 * (nth - 1))


def holiday_on(day: date | None) -> str | None:
    """Clave de la fecha conocida que cae ese día."""
    if day is None:
        return None
    for key, (_name, days) in FIXED_HOLIDAYS.items():
        if (day.month, day.day) in days:
            return key
    for key, (_name, month, nth) in SUNDAY_HOLIDAYS.items():
        sunday = _nth_sunday(day.year, month, nth)
        if day in (sunday - timedelta(days=1), sunday):
            return key
    return None


def _parse(value: Any) -> date | None:
    try:
        return date.fromisoformat(str(value))
    except ValueError:
        return None


def _covers(entry: dict[str, Any], day: date) -> bool:
    start = _parse(entry.get("start_date"))
    if start is None:
        return False
    end = _parse(entry.get("end_date")) or start
    if not entry.get("yearly"):
        return start <= day <= end
    a, b, x = (start.month, start.day), (end.month, end.day), (day.month, day.day)
    return a <= x <= b if a <= b else x >= a or x <= b  # del 24 de diciembre al 2 de enero


def _span(entry: dict[str, Any]) -> int:
    start, end = _parse(entry.get("start_date")), _parse(entry.get("end_date"))
    return (end - start).days if start and end else 0


def _entries(config: Any) -> list[dict[str, Any]]:
    return [e for e in (getattr(config, "special_dates", None) or []) if isinstance(e, dict) and e.get("name")]


def special_date_for(config: Any, day: date | None) -> dict[str, Any] | None:
    """Qué aplica ese día: `name`, `action` (quote | handoff | closed), `kind`, `value`, `note` y si la definió él."""
    if day is None:
        return None
    holiday = holiday_on(day)
    entries = _entries(config)
    # La fecha exacta que escribió gana a la conocida, y la más corta a la más larga.
    own = sorted((e for e in entries if not e.get("holiday") and _covers(e, day)), key=_span)
    own += [e for e in entries if holiday and e.get("holiday") == holiday]
    if own:
        entry = own[0]
        return {
            "name": str(entry["name"]),
            "action": entry.get("action") or "quote",
            "kind": entry.get("surcharge_kind") or "general",
            "value": float(entry.get("surcharge_value") or 0),
            "note": str(entry.get("note") or "").strip(),
            "own": True,
        }
    if holiday:
        return {"name": holiday_name(holiday), "action": "quote", "kind": "general", "value": 0.0, "note": "", "own": False}
    return None


def surcharge_for(config: Any, special: dict[str, Any] | None, subtotal: float) -> float:
    if special is None or special["kind"] == "none":
        return 0.0
    if special["kind"] == "amount":
        return round(special["value"], 2)
    percent = special["value"] if special["kind"] == "percent" else float(config.special_date_surcharge_percent or 0)
    return round(subtotal * percent / 100.0, 2)


def closed_reason(config: Any, day: date | None) -> str | None:
    """Nombre de la fecha si el músico no atiende ese día."""
    special = special_date_for(config, day)
    return special["name"] if special and special["action"] == "closed" else None


def dates_prompt(config: Any, today: date) -> str:
    """Lo que el modelo debe saber de las fechas del músico, sin montos (el precio solo sale de la cotización)."""
    lines: list[str] = []
    for entry in _entries(config):
        start, end = _parse(entry.get("start_date")), _parse(entry.get("end_date"))
        if not entry.get("holiday"):
            if start is None or (not entry.get("yearly") and (end or start) < today):
                continue
            fmt = "%d/%m" if entry.get("yearly") else "%d/%m/%Y"
            when = start.strftime(fmt) + (f" al {end.strftime(fmt)}" if end and end != start else "")
        else:
            when = "cada año"
        action = {
            "closed": "NO atiende: ofrece otra fecha",
            "handoff": "lo atiende el músico personalmente",
        }.get(entry.get("action") or "quote", "sí atiende")
        note = str(entry.get("note") or "").strip()
        lines.append(f"- {entry['name']} ({when}): {action}.{f' {note}' if note else ''}")
    return "Fechas especiales del músico:\n" + "\n".join(lines) + "\n" if lines else ""


def note_texts(config: Any) -> list[str]:
    return [str(e.get("note") or "") for e in _entries(config)]
