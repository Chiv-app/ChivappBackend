"""Estado de la reserva que arma el asistente: lugares (distrito o ciudad), dirección y horario.

Lo usan los dos motores (reglas y herramientas) para que un cambio de dirección o de hora nunca deje datos de la
versión anterior (coordenadas, distancia, recargo u hora de fin).
"""

from __future__ import annotations

import re
import unicodedata
from datetime import date, datetime, time, timedelta
from typing import Any

# Palabras con las que empieza una calle o un local: su nombre no dice en qué distrito queda («Av. Arequipa», «Jr. Lima»).
_STREET_START = re.compile(
    r"^(?:jr|jiron|av|avda|avenida|ca|calle|psje|pje|pasaje|prol|prolongacion|urb|urbanizacion|asoc|asociacion|mz|manzana"
    r"|carretera|panamericana|ovalo|parque|local|salon|club|hotel|restaurante|restaurant|quinta|casa|condominio|edificio)\b"
)

# Datos que dependen del punto exacto del evento.
_COORDINATE_KEYS = ("event_lat", "event_lng", "coords_source")
_ROUTE_KEYS = ("route_coords_key", "driving_distance_km", "driving_duration_minutes")


def norm_place(value: Any) -> str:
    """Minúsculas, sin tildes ni signos y con un solo espacio: «San  Juán de Miraflores.» -> «san juan de miraflores»."""
    raw = unicodedata.normalize("NFD", str(value or "").lower())
    raw = "".join(ch for ch in raw if unicodedata.category(ch) != "Mn")
    clean = " ".join(re.sub(r"[^a-z0-9]+", " ", raw).split())
    return re.sub(r"\bcuzco\b", "cusco", clean)


def contains_place(haystack: str, place: str) -> bool:
    """True si `place` aparece como palabras completas en `haystack` (ambos ya normalizados)."""
    return bool(place) and f" {place} " in f" {haystack} "


def address_places(address: Any) -> str:
    """Partes de una dirección que pueden ser un distrito o ciudad, sin el nombre de la calle ni del local.

    «Jr. Lima 450, Comas» -> «comas»; «Av. Arequipa 1200» -> «»; «Jr. Los Pinos 123 Comas» -> «comas».
    """
    found: list[str] = []
    for segment in re.split(r"[,;\n]", str(address or "")):
        text = norm_place(segment)
        if not text:
            continue
        if _STREET_START.match(text) or re.search(r"\d", text):
            # De una calle solo sirve lo que viene después del último número.
            match = re.search(r"\d+[a-z]?\s+(\D+)$", text)
            if match:
                found.append(match.group(1).strip())
            continue
        found.append(text)
    return " | ".join(found)


def zone_names(zone: Any) -> list[str]:
    """Una zona puede agrupar varios distritos: «Miraflores / Surco» son dos."""
    return [n for n in (norm_place(part) for part in re.split(r"[/,;]", str(zone or ""))) if n]


def match_zone(
    zones: list[dict[str, Any]], *, city: Any, address: Any, base_city: Any = None
) -> dict[str, Any] | None:
    """Zona configurada que corresponde al evento, por palabras completas y solo contra el distrito o la ciudad.

    Si varias coinciden gana la más específica: primero las que no son la ciudad base y luego el nombre más largo
    («Comas, Lima» usa Comas; «San Juan de Lurigancho» no usa «San Juan» si ambas existen).
    """
    base = norm_place(base_city)
    for haystack in (norm_place(city), address_places(address)):
        if not haystack:
            continue
        hits: list[tuple[bool, int, int, dict[str, Any]]] = []
        for index, zone in enumerate(zones or []):
            if not isinstance(zone, dict):
                continue
            for name in zone_names(zone.get("zone")):
                if contains_place(haystack, name):
                    hits.append((name != base, len(name), -index, zone))
        specific = [h for h in hits if h[0]]
        if specific:
            return max(specific, key=lambda h: h[:3])[3]
        if hits:
            # Solo coincidió la ciudad base: si la dirección nombra un distrito con zona propia, manda ese distrito.
            detail = address_places(address)
            for index, zone in enumerate(zones or []):
                if isinstance(zone, dict) and any(
                    name != base and contains_place(detail, name) for name in zone_names(zone.get("zone"))
                ):
                    return zone
            return hits[0][3]
    return None


def mentions_far_city(cities: set[str], allowed: list[Any], *, city: Any, address: Any) -> bool:
    """True si el distrito o ciudad del evento es una ciudad lejana que el músico no atiende."""
    allowed_norm = [n for n in (norm_place(a) for a in allowed) if n]
    haystack = f"{norm_place(city)} | {address_places(address)}"
    for raw in cities:
        name = norm_place(raw)
        if contains_place(haystack, name) and not any(contains_place(a, name) for a in allowed_norm):
            return True
    return False


# --- Horario ---


def parse_time(value: Any) -> time | None:
    try:
        parts = [int(x) for x in str(value).split(":")[:2]]
        return time(parts[0], parts[1] if len(parts) > 1 else 0)
    except (TypeError, ValueError, IndexError):
        return None


def end_time_for(start: time | None, hours: Any) -> time | None:
    """Hora de fin a partir del inicio y la duración (entre 30 minutos y 12 horas)."""
    if start is None:
        return None
    try:
        value = float(hours)
    except (TypeError, ValueError):
        return None
    if value <= 0:
        return None
    value = max(0.5, min(12.0, value))
    return (datetime.combine(date(2000, 1, 1), start) + timedelta(minutes=int(round(value * 60)))).time()


def _hours_between(start: time, end: time) -> float | None:
    begin = datetime.combine(date(2000, 1, 1), start)
    finish = datetime.combine(date(2000, 1, 1), end)
    if finish <= begin:
        finish += timedelta(days=1)
    hours = round((finish - begin).total_seconds() / 3600.0, 2)
    return hours if 0.5 <= hours <= 12 else None


# --- Cambios de la reserva ---


def _changed(before: dict[str, Any], state: dict[str, Any], key: str) -> bool:
    return norm_place(before.get(key)) != norm_place(state.get(key))


def clear_location_results(state: dict[str, Any]) -> None:
    """Quita coordenadas, ruta y precio calculados para la dirección anterior."""
    for key in (*_COORDINATE_KEYS, *_ROUTE_KEYS, "calculated_price", "quote_summary"):
        state.pop(key, None)
    if re.fullmatch(r"-?\d+\.\d+,-?\d+\.\d+", str(state.get("location_reference") or "")):
        state.pop("location_reference", None)


def reconcile_changes(before: dict[str, Any], state: dict[str, Any], provided: dict[str, Any]) -> None:
    """Deja `state` coherente después de guardar lo que dijo el cliente en este mensaje.

    `before` es el estado previo y `provided` lo que trajo el mensaje (con los nombres de campo del estado).
    """
    new_coords = provided.get("event_lat") is not None and provided.get("event_lng") is not None
    address_changed = _changed(before, state, "location_address")
    city_changed = _changed(before, state, "location_city")

    if address_changed and before.get("location_address") and not provided.get("location_city"):
        old, new = norm_place(before.get("location_address")), norm_place(state.get("location_address"))
        # Otra dirección sin distrito: el distrito anterior ya no sirve. Si solo la completó, se conserva.
        if old not in new and new not in old:
            state.pop("location_city", None)
            city_changed = bool(before.get("location_city"))

    if new_coords:
        state["event_lat"], state["event_lng"] = provided["event_lat"], provided["event_lng"]
        state["coords_source"] = "pin"
        if (before.get("event_lat"), before.get("event_lng")) != (state["event_lat"], state["event_lng"]):
            for key in _ROUTE_KEYS:
                state.pop(key, None)
    elif address_changed or city_changed:
        replaced = (address_changed and before.get("location_address")) or (city_changed and before.get("location_city"))
        # Completar la dirección de un pin que envió el cliente no invalida el pin; cambiarla, sí.
        if replaced or state.get("coords_source") == "geocode":
            clear_location_results(state)

    start = parse_time(state.get("start_time"))
    if provided.get("end_time"):
        end = parse_time(provided["end_time"])
        if start and end and not provided.get("duration_hours"):
            hours = _hours_between(start, end)
            if hours is not None:
                state["duration_hours"] = hours
    elif provided.get("start_time") or provided.get("duration_hours"):
        end = end_time_for(start, state.get("duration_hours"))
        if end is not None:
            state["end_time"] = end.strftime("%H:%M")
        else:
            state.pop("end_time", None)
