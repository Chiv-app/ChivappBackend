"""Motor Multi-Tenant del Asistente IA por perfil de músico y autocompletado por voz/texto.

Alimenta al asistente con:
1. La ficha real de `MusicianProfile` (nombre artístico, tipo solista/grupo, precios base, repertorio, videos, ciudad).
2. El entrenamiento de precios `MusicianAssistantConfig` (paquetes por integrantes/duración, zonas, recargo nocturno,
   descuento máximo permitido e instrucciones libres).
3. El calendario real de la persona (`assert_musician_available` + Google Calendar `freebusy`).
4. Generación directa de enlaces de contrato pre-llenados (`BookingLink` -> `/pay/{token}`).
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import math
import re
import secrets
import uuid
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

import httpx
from cryptography.fernet import Fernet, InvalidToken
from fastapi import HTTPException
from sqlalchemy import func, or_
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.orm import Session, object_session

from app.db.insert_once import insert_once
from app.core.timezone import clock_12h
from app.core.config import settings
from app.models.booking import Booking
from app.models.booking_link import BookingLink, BookingLinkStatus
from app.models.contractor_profile import ContractorProfile
from app.models.ensemble_member import EnsembleMember, EnsembleMemberStatus
from app.models.musician_assistant import (
    AssistantConversation,
    MusicianAssistantConfig,
    MusicianWhatsAppChannel,
)
from app.models.musician_profile import MusicianProfile
from app.models.profile_status import ProfileStatus
from app.models.user import User
from app.services.assistant_reservation import (
    address_places,
    contains_place,
    end_time_for,
    match_zone,
    mentions_far_city,
    parse_time,
    reconcile_changes,
    zone_names,
)
from app.services.assistant_resume import PausedStretch
from app.services import assistant_path as reply_path
from app.services.assistant_dates import closed_reason, special_date_for, surcharge_for
from app.services.assistant_training import (
    escalation_reason,
    get_escalation_rules,
    list_entries,
    match_faq,
    tone_prompt,
)
from app.services.assistant_usage import (
    AssistantQuotaExceeded,
    consume_ai_call,
    consume_contact_message_slot,
    first_time_today,
)
from app.services.availability_match import assert_musician_available, format_time
from app.services.booking_notifications import notify_user
from app.services.calendar_service import get_busy_blocks
from app.services.musician_profiles import list_user_profiles, resolve_active_profile
from app.services.person_calendar import CONFIRMED_STATUSES, CalendarRange, list_calendar_events, subtract_synced_events
from app.services.uniqueness import normalize_phone
from app.services.whatsapp_contacts import (
    address_keys,
    blocked_keys,
    contact_key,
    conversation_address,
    conversation_fields,
    conversation_keys,
    is_user_id,
)

logger = logging.getLogger(__name__)

LIMA_TZ = ZoneInfo("America/Lima")
_WA_ENC_PREFIX = "wa:v1:"


def get_lima_now() -> datetime:
    return datetime.now(LIMA_TZ)


def _whatsapp_fernet() -> Fernet:
    base_secret = (getattr(settings, "JWT_SECRET_KEY", None) or "chivapp-default-secret").strip()
    derived = hmac.new(
        base_secret.encode("utf-8"),
        b"chivapp:whatsapp-token-fernet:v1",
        hashlib.sha256,
    ).digest()
    return Fernet(base64.urlsafe_b64encode(derived))


def encrypt_whatsapp_token(token: str | None) -> str | None:
    if not token or not token.strip():
        return None
    clean = token.strip()
    if clean.startswith(_WA_ENC_PREFIX):
        return clean
    cipher = _whatsapp_fernet().encrypt(clean.encode("utf-8")).decode("ascii")
    return f"{_WA_ENC_PREFIX}{cipher}"


def decrypt_whatsapp_token(value: str | None) -> str | None:
    if not value:
        return None
    if not value.startswith(_WA_ENC_PREFIX):
        return value
    raw = value[len(_WA_ENC_PREFIX) :]
    try:
        return _whatsapp_fernet().decrypt(raw.encode("ascii")).decode("utf-8")
    except (InvalidToken, ValueError):
        logger.warning("No se pudo descifrar access_token_encrypted de WhatsApp.")
        return None


def _default_packages_for_profile(profile: MusicianProfile) -> list[dict[str, Any]]:
    hourly = float(profile.price_per_hour) if profile.price_per_hour is not None else 0.0
    per_event = float(profile.price_per_event) if profile.price_per_event is not None else 0.0
    base_price = hourly if hourly >= 10 else (per_event if per_event >= 10 else 450.0)

    is_group = (profile.profile_type or "solo") == "group"
    default_members = 5
    if profile.group_size == "2":
        default_members = 2
    elif profile.group_size == "3":
        default_members = 3
    elif profile.group_size == "4-5":
        default_members = 5
    elif profile.group_size == "6-8":
        default_members = 7
    elif profile.group_size == "9+":
        default_members = 9

    if not is_group:
        return [
            {
                "id": "pkg-solo-1h",
                "name": "Presentación solista (1 hora)",
                "members_count": 1,
                "duration_hours": 1.0,
                "price": round(base_price, 2),
                "description": "Show musical en vivo de 1 hora.",
            }
        ]

    packages: list[dict[str, Any]] = [
        {
            "id": "pkg-group-standard",
            "name": f"Show estándar ({default_members} integrantes - 1 hora)",
            "members_count": default_members,
            "duration_hours": 1.0,
            "price": round(base_price, 2),
            "description": f"Agrupación con {default_members} músicos en escena por 1 hora.",
        }
    ]
    if default_members >= 4:
        reduced_members = max(3, default_members - 1)
        reduced_price = max(10.0, round(base_price * 0.85, 2))
        packages.insert(
            0,
            {
                "id": "pkg-group-reduced",
                "name": f"Formato reducido ({reduced_members} integrantes - 1 hora)",
                "members_count": reduced_members,
                "duration_hours": 1.0,
                "price": reduced_price,
                "description": f"Formato compacto con {reduced_members} integrantes.",
            },
        )
    return packages


def get_or_create_assistant_config(
    db: Session,
    profile: MusicianProfile,
) -> MusicianAssistantConfig:
    def find() -> MusicianAssistantConfig | None:
        return db.query(MusicianAssistantConfig).filter(MusicianAssistantConfig.profile_id == profile.id).first()

    config = find()
    if config is None:
        default_zones = []
        if profile.location_city:
            default_zones.append(
                {
                    "zone": profile.location_city.strip(),
                    "surcharge": 0.0,
                    "distance_km": 0.0,
                }
            )
        config = MusicianAssistantConfig(
            profile_id=profile.id,
            enabled=True,
            greeting_message=(
                f"¡Hola! Soy el asistente de {profile.stage_name or 'nuestra agrupación'}. "
                "Cuéntame para qué fecha, hora, lugar y tipo de evento deseas cotizar."
            ),
            packages=_default_packages_for_profile(profile),
            additional_hour_price=(
                float(profile.price_per_hour)
                if profile.price_per_hour is not None
                else None
            ),
            zone_surcharges=default_zones,
            night_surcharge_amount=Decimal("0.00"),
            night_surcharge_start_hour=23,
            special_date_surcharge_percent=Decimal("0.00"),
            max_discount_amount=Decimal("0.00"),
            max_discount_percent=Decimal("0.00"),
            custom_instructions=None,
        )
        config = insert_once(db, config, find)
        db.commit()
        db.refresh(config)
    return config


def get_or_create_whatsapp_channel(
    db: Session,
    user: User,
) -> MusicianWhatsAppChannel:
    def find() -> MusicianWhatsAppChannel | None:
        return db.query(MusicianWhatsAppChannel).filter(MusicianWhatsAppChannel.user_id == user.id).first()

    channel = find()
    if channel is None:
        channel = MusicianWhatsAppChannel(
            user_id=user.id,
            webhook_verify_token=secrets.token_urlsafe(16),
            is_active=True,
            auto_pause_on_human_reply=True,
            ignore_ensemble_members=False,
            ignore_personal_chats=False,
            ignored_phones=[],
        )
        channel = insert_once(db, channel, find)
        db.commit()
        db.refresh(channel)
    return channel


def _haversine_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    """Distancia geodésica en kilómetros entre dos coordenadas WGS84."""
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(min(1.0, math.sqrt(a)))


def geocode_address_google(query: str) -> tuple[float, float] | None:
    """Geocodifica una dirección o nombre de local usando Google Geocoding API y respaldo Places API (New)."""
    api_key = (getattr(settings, "GOOGLE_MAPS_API_KEY", None) or "").strip()
    clean = (query or "").strip()
    if not api_key or len(clean) < 4:
        return None
    try:
        with httpx.Client(timeout=5.0) as client:
            resp = client.get(
                "https://maps.googleapis.com/maps/api/geocode/json",
                params={"address": clean, "region": "pe", "language": "es", "key": api_key},
            )
            if resp.status_code == 200:
                results = (resp.json() or {}).get("results") or []
                if results:
                    loc = (results[0].get("geometry") or {}).get("location") or {}
                    lat, lng = loc.get("lat"), loc.get("lng")
                    if isinstance(lat, (int, float)) and isinstance(lng, (int, float)):
                        return float(lat), float(lng)

            # Respaldo con Places API (New) Text Search para nombres de locales, salones o quintas.
            p_resp = client.post(
                "https://places.googleapis.com/v1/places:searchText",
                headers={
                    "Content-Type": "application/json",
                    "X-Goog-Api-Key": api_key,
                    "X-Goog-FieldMask": "places.location",
                },
                json={"textQuery": clean, "regionCode": "PE", "languageCode": "es", "pageSize": 1},
            )
            if p_resp.status_code == 200:
                places = (p_resp.json() or {}).get("places") or []
                if places:
                    loc = places[0].get("location") or {}
                    lat, lng = loc.get("latitude"), loc.get("longitude")
                    if isinstance(lat, (int, float)) and isinstance(lng, (int, float)):
                        return float(lat), float(lng)
    except Exception:
        logger.debug("No se pudo geocodificar dirección con Google Maps: %s", clean)
    return None


def compute_driving_route_google(
    origin_lat: float,
    origin_lng: float,
    dest_lat: float,
    dest_lng: float,
) -> tuple[float, int] | None:
    """Calcula distancia real por carretera (km) y tiempo estimado (min) usando Google Routes API (Essentials)."""
    api_key = (getattr(settings, "GOOGLE_MAPS_API_KEY", None) or "").strip()
    if not api_key:
        return None
    try:
        with httpx.Client(timeout=5.0) as client:
            resp = client.post(
                "https://routes.googleapis.com/directions/v2:computeRoutes",
                headers={
                    "Content-Type": "application/json",
                    "X-Goog-Api-Key": api_key,
                    "X-Goog-FieldMask": "routes.distanceMeters,routes.duration",
                },
                json={
                    "origin": {"location": {"latLng": {"latitude": origin_lat, "longitude": origin_lng}}},
                    "destination": {"location": {"latLng": {"latitude": dest_lat, "longitude": dest_lng}}},
                    "travelMode": "DRIVE",
                    "routingPreference": "TRAFFIC_UNAWARE",
                },
            )
        if resp.status_code != 200:
            return None
        routes = (resp.json() or {}).get("routes") or []
        if not routes:
            return None
        first = routes[0]
        meters = first.get("distanceMeters")
        dur_str = str(first.get("duration") or "")
        seconds = int(dur_str.rstrip("s")) if dur_str.endswith("s") and dur_str[:-1].isdigit() else 0
        if isinstance(meters, (int, float)) and meters > 0:
            km = round(float(meters) / 1000.0, 1)
            minutes = max(1, round(seconds / 60)) if seconds > 0 else max(1, round(km * 2.5))
            return km, minutes
    except Exception:
        logger.debug("No se pudo calcular ruta con Google Routes API.")
    return None


def calculate_smart_quote(
    profile: MusicianProfile,
    config: MusicianAssistantConfig,
    *,
    members_count: int | None = None,
    duration_hours: float | None = None,
    zone_or_city: str | None = None,
    address: str | None = None,
    distance_km: float | None = None,
    event_lat: float | None = None,
    event_lng: float | None = None,
    driving_distance_km: float | None = None,
    driving_duration_minutes: int | None = None,
    start_time: time | None = None,
    event_date: date | None = None,
    requested_discount: bool = False,
    discount_round: int = 0,
    explicit_price: float | None = None,
) -> dict[str, Any]:
    """Calcula el precio inteligente según integrantes, duración, zona/distancia, hora y fechas especiales."""
    packages = list(config.packages or []) or _default_packages_for_profile(profile)
    eff_hours = float(duration_hours) if duration_hours and duration_hours > 0 else 1.0

    # 1. Selección de paquete según cantidad de integrantes o duración
    chosen_pkg = packages[0]
    if members_count is not None and len(packages) > 1:
        chosen_pkg = min(
            packages,
            key=lambda p: (
                abs(int(p.get("members_count", 1)) - members_count),
                abs(float(p.get("duration_hours", 1.0)) - eff_hours),
            ),
        )
    elif len(packages) > 1 and duration_hours and duration_hours > 0:
        # Sin número de integrantes manda la duración; si empatan, el paquete más completo.
        chosen_pkg = min(
            packages,
            key=lambda p: (abs(float(p.get("duration_hours") or 1.0) - eff_hours), -int(p.get("members_count") or 1)),
        )
    elif len(packages) > 1:
        # Preferir el paquete estándar (el de mayor integrantes o el de 1h)
        chosen_pkg = max(packages, key=lambda p: int(p.get("members_count", 1)))

    pkg_price = float(chosen_pkg.get("price", 400.0))
    pkg_hours = float(chosen_pkg.get("duration_hours", 1.0) or 1.0)
    pkg_members = int(chosen_pkg.get("members_count", 1) or 1)
    pkg_name = str(chosen_pkg.get("name") or f"Show ({pkg_members} integrantes)")

    # 2. Horas adicionales
    extra_hours = max(0.0, eff_hours - pkg_hours)
    hourly_extra_rate = (
        float(config.additional_hour_price)
        if config.additional_hour_price is not None and float(config.additional_hour_price) > 0
        else (
            float(profile.price_per_hour)
            if profile.price_per_hour is not None and float(profile.price_per_hour) > 0
            else round(pkg_price / max(pkg_hours, 1.0), 2)
        )
    )
    extra_hours_amount = round(extra_hours * hourly_extra_rate, 2)

    # 3. Zona / distancia y verificación de cobertura
    zone_surcharge = 0.0
    matched_zone_label: str | None = None
    out_of_coverage = False

    configured_zones = list(config.zone_surcharges or [])
    zone = match_zone(configured_zones, city=zone_or_city, address=address, base_city=profile.location_city)
    if zone is not None:
        zone_surcharge = float(zone.get("surcharge") or 0.0)
        matched_zone_label = str(zone.get("zone") or "").strip()

    if matched_zone_label is None and distance_km is not None and distance_km > 0 and config.per_km_rate:
        zone_surcharge = round(float(distance_km) * float(config.per_km_rate), 2)
        matched_zone_label = f"{distance_km:g} km"

    # Detectar si menciona otra ciudad lejana fuera de cobertura
    distant_cities = {
        "lima",
        "trujillo",
        "arequipa",
        "cusco",
        "cuzco",
        "piura",
        "chiclayo",
        "iquitos",
        "tacna",
        "puno",
        "juliaca",
        "tumbes",
        "tarapoto",
        "pucallpa",
        "cajamarca",
        "chimbote",
        "ayacucho",
        "huamanga",
        "huancayo",
        "ica",
        "huaraz",
        "moquegua",
        "ilo",
        "abancay",
        "huanuco",
        "huánuco",
        "huancavelica",
        "cerro de pasco",
        "puerto maldonado",
        "chachapoyas",
        "moyobamba",
        "jaen",
        "jaén",
        "sullana",
        "talara",
        "chincha",
        "pisco",
        "nazca",
        "tingo maria",
        "tingo maría",
        "huacho",
        "barranca",
        "cañete",
        "canete",
    }
    if matched_zone_label is None:
        out_of_coverage = mentions_far_city(
            distant_cities,
            [
                profile.location_city,
                *((profile.details or {}).get("other_cities") or []),
                *[z.get("zone") for z in configured_zones if isinstance(z, dict)],
            ],
            city=zone_or_city,
            address=address,
        )

    # 3b. Anillos concéntricos en el mapa (si el cliente envió coordenadas GPS)
    center_lat = (
        config.coverage_center_lat
        if getattr(config, "coverage_center_lat", None) is not None
        else getattr(profile, "coverage_center_lat", None)
    )
    center_lng = (
        config.coverage_center_lng
        if getattr(config, "coverage_center_lng", None) is not None
        else getattr(profile, "coverage_center_lng", None)
    )
    raw_rings = list(getattr(config, "coverage_rings", None) or []) or list(
        getattr(profile, "coverage_rings", None) or []
    )
    if (
        event_lat is not None
        and event_lng is not None
        and center_lat is not None
        and center_lng is not None
        and raw_rings
    ):
        dist_km = (
            float(driving_distance_km)
            if driving_distance_km is not None and driving_distance_km > 0
            else _haversine_km(float(center_lat), float(center_lng), float(event_lat), float(event_lng))
        )
        eta_suffix = (
            f" · ~{int(driving_duration_minutes)} min en auto"
            if driving_duration_minutes is not None and driving_duration_minutes > 0
            else ""
        )
        sorted_rings = sorted(
            [r for r in raw_rings if isinstance(r, dict) and float(r.get("radius_km") or 0) > 0],
            key=lambda r: float(r["radius_km"]),
        )
        matched_ring = next((r for r in sorted_rings if dist_km <= float(r["radius_km"])), None)
        if matched_ring is not None:
            zone_surcharge = round(float(matched_ring.get("surcharge") or 0.0), 2)
            ring_label = (matched_ring.get("label") or "").strip()
            matched_zone_label = (
                f"{ring_label} ({dist_km:.1f} km{eta_suffix})"
                if ring_label
                else f"Radio hasta {float(matched_ring['radius_km']):g} km ({dist_km:.1f} km{eta_suffix})"
            )
            out_of_coverage = False
        elif sorted_rings:
            out_of_coverage = True

    # 4. Recargo nocturno / madrugada
    night_surcharge = 0.0
    night_amount_cfg = float(config.night_surcharge_amount or 0.0)
    night_start_hour = int(config.night_surcharge_start_hour if config.night_surcharge_start_hour is not None else 23)
    if start_time is not None and night_amount_cfg > 0:
        hr = start_time.hour
        is_night = (hr >= night_start_hour) or (0 <= hr <= 5)
        if is_night:
            night_surcharge = round(night_amount_cfg, 2)

    # 5. Fecha especial
    special = special_date_for(config, event_date)
    special_label = special["name"] if special else None
    subtotal_before_special = pkg_price + extra_hours_amount + zone_surcharge + night_surcharge
    special_date_surcharge = surcharge_for(config, special, subtotal_before_special)

    gross_total = round(subtotal_before_special + special_date_surcharge, 2)

    # 6. Descuento si el cliente regatea (con soporte de Playbook de negociación escalonada)
    discount_applied = 0.0
    negotiation_note: str | None = None
    neg_rules = dict(getattr(config, "negotiation_rules", None) or {})
    stepped_on = bool(neg_rules.get("stepped_discount"))
    discount_round = max(1, int(discount_round or 0))  # pedir rebaja ya es la primera ronda
    if requested_discount:
        max_amt = float(config.max_discount_amount or 0.0)
        max_pct = float(config.max_discount_percent or 0.0)
        pct_amt = round(gross_total * (max_pct / 100.0), 2) if max_pct > 0 else 0.0
        candidates = [d for d in (max_amt, pct_amt) if d > 0]
        full_discount = min(max(candidates), max(0.0, gross_total - 10.0)) if candidates else 0.0

        if stepped_on:
            if neg_rules.get("weekday_only_discount") and event_date is not None and event_date.weekday() >= 4:
                discount_applied = 0.0
                negotiation_note = (
                    "El descuento solo aplica de lunes a jueves. Mantén el precio normal y resalta el valor del show."
                )
            elif discount_round == 1:
                discount_applied = 0.0
                extra_txt = (neg_rules.get("extra_offer_text") or "1 canción especial sin costo adicional").strip()
                if neg_rules.get("offer_extra_before_discount", True):
                    negotiation_note = (
                        f"Primera solicitud de rebaja: NO bajes el precio todavía. Defiende la calidad del show y ofrece «{extra_txt}»."
                    )
                else:
                    negotiation_note = "Primera solicitud de rebaja: defiende el valor del show antes de ofrecer descuento."
            elif discount_round == 2:
                discount_applied = round(full_discount * 0.5, 2)
                cond = " si confirma y reserva hoy" if neg_rules.get("require_same_day_booking", True) else ""
                negotiation_note = (
                    f"Segunda insistencia: ofrece este descuento intermedio (-S/ {discount_applied:.2f}){cond}."
                )
            else:
                discount_applied = full_discount
                negotiation_note = "Último margen disponible: este es el precio final mínimo del músico."
        else:
            discount_applied = full_discount

    final_price = round(max(10.0, gross_total - discount_applied), 2)
    if explicit_price is not None and explicit_price >= 10.0:
        final_price = round(float(explicit_price), 2)

    parts = [f"{pkg_name}: S/ {pkg_price:.2f}"]
    if extra_hours_amount > 0:
        parts.append(f"+{extra_hours:g}h adicional(es): S/ {extra_hours_amount:.2f}")
    if zone_surcharge > 0:
        parts.append(f"Movilidad ({matched_zone_label or 'zona'}): S/ {zone_surcharge:.2f}")
    if night_surcharge > 0:
        parts.append(f"Horario nocturno: S/ {night_surcharge:.2f}")
    if special_date_surcharge > 0 and special_label:
        parts.append(f"Fecha especial ({special_label}): S/ {special_date_surcharge:.2f}")
    if discount_applied > 0:
        parts.append(f"Descuento especial aplicado: -S/ {discount_applied:.2f}")

    return {
        "package_name": pkg_name,
        "members_count": pkg_members,
        # Sin duración pedida por el cliente vale la del paquete cotizado.
        "duration_hours": eff_hours if duration_hours and duration_hours > 0 else pkg_hours,
        "base_price": pkg_price,
        "extra_hours_amount": extra_hours_amount,
        "zone_surcharge": zone_surcharge,
        "matched_zone": matched_zone_label,
        "night_surcharge": night_surcharge,
        "special_date_surcharge": special_date_surcharge,
        "special_date_label": special_label,
        "discount_applied": discount_applied,
        "negotiation_note": negotiation_note,
        "driving_distance_km": driving_distance_km,
        "driving_duration_minutes": driving_duration_minutes,
        "final_price": final_price,
        "out_of_coverage": out_of_coverage,
        "summary": " | ".join(parts) + f" → Total: S/ {final_price:.2f}",
    }


def client_own_booking(
    db: Session,
    *,
    profile: MusicianProfile,
    conversation: AssistantConversation,
    event_date: date,
    start_time: time,
    end_time: time | None = None,
) -> Booking | None:
    """La reserva ya pagada de este mismo cliente que ocupa esa hora: no es un cruce, es su propio show."""
    conditions = []
    link = db.get(BookingLink, conversation.last_booking_link_id) if conversation.last_booking_link_id else None
    if link is not None and link.booking_id:
        conditions.append(Booking.id == link.booking_id)
    phone = normalize_phone(conversation.client_phone) if conversation.client_phone else None
    if phone and conversation.channel == "whatsapp":
        # El número lo certifica WhatsApp. En las reservas puede estar guardado con o sin el código del país.
        written = (phone, f"51{phone}", f"+51{phone}")
        conditions.append(
            Booking.id.in_(
                db.query(BookingLink.booking_id).filter(
                    BookingLink.musician_id == profile.id, BookingLink.client_phone.in_(written), BookingLink.booking_id.isnot(None)
                )
            )
        )
        conditions.append(
            Booking.contractor_id.in_(
                db.query(ContractorProfile.id).join(User, User.id == ContractorProfile.user_id).filter(User.phone.in_(written))
            )
        )
    if not conditions:
        return None

    def interval(day: date, start: time, end: time | None) -> tuple[datetime, datetime]:
        begins = datetime.combine(day, start)
        if end is None or end == start:
            return begins, begins + timedelta(hours=1)
        return begins, datetime.combine(day + timedelta(days=1 if end < start else 0), end)

    wanted_start, wanted_end = interval(event_date, start_time, end_time)
    bookings = (
        db.query(Booking)
        .filter(
            Booking.musician_id == profile.id,
            Booking.status.in_(CONFIRMED_STATUSES),
            Booking.event_date.between(event_date - timedelta(days=1), wanted_end.date()),
            or_(*conditions),
        )
        .all()
    )
    for booking in bookings:
        starts, ends = interval(booking.event_date, booking.start_time, booking.end_time)
        if starts < wanted_end and wanted_start < ends:
            return booking
    return None


def own_booking_message(booking: Booking) -> str:
    return (
        f"Tu reserva del *{_human_date(booking.event_date.isoformat())} a las {format_time(booking.start_time)}* ya está "
        "confirmada ✅. Si necesitas cambiar la fecha o cancelarla, hazlo desde tu reserva en Chivapp. "
        "¿En qué más te ayudo?"
    )


def cheaper_option(
    profile: MusicianProfile, config: MusicianAssistantConfig, *, members_count: int | None, duration_hours: float | None
) -> dict[str, Any] | None:
    """El paquete inmediatamente más económico para la misma duración, o None si el cliente ya tiene el más barato."""

    def price(members: int | None) -> dict[str, Any]:
        return calculate_smart_quote(profile, config, members_count=members, duration_hours=duration_hours)

    current = price(members_count)
    options = []
    for package in list(config.packages or []) or _default_packages_for_profile(profile):
        quote = price(int(package.get("members_count") or 1))
        if quote["final_price"] < current["final_price"]:
            options.append(quote)
    return max(options, key=lambda q: q["final_price"]) if options else None


# Motivo con el que se deriva un chat cuando no se pudo leer el Google Calendar del músico.
CALENDAR_UNVERIFIED = "No se pudo revisar tu Google Calendar. Vuelve a conectarlo desde tu Agenda"


def check_profile_availability_summary(
    db: Session,
    profile: MusicianProfile,
    event_date: date,
    start_time: time,
    end_time: time | None = None,
    config: Any = None,
) -> tuple[bool, str]:
    """Verifica disponibilidad en Chivapp (todos los perfiles + convocatorias) y Google Calendar.

    Si el músico conectó Google Calendar y no se pudo leer, devuelve `(False, CALENDAR_UNVERIFIED)`: no se confirma
    una fecha que podría estar ocupada. Con `config`, tampoco se ofrecen las fechas en que el músico no atiende.
    """
    closed = closed_reason(config, event_date)
    if closed:
        return False, f"Ese día no atendemos ({closed})."
    try:
        assert_musician_available(
            db,
            profile.id,
            event_date,
            start_time,
            end_time=end_time,
        )
    except HTTPException as exc:
        return False, str(exc.detail)

    # También revisar bloques ocupados en Google Calendar si el usuario lo tiene conectado
    user = profile.user or db.get(User, profile.user_id)
    if user is not None:
        try:
            req_start = datetime.combine(event_date, start_time)
            if end_time is None or end_time == start_time:
                req_end = req_start + timedelta(hours=1)
            else:
                # Si termina antes de la hora de inicio, el show acaba al día siguiente.
                req_end = datetime.combine(event_date + timedelta(days=1 if end_time < start_time else 0), end_time)
            rng = CalendarRange(start=event_date, end=req_end.date())
            res = get_busy_blocks(
                user,
                datetime.combine(event_date, time.min),
                datetime.combine(req_end.date() + timedelta(days=1), time.min),
            )
            if getattr(res, "needs_reconnect", False) or getattr(res, "failed", False):
                return False, CALENDAR_UNVERIFIED
            busy = res.busy
            if busy:
                busy = subtract_synced_events(busy, list_calendar_events(db, user, rng))
            for block in busy:
                b_start = datetime.fromisoformat(block["start"]).replace(tzinfo=None)
                b_end = datetime.fromisoformat(block["end"]).replace(tzinfo=None)
                if req_start < b_end and b_start < req_end:
                    return False, "El músico tiene ese horario ocupado en su calendario."
        except Exception:
            logger.exception("No se pudo comprobar el Google Calendar del músico.")
            return False, CALENDAR_UNVERIFIED

    return True, "Disponible"


# --- NLU Extractor (Español Perú + Gemini Interactions API) ---

_WEEKDAY_MAP = {
    "lunes": 0,
    "martes": 1,
    "miercoles": 2,
    "miércoles": 2,
    "jueves": 3,
    "viernes": 4,
    "sabado": 5,
    "sábado": 5,
    "domingo": 6,
}

_MONTH_MAP = {
    "enero": 1,
    "febrero": 2,
    "marzo": 3,
    "abril": 4,
    "mayo": 5,
    "junio": 6,
    "julio": 7,
    "agosto": 8,
    "setiembre": 9,
    "septiembre": 9,
    "octubre": 10,
    "noviembre": 11,
    "diciembre": 12,
}

_EVENT_TYPES_KEYWORDS = [
    ("quinceañero", "Quinceañero"),
    ("quinceanero", "Quinceañero"),
    ("15 años", "Quinceañero"),
    ("cumpleaños", "Cumpleaños"),
    ("cumpleanos", "Cumpleaños"),
    ("cumple", "Cumpleaños"),
    ("serenata", "Serenata"),
    ("matrimonio", "Matrimonio / Boda"),
    ("boda", "Matrimonio / Boda"),
    ("aniversario", "Aniversario"),
    ("bautizo", "Bautizo"),
    ("graduación", "Graduación"),
    ("graduacion", "Graduación"),
    ("corporativo", "Evento corporativo"),
    ("empresa", "Evento corporativo"),
    ("inauguración", "Inauguración"),
    ("inauguracion", "Inauguración"),
    ("pedida de mano", "Pedida de mano"),
]


_SPOKEN_NUMBERS_MAP = [
    (r"\bdos\s+mil\b", "2000"),
    (r"\bmil\s+quinientos\b", "1500"),
    (r"\bmil\s+doscientos\b", "1200"),
    (r"\bmil\b", "1000"),
    (r"\bnovecientos\b", "900"),
    (r"\bochocientos\b", "800"),
    (r"\bsetecientos\b", "700"),
    (r"\bseiscientos\b", "600"),
    (r"\bquinientos\b", "500"),
    (r"\bcuatrocientos\b", "400"),
    (r"\btrescientos\b", "300"),
    (r"\bdoscientos\b", "200"),
    (r"\bcien\b", "100"),
]

_SPOKEN_SMALL_NUMBERS = {
    "una": 1,
    "uno": 1,
    "un": 1,
    "dos": 2,
    "tres": 3,
    "cuatro": 4,
    "cinco": 5,
    "seis": 6,
    "siete": 7,
    "ocho": 8,
    "nueve": 9,
    "diez": 10,
    "once": 11,
    "doce": 12,
}

_PERU_CITIES_REGEX = (
    r"huamanga|ayacucho|san\s+juan\s+bautista|carmen\s+alto|jes[uú]s\s+nazareno|andahuaylas|huanta|quinua|"
    r"miraflores|surco|santiago\s+de\s+surco|san\s+isidro|la\s+molina|san\s+borja|barranco|lince|"
    r"jes[uú]s\s+mar[ií]a|magdalena|pueblo\s+libre|san\s+miguel|chorrillos|ate|santa\s+anita|los\s+olivos|"
    r"comas|independencia|san\s+mart[ií]n\s+de\s+porres|san\s+juan\s+de\s+lurigancho|san\s+juan\s+de\s+miraflores|"
    r"villa\s+mar[ií]a\s+del\s+triunfo|villa\s+el\s+salvador|bre[ñn]a|la\s+victoria|r[ií]mac|el\s+agustino|"
    r"puente\s+piedra|carabayllo|lur[ií]n|pachac[aá]mac|cieneguilla|chaclacayo|chosica|ventanilla|"
    r"lima|callao|cusco|arequipa|trujillo|huancayo|piura|chiclayo|ica|tacna|puno|cajamarca|chimbote|"
    r"iquitos|tarapoto|pucallpa|hu[aá]nuco|tumbes|moquegua|abancay|juliaca|chincha|ca[ñn]ete|huacho|huaraz"
)


def _normalize_spoken_numbers(text: str) -> str:
    res = text
    for pattern, repl in _SPOKEN_NUMBERS_MAP:
        res = re.sub(pattern, repl, res, flags=re.IGNORECASE)
    # Convertir horas habladas seguidas de meridiano ("a las ocho de la noche" -> "a las 8 de la noche")
    for word, num in _SPOKEN_SMALL_NUMBERS.items():
        res = re.sub(
            rf"\b{word}\b(?=\s*(?:am|pm|a\.m\.|p\.m\.|de\s+la\s+(?:noche|tarde|ma[ñn]ana|madrugada)|horas?|hr|hrs|integrantes|m[uú]sicos|mariachis))",
            str(num),
            res,
            flags=re.IGNORECASE,
        )
    return res


def _parse_hour_meridiem(hr_str: str, mn_str: str | None, mer_str: str | None) -> str | None:
    hr = int(hr_str)
    mn = int(mn_str or 0)
    mer = (mer_str or "").lower()
    if any(k in mer for k in ("pm", "p.m", "noche", "tarde")) and hr < 12:
        hr += 12
    elif any(k in mer for k in ("am", "a.m", "madrugada", "mañana", "manana")) and hr == 12:
        hr = 0
    if 0 <= hr <= 23 and 0 <= mn <= 59:
        return f"{hr:02d}:{mn:02d}"
    return None


def _extract_fields_heuristic(text: str, today: date | None = None) -> dict[str, Any]:
    """Extrae fecha, hora, duración, integrantes, evento, dirección, cliente, teléfono y precio desde texto en español."""
    base_today = today or get_lima_now().date()
    raw = _normalize_spoken_numbers((text or "").strip())
    lower = raw.lower()
    out: dict[str, Any] = {}

    # 1. Fecha (ISO YYYY-MM-DD, DD/MM/YYYY, "22 de noviembre", "mañana", "este sábado", etc.)
    iso_match = re.search(r"\b(20\d{2})-(\d{2})-(\d{2})\b", lower)
    slash_match = re.search(r"\b(\d{1,2})[/-](\d{1,2})(?:[/-](20\d{2}|\d{2}))?\b", lower)
    named_date_match = re.search(
        r"\b(\d{1,2})\s+(?:de\s+)?(enero|febrero|marzo|abril|mayo|junio|julio|agosto|setiembre|septiembre|octubre|noviembre|diciembre)(?:\s+del?\s+(20\d{2}))?\b",
        lower,
    )
    weekday_num_match = re.search(
        r"\b(lunes|martes|mi[eé]rcoles|jueves|viernes|s[aá]bado|domingo)\s+(\d{1,2})(?!\s*(?:am|pm|de la|horas|:))\b",
        lower,
    )

    if iso_match:
        try:
            out["event_date"] = date(int(iso_match.group(1)), int(iso_match.group(2)), int(iso_match.group(3))).isoformat()
        except ValueError:
            pass
    elif named_date_match:
        day_num = int(named_date_match.group(1))
        month_num = _MONTH_MAP[named_date_match.group(2)]
        year_num = int(named_date_match.group(3)) if named_date_match.group(3) else base_today.year
        try:
            cand = date(year_num, month_num, day_num)
            if cand < base_today and not named_date_match.group(3):
                cand = date(year_num + 1, month_num, day_num)
            out["event_date"] = cand.isoformat()
        except ValueError:
            pass
    elif slash_match:
        d_num, m_num = int(slash_match.group(1)), int(slash_match.group(2))
        y_raw = slash_match.group(3)
        y_num = (2000 + int(y_raw) if len(y_raw) == 2 else int(y_raw)) if y_raw else base_today.year
        try:
            out["event_date"] = date(y_num, m_num, d_num).isoformat()
        except ValueError:
            pass
    elif weekday_num_match:
        day_num = int(weekday_num_match.group(2))
        try:
            cand = date(base_today.year, base_today.month, day_num)
            if cand < base_today:
                next_month = 1 if base_today.month == 12 else base_today.month + 1
                next_year = base_today.year + 1 if base_today.month == 12 else base_today.year
                cand = date(next_year, next_month, day_num)
            out["event_date"] = cand.isoformat()
        except ValueError:
            pass
    elif "pasado mañana" in lower or "pasado manana" in lower:
        out["event_date"] = (base_today + timedelta(days=2)).isoformat()
    elif "mañana" in lower or "manana" in lower:
        # Evitar confundir "en la mañana" con el día "mañana"
        if not re.search(r"\b(de|por|en)\s+la\s+ma[ñn]ana\b", lower):
            out["event_date"] = (base_today + timedelta(days=1)).isoformat()
    elif re.search(r"\bhoy\b", lower):
        out["event_date"] = base_today.isoformat()
    else:
        for w_name, w_idx in _WEEKDAY_MAP.items():
            if re.search(rf"\b{w_name}\b", lower):
                days_ahead = (w_idx - base_today.weekday()) % 7
                if days_ahead == 0:
                    days_ahead = 7
                out["event_date"] = (base_today + timedelta(days=days_ahead)).isoformat()
                break

    # Si dice un día de la semana y una fecha que no coinciden («sábado 20 de noviembre» cuando el 20 cae viernes),
    # no se adivina: se guarda el conflicto para preguntarle cuál quiso decir.
    spoken_weekday = re.search(r"\b(lunes|martes|mi[eé]rcoles|jueves|viernes|s[aá]bado|domingo)\b", lower)
    if spoken_weekday and out.get("event_date") and (named_date_match or weekday_num_match or iso_match or slash_match):
        weekday_idx = _WEEKDAY_MAP[spoken_weekday.group(1)]
        said_date = date.fromisoformat(out["event_date"])
        if said_date.weekday() != weekday_idx:
            out["date_conflict"] = {"weekday": spoken_weekday.group(1), "date": out.pop("event_date")}

    # 2. Hora o rango de horas (ej. "de 8pm a 10pm", "de 8 a 10 pm", "10 pm", "a las 22:00", "a las 11 de la noche")
    mer_pat = r"(?:am|pm|a\.m\.|p\.m\.|de\s+la\s+noche|de\s+la\s+tarde|de\s+la\s+ma[ñn]ana|de\s+la\s+madrugada)"
    range_match = re.search(
        rf"\bde\s+(\d{{1,2}})(?::(\d{{2}}))?\s*({mer_pat})?\s*(?:a|hasta(?:\s+las)?|-)\s*(\d{{1,2}})(?::(\d{{2}}))?\s*({mer_pat})?\b",
        lower,
    )
    time_match = re.search(
        rf"\b(?:a\s+las\s+)?(\d{{1,2}})(?::(\d{{2}}))?\s*({mer_pat})\b",
        lower,
    )
    time_24_match = re.search(r"\b(?:a\s+las\s+)?([01]?\d|2[0-3]):([0-5]\d)\b", lower)

    if range_match and (range_match.group(3) or range_match.group(6) or range_match.group(2) or range_match.group(5)):
        mer1 = range_match.group(3) or range_match.group(6) or "pm"
        mer2 = range_match.group(6) or range_match.group(3) or "pm"
        st_parsed = _parse_hour_meridiem(range_match.group(1), range_match.group(2), mer1)
        et_parsed = _parse_hour_meridiem(range_match.group(4), range_match.group(5), mer2)
        if st_parsed:
            out["start_time"] = st_parsed
        if et_parsed:
            out["end_time"] = et_parsed
    elif time_match:
        st_parsed = _parse_hour_meridiem(time_match.group(1), time_match.group(2), time_match.group(3))
        if st_parsed:
            out["start_time"] = st_parsed
    elif time_24_match:
        hr = int(time_24_match.group(1))
        mn = int(time_24_match.group(2))
        out["start_time"] = f"{hr:02d}:{mn:02d}"

    # 3. Duración en horas
    if "media hora" in lower or "30 min" in lower:
        out["duration_hours"] = 0.5
    else:
        dur_match = re.search(r"\b(?:por\s+)?(\d+(?:\.\d+)?)\s*(?:hora|horas|hr|hrs|h)\b", lower)
        if dur_match:
            val = float(dur_match.group(1))
            if 0.5 <= val <= 12:
                out["duration_hours"] = val

    if out.get("start_time") and out.get("duration_hours") and not out.get("end_time"):
        try:
            st_parts = [int(x) for x in out["start_time"].split(":")]
            st_dt = datetime.combine(base_today, time(st_parts[0], st_parts[1]))
            end_dt = st_dt + timedelta(minutes=int(round(float(out["duration_hours"]) * 60)))
            out["end_time"] = end_dt.time().strftime("%H:%M")
        except Exception:
            pass
    elif out.get("start_time") and out.get("end_time") and not out.get("duration_hours"):
        try:
            st_parts = [int(x) for x in out["start_time"].split(":")]
            et_parts = [int(x) for x in out["end_time"].split(":")]
            st_dt = datetime.combine(base_today, time(st_parts[0], st_parts[1]))
            et_dt = datetime.combine(base_today, time(et_parts[0], et_parts[1]))
            if et_dt <= st_dt:
                et_dt += timedelta(days=1)
            diff_hrs = round((et_dt - st_dt).total_seconds() / 3600.0, 2)
            if 0.5 <= diff_hrs <= 12:
                out["duration_hours"] = diff_hrs
        except Exception:
            pass

    # 4. Cantidad de integrantes
    mem_match = re.search(r"\b(\d{1,2})\s*(?:integrantes|m[uú]sicos|mariachis|personas\s+en\s+escena)\b", lower)
    if mem_match:
        out["members_count"] = int(mem_match.group(1))

    # Invitados del evento (distinto de los integrantes del show): sirve para derivar eventos grandes al músico.
    guests_match = re.search(r"\b(\d{2,4})\s*(?:invitados|asistentes|personas)\b(?!\s+en\s+escena)", lower)
    if guests_match:
        out["guests_count"] = int(guests_match.group(1))

    # 5. Tipo de evento
    for kw, label in _EVENT_TYPES_KEYWORDS:
        if kw in lower:
            out["event_type"] = label
            break

    # 6. Dirección, coordenadas GPS (WhatsApp / Google Maps) y ciudad/distrito
    coord_url_match = re.search(
        r"(?:!3d(-?\d{1,2}\.\d{3,})!4d(-?\d{1,3}\.\d{3,})|(?:[?&](?:q|query|ll|center|daddr)=|@)(-?\d{1,2}\.\d{3,})\s*,\s*\+?(-?\d{1,3}\.\d{3,})|(?<!\d)(-?\d{1,2}\.\d{4,})\s*,\s*\+?(-?\d{1,3}\.\d{4,})(?!\d))",
        raw,
        flags=re.IGNORECASE,
    )
    if coord_url_match:
        c_lat = coord_url_match.group(1) or coord_url_match.group(3) or coord_url_match.group(5)
        c_lng = coord_url_match.group(2) or coord_url_match.group(4) or coord_url_match.group(6)
        try:
            lat_f = float(c_lat)
            lng_f = float(c_lng)
            if -90.0 <= lat_f <= 90.0 and -180.0 <= lng_f <= 180.0:
                out["location_reference"] = f"{lat_f:.6f},{lng_f:.6f}"
        except Exception:
            pass

    addr_match = re.search(
        r"\b((?:jr\.?|jir[oó]n|av\.?|avenida|calle|ca\.?|psje\.?|pje\.?|pasaje|prol\.?|prolongaci[oó]n|urb\.?|urbanizaci[oó]n|asoc\.?|mz\.?|local|sal[oó]n|salon|club| quinta)\s+[^,.;\n]{3,80})",
        raw,
        flags=re.IGNORECASE,
    )
    if addr_match:
        cand_addr = addr_match.group(1).strip(" .,")
        # Cortar sufijos como "por S/ 800", "por 800 soles", "pidió ...", "para ...", "a las ..."
        cand_addr = re.split(
            r"\s+(?:por\s+(?:s/?\.?\s*\d|\d)|(?:\b(?:precio|quedamos|acordamos|pidi[oó]|quiere|canciones|repertorio|cliente|celular|tel[eé]fono)\b)|\ba\s+las\s+\d|\bde\s+\d{1,2}\s*(?:am|pm|:))",
            cand_addr,
            maxsplit=1,
            flags=re.IGNORECASE,
        )[0].strip(" .,")
        out["location_address"] = cand_addr

    city_match = re.search(
        rf"\b(?:distrito\s+de\s+|en\s+)({_PERU_CITIES_REGEX})\b",
        lower,
    )
    if city_match:
        out["location_city"] = city_match.group(1).strip().title()
        if out.get("location_address"):
            city_in_addr = re.search(rf"\b(\d{{1,5}})\s+{re.escape(city_match.group(1))}\s*$", out["location_address"], flags=re.IGNORECASE)
            if city_in_addr:
                out["location_address"] = out["location_address"][: city_in_addr.end(1)].strip(" .,-")
    elif out.get("location_address"):
        city_after_num = re.search(
            rf"\b(\d{{1,5}})\s+({_PERU_CITIES_REGEX})\s*$",
            out["location_address"],
            flags=re.IGNORECASE,
        )
        if city_after_num:
            out["location_city"] = city_after_num.group(2).strip().title()
            out["location_address"] = out["location_address"][: city_after_num.end(1)].strip(" .,-")
        elif addr_match:
            # «Jr Lima 450, Comas»: lo que sigue a la dirección tras una coma es el distrito.
            tail = re.match(r"\s*,\s*([A-Za-zÁÉÍÓÚÑáéíóúñ ]{3,40}?)\s*(?:[,.;\n]|$)", raw[addr_match.end(1) :])
            if tail and tail.group(1).split()[0].lower() not in _NOT_A_PLACE_WORDS:
                out["location_city"] = tail.group(1).strip().title()

    # 6b. Coordenadas GPS (pin de WhatsApp o enlace de Google Maps)
    coords_match = re.search(
        r"(?:[?&](?:q|ll)=|@)(-?\d{1,2}\.\d{3,8})\s*,\s*(-?\d{1,3}\.\d{3,8})",
        raw,
    )
    if coords_match:
        lat_v = float(coords_match.group(1))
        lng_v = float(coords_match.group(2))
        if -90.0 <= lat_v <= 90.0 and -180.0 <= lng_v <= 180.0:
            out["event_lat"] = lat_v
            out["event_lng"] = lng_v

    # 7. Teléfono (Perú 9 dígitos o internacional) y DNI/RUC
    phone_match = re.search(r"(?:\+?51\s*)?(9\d{2}[\s-]?\d{3}[\s-]?\d{3})\b", raw)
    if phone_match:
        out["client_phone"] = re.sub(r"[\s-]", "", phone_match.group(1))

    dni_match = re.search(r"\b(?:dni|documento|ruc)\s*[:#-]?\s*(\d{8}|\d{11})\b", lower)
    if dni_match:
        out["client_document_number"] = dni_match.group(1)

    # 8. Correo electrónico
    email_match = re.search(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b", raw)
    if email_match:
        out["client_email"] = email_match.group(0).lower()

    # 9. Nombre del cliente ("cerré con Carlos", "para María López", "a nombre de Juan", "cliente Pedro")
    name_match = re.search(
        r"(?:cerr[eé]\s+con|qued[eé]\s+con|acord[eé]\s+con|trato\s+con|a\s+nombre\s+de|cliente\s*[:=-]?|se\s+llama|"
        r"para\s+(?:el\s+sr\.?|la\s+sra\.?|don|do[ñn]a)|"
        r"para(?=\s+(?!un\b|una\b|el\b|la\b|los\b|las\b|mi\b|hoy\b|ma[ñn]ana\b|este\b|esta\b|cotizar\b|saber\b|preguntar\b|\d))|"
        r"mi\s+nombre\s+es|soy)\s+([A-ZÁÉÍÓÚÑa-záéíóúñ]+(?:\s+[A-ZÁÉÍÓÚÑa-záéíóúñ]+){0,3})",
        raw,
        flags=re.IGNORECASE,
    )
    if name_match:
        candidate_name = name_match.group(1).strip(" .,()")
        stop_words = {
            "para", "por", "el", "la", "los", "las", "un", "una", "en", "con", "de", "del",
            "celular", "cel", "telefono", "teléfono", "whatsapp", "correo", "dni", "ruc",
            "cumpleaños", "cumpleanos", "cumple", "boda", "matrimonio", "serenata", "aniversario",
            "quinceañero", "quinceanero", "evento", "mañana", "manana", "hoy", "sábado", "sabado",
            "domingo", "viernes", "lunes", "martes", "miércoles", "miercoles", "jueves",
        }
        name_words = []
        for w in candidate_name.split():
            clean_w = w.strip(" .,():;-")
            if not clean_w or clean_w.lower() in stop_words or any(ch.isdigit() for ch in clean_w):
                break
            name_words.append(clean_w)
        if name_words:
            out["client_fullname"] = " ".join(name_words).title()

    # 10. Precio explícito (ej. "S/ 480", "500 soles", "por S/ 800", "quedamos en 450", "por 800")
    price_match = re.search(
        r"(?:s/\.?\s*(\d{2,5}(?:\.\d{1,2})?)|(\d{2,5}(?:\.\d{1,2})?)\s*(?:soles|pen)|"
        r"(?:quedamos\s+en|acordamos\s+en|precio(?:\s+de)?|costo(?:\s+de)?|cobr[eé]|pag[oó]|depositaron|por)\s*(?:s/\.?\s*)?(\d{2,5}(?:\.\d{1,2})?)\b)",
        lower,
    )
    if price_match:
        val_str = price_match.group(1) or price_match.group(2) or price_match.group(3)
        if val_str:
            val_num = float(val_str)
            if 10.0 <= val_num <= 50000.0:
                out["price"] = val_num

    # 10b. Canciones / repertorio pedido / notas para la banda
    rep_match = re.search(
        r"(?:pidi[oó]|quiere\s+que\s+toquemos|canciones(?:\s+pedidas)?|repertorio|temas(?:\s+pedidos)?|notas?)\s*[:=-]?\s*([^.;\n]{3,160})",
        raw,
        flags=re.IGNORECASE,
    )
    if rep_match:
        rep_text = rep_match.group(1).strip(" .,")
        if rep_text:
            out["event_description"] = f"Pedido del cliente: {rep_text}"

    # 11. Detección de regateo / solicitud de descuento
    if any(
        k in lower
        for k in (
            "descuento",
            "rebaja",
            "último precio",
            "ultimo precio",
            "déjame en",
            "dejame en",
            "más cómodo",
            "mas comodo",
        )
    ):
        out["requested_discount"] = True
    # «¿Hay algo menos?» suele pedir un formato más chico, no un descuento: primero se ofrece el paquete más barato.
    elif re.search(
        r"\b(algo menos|menos costos|más barat|mas barat|más económic|mas economic|más accesible|mas accesible"
        r"|otra opci[oó]n m[aá]s|algo m[aá]s econ)",
        lower,
    ):
        out["asked_cheaper"] = True

    return out


def _build_generate_content_fallback_payload(
    *,
    system_instruction: str,
    user_content: list[dict[str, Any]] | str,
    response_schema: dict[str, Any] | None = None,
) -> dict[str, Any]:
    parts: list[dict[str, Any]] = []
    if isinstance(user_content, str):
        parts.append({"text": user_content})
    elif isinstance(user_content, list):
        for turn in user_content:
            for item in turn.get("content") or []:
                if item.get("type") == "audio" and item.get("data"):
                    parts.append(
                        {
                            "inline_data": {
                                "mime_type": item.get("mime_type") or "audio/webm",
                                "data": item["data"],
                            }
                        }
                    )
                elif item.get("type") == "text" and item.get("text"):
                    parts.append({"text": item["text"]})
    if not parts:
        parts.append({"text": "Extrae los datos solicitados."})

    gen_config: dict[str, Any] = {"temperature": 0.1}
    if response_schema is not None:
        gen_config["responseMimeType"] = "application/json"

    return {
        "system_instruction": {"parts": [{"text": system_instruction}]},
        "contents": [{"role": "user", "parts": parts}],
        "generationConfig": gen_config,
    }


def _call_gemini_interaction(
    *,
    system_instruction: str,
    user_content: list[dict[str, Any]] | str,
    response_schema: dict[str, Any] | None = None,
    model: str | None = None,
    usage_db: Session | None = None,
    usage_user_id: Any = None,
    has_audio: bool = False,
    usage_channel: str = "whatsapp",
) -> dict[str, Any] | None:
    """Llama a Gemini Interactions API (`POST /v1beta/interactions` con `gemini-3.8-flash`) y, si la clave
    estándar de Google AI Studio no tiene habilitado `/v1beta/interactions`, hace fallback automático a
    `POST /v1beta/models/{GEMINI_FALLBACK_MODEL}:generateContent`.

    Chivapp paga cada llamada, así que antes se descuenta del cupo del músico y del tope global
    (`assistant_usage`). Sin `usage_db` y `usage_user_id` no se llama al modelo (falla cerrado).
    Si el cupo está agotado lanza `AssistantQuotaExceeded`.
    """
    api_key = (getattr(settings, "GEMINI_API_KEY", None) or "").strip()
    if not api_key:
        return None
    if usage_db is None or usage_user_id is None:
        logger.error("Llamada al modelo sin contexto de cupo: se descarta.")
        return None
    if not consume_ai_call(usage_db, usage_user_id, audio=has_audio, channel=usage_channel):
        raise AssistantQuotaExceeded("audio" if has_audio else ("sim" if usage_channel == "simulator" else "ai"))

    target_model = model or getattr(settings, "GEMINI_MODEL", "gemini-3.8-flash") or "gemini-3.8-flash"
    payload: dict[str, Any] = {
        "model": target_model,
        "system_instruction": system_instruction,
        "input": user_content,
        "store": False,
        # Razonamiento bajo: cada token de razonamiento se cobra como salida y aquí no aporta.
        "generation_config": {"thinking_level": "low"},
    }
    if response_schema is not None:
        payload["response_format"] = [
            {
                "type": "json_schema",
                "json_schema": response_schema,
            }
        ]

    try:
        with httpx.Client(timeout=18.0) as client:
            resp = client.post(
                "https://generativelanguage.googleapis.com/v1beta/interactions",
                headers={
                    "x-goog-api-key": api_key,
                    "Api-Revision": "2026-05-20",
                    "Content-Type": "application/json",
                },
                json=payload,
            )
            if resp.status_code < 400:
                data = resp.json()
                output_text = data.get("output_text")
                if not output_text:
                    steps = data.get("steps") or []
                    text_parts: list[str] = []
                    for step in steps:
                        if step.get("type") == "model_output":
                            for item in step.get("content") or []:
                                if item.get("type") == "text" and item.get("text"):
                                    text_parts.append(item["text"])
                    output_text = "\n".join(text_parts).strip()
                return {"output_text": output_text, "raw": data}

            logger.warning("Gemini Interactions API status=%s body=%s; intentando generateContent fallback", resp.status_code, resp.text[:200])
            fallback_payload = _build_generate_content_fallback_payload(
                system_instruction=system_instruction,
                user_content=user_content,
                response_schema=response_schema,
            )
            fb_resp = client.post(
                f"https://generativelanguage.googleapis.com/v1beta/models/{settings.GEMINI_FALLBACK_MODEL}:generateContent",
                headers={
                    "x-goog-api-key": api_key,
                    "Content-Type": "application/json",
                },
                json=fallback_payload,
            )
            if fb_resp.status_code >= 400:
                logger.warning("Gemini generateContent fallback status=%s body=%s", fb_resp.status_code, fb_resp.text[:200])
                return None
            fb_data = fb_resp.json()
            candidates = fb_data.get("candidates") or []
            fb_parts: list[str] = []
            for cand in candidates:
                content = cand.get("content") or {}
                for part in content.get("parts") or []:
                    if part.get("text"):
                        fb_parts.append(part["text"])
            return {"output_text": "\n".join(fb_parts).strip(), "raw": fb_data}
    except Exception as exc:
        logger.warning("Fallo al invocar Gemini API: %s", exc)
        return None


def extract_booking_fields_from_text_or_audio(
    *,
    text: str | None = None,
    audio_base64: str | None = None,
    audio_mime_type: str = "audio/webm",
    usage_db: Session | None = None,
    usage_user_id: Any = None,
    usage_channel: str = "whatsapp",
) -> dict[str, Any]:
    """Extrae los campos de una reserva/contrata desde un audio o texto (del cliente o dictado por el músico).

    Con audio, si el músico agotó su cupo lanza `AssistantQuotaExceeded` (sin el modelo no se puede transcribir).
    Con solo texto, sin cupo se usa el extractor por reglas.
    """
    today_iso = get_lima_now().date().isoformat()
    clean_b64 = None
    if audio_base64:
        clean_b64 = audio_base64.strip()
        if "," in clean_b64 and clean_b64.startswith("data:"):
            header, clean_b64 = clean_b64.split(",", 1)
            mime_match = re.match(r"data:([^;]+);base64", header)
            if mime_match:
                audio_mime_type = mime_match.group(1)

    schema = {
        "name": "booking_extraction",
        "schema": {
            "type": "object",
            "properties": {
                "transcript": {"type": ["string", "null"]},
                "price": {"type": ["number", "null"]},
                "event_date": {"type": ["string", "null"], "description": "YYYY-MM-DD"},
                "start_time": {"type": ["string", "null"], "description": "HH:MM (24h)"},
                "end_time": {"type": ["string", "null"], "description": "HH:MM (24h)"},
                "event_type": {"type": ["string", "null"]},
                "location_address": {"type": ["string", "null"]},
                "location_city": {"type": ["string", "null"]},
                "location_reference": {"type": ["string", "null"]},
                "client_fullname": {"type": ["string", "null"]},
                "client_phone": {"type": ["string", "null"]},
                "client_email": {"type": ["string", "null"]},
                "client_document_number": {"type": ["string", "null"]},
                "event_description": {"type": ["string", "null"]},
            },
        },
    }

    content_items: list[dict[str, Any]] = []
    if clean_b64:
        content_items.append(
            {
                "type": "audio",
                "data": clean_b64,
                "mime_type": audio_mime_type or "audio/webm",
            }
        )
    if text and text.strip():
        content_items.append({"type": "text", "text": text.strip()})
    else:
        content_items.append(
            {
                "type": "text",
                "text": "Transcribe el audio y extrae todos los datos del contrato/evento en JSON.",
            }
        )

    try:
        gemini_res = _call_gemini_interaction(
            system_instruction=(
                f"Hoy en Perú (America/Lima) es {today_iso}. Eres un extractor de datos de reservas musicales para Chivapp. "
                "Extrae del texto o audio los campos del evento en formato JSON válido según el esquema."
            ),
            user_content=[{"type": "user_input", "content": content_items}],
            response_schema=schema,
            usage_db=usage_db,
            usage_user_id=usage_user_id,
            has_audio=bool(clean_b64),
            usage_channel=usage_channel,
        )
    except AssistantQuotaExceeded:
        if clean_b64:
            raise
        gemini_res = None

    extracted: dict[str, Any] = {}
    if gemini_res and gemini_res.get("output_text"):
        try:
            extracted = json.loads(gemini_res["output_text"])
        except Exception:
            pass

    # Combinar con el extractor heurístico para garantizar cobertura total (especialmente en tests o sin API key)
    source_text = (extracted.get("transcript") or text or "").strip()
    heuristic = _extract_fields_heuristic(source_text)
    merged: dict[str, Any] = {"transcript": extracted.get("transcript") or (text.strip() if text else None)}
    for key in (
        "price",
        "event_date",
        "start_time",
        "end_time",
        "event_type",
        "location_address",
        "location_city",
        "location_reference",
        "client_fullname",
        "client_phone",
        "client_email",
        "client_document_number",
        "event_description",
    ):
        val = extracted.get(key)
        if val in (None, ""):
            val = heuristic.get(key)
        merged[key] = val

    return merged


BLOCKED_REASON = "Número en tu lista de bloqueados"
# Motivo con el que se guardaban los chats bloqueados antes de unificar el estado.
LEGACY_BLOCKED_REASON = "Contacto agregado a tu lista de números excluidos"
# Estados en los que el asistente no escribe en WhatsApp hasta que el músico lo reactive (o venza su pausa).
SILENT_STATUSES = ("paused_by_musician", "needs_musician")


def should_ignore_incoming_message(
    db: Session,
    *,
    user: User,
    channel: MusicianWhatsAppChannel,
    client_phone: str | None,
    message_text: str,
    is_new_conversation: bool,
) -> tuple[bool, str | None]:
    """El asistente responde a todos, salvo a las personas que el músico bloqueó en Chivapp.

    Los integrantes de la agrupación solo se saltan si el músico encendió ese ajuste (apagado por defecto).
    """
    # Todo lo que se sabe de quien escribe: basta con que un dato suyo esté bloqueado.
    incoming = address_keys(db, user.id, client_phone)

    # 1. Personas que el músico bloqueó
    if incoming & blocked_keys(channel):
        return True, BLOCKED_REASON

    # 2. Integrantes registrados en cualquiera de sus agrupaciones
    if channel.ignore_ensemble_members and incoming:
        members = (
            db.query(EnsembleMember)
            .filter(
                EnsembleMember.leader_user_id == user.id,
                EnsembleMember.status.in_([EnsembleMemberStatus.invited, EnsembleMemberStatus.active]),
            )
            .all()
        )
        for m in members:
            if m.phone and normalize_phone(m.phone) in incoming:
                return True, f"Es integrante de tu agrupación ({m.fullname})"

    return False, None


def resolve_profile_for_conversation(
    db: Session,
    user: User,
    *,
    requested_profile_id=None,
    message_text: str | None = None,
    published_only: bool = False,
) -> MusicianProfile:
    """Resuelve qué perfil del músico atiende la conversación (soporta múltiples perfiles por persona).

    `published_only`: un cliente real no se queda con un perfil sin publicar si el músico tiene otro publicado.
    """
    profiles = list_user_profiles(db, user)
    if not profiles:
        raise HTTPException(status_code=400, detail="No tienes perfiles de músico creados.")

    if requested_profile_id:
        for p in profiles:
            if str(p.id) == str(requested_profile_id) and (not published_only or p.status == ProfileStatus.published):
                return p

    published = [p for p in profiles if p.status == ProfileStatus.published]
    candidates = published or profiles

    if message_text and len(candidates) > 1:
        lower = message_text.lower()
        for p in candidates:
            if p.stage_name and p.stage_name.lower() in lower:
                return p
            for g in (p.genres or []):
                if g and g.lower() in lower:
                    return p
            for inst in (p.instruments or []):
                if inst and inst.lower() in lower:
                    return p

    for p in candidates:
        if p.is_primary:
            return p
    return candidates[0]


def _create_or_update_prefilled_booking_link(
    db: Session,
    *,
    profile: MusicianProfile,
    conversation: AssistantConversation,
    extracted: dict[str, Any],
    quote: dict[str, Any],
    source: str,
) -> BookingLink:
    """Crea o actualiza el BookingLink pre-llenado con todos los datos recolectados en la conversación."""
    ev_date = date.fromisoformat(extracted["event_date"])
    st_parts = [int(x) for x in str(extracted["start_time"]).split(":")[:2]]
    st_time = time(st_parts[0], st_parts[1])

    # Si el cliente no dijo la hora de fin, sale de la duración (la que pidió o la del paquete cotizado).
    end_time_val = parse_time(extracted.get("end_time")) or end_time_for(
        st_time, extracted.get("duration_hours") or quote.get("duration_hours")
    )

    description_lines = [quote.get("summary") or f"Show con {profile.stage_name}"]
    if extracted.get("requested_repertoire"):
        description_lines.append(f"Canciones solicitadas: {extracted['requested_repertoire']}")

    existing_link = (
        db.get(BookingLink, conversation.last_booking_link_id)
        if conversation.last_booking_link_id
        else None
    )
    if existing_link and existing_link.status == BookingLinkStatus.active:
        link = existing_link
        link.price = Decimal(str(quote["final_price"]))
        link.event_date = ev_date
        link.start_time = st_time
        link.end_time = end_time_val
        link.event_type = str(extracted.get("event_type") or "Evento musical")[:120]
        link.location_address = str(extracted.get("location_address") or "")[:300]
        link.location_city = str(extracted.get("location_city") or profile.location_city or "")[:120] or None
        link.location_reference = str(extracted.get("location_reference") or "")[:255] or None
        link.client_fullname = str(extracted.get("client_fullname") or conversation.client_name or "")[:120] or None
        link.client_phone = str(extracted.get("client_phone") or conversation.client_phone or "")[:40] or None
        link.client_email = str(extracted.get("client_email") or "")[:160] or None
        link.event_description = "\n".join(description_lines)
        link.expires_at = datetime.utcnow() + timedelta(hours=24)
    else:
        link = BookingLink(
            token=secrets.token_urlsafe(16),
            musician_id=profile.id,
            price=Decimal(str(quote["final_price"])),
            event_date=ev_date,
            start_time=st_time,
            end_time=end_time_val,
            event_type=str(extracted.get("event_type") or "Evento musical")[:120],
            location_address=str(extracted.get("location_address") or "")[:300],
            location_city=str(extracted.get("location_city") or profile.location_city or "")[:120] or None,
            location_reference=str(extracted.get("location_reference") or "")[:255] or None,
            client_fullname=str(extracted.get("client_fullname") or conversation.client_name or "")[:120] or None,
            client_phone=str(extracted.get("client_phone") or conversation.client_phone or "")[:40] or None,
            client_email=str(extracted.get("client_email") or "")[:160] or None,
            event_description="\n".join(description_lines),
            source=source,
            status=BookingLinkStatus.active,
            expires_at=datetime.utcnow() + timedelta(hours=24),
        )
        db.add(link)
        db.flush()
        conversation.last_booking_link_id = link.id

    return link


_MONTH_NAMES = (
    "enero", "febrero", "marzo", "abril", "mayo", "junio",
    "julio", "agosto", "setiembre", "octubre", "noviembre", "diciembre",
)  # fmt: skip
_WEEKDAY_NAMES = ("lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo")

_INCLUDE_LABELS = {
    "sound": "equipo de sonido",
    "lights": "luces",
    "transport": "transporte",
    "outfit": "vestuario de presentación",
    "requests": "pedidos de canciones del cliente",
    "mc": "animador o presentador (MC)",
}
_SETUP_LABELS = {"30m": "unos 30 minutos", "1h": "1 hora", "2h+": "2 horas o más"}
_FORMAT_LABELS = {
    "acoustic": "acústico",
    "electric": "eléctrico",
    "orchestra": "orquesta",
    "mixed": "mixto",
}

_INFO_QUESTION_MARKERS = (
    "?", "explica", "explícame", "cuéntame", "cuentame", "cuenta me", "qué incluye", "que incluye",
    "qué contiene", "que contiene", "contiene", "incluye", "quiénes son", "quienes son", "más de ti",
    "mas de ti", "repertorio", "canciones", "temas", "video", "cómo es", "como es", "cómo funciona",
    "como funciona", "garantía", "garantia", "experiencia",
)  # fmt: skip
_NOT_A_PLACE_WORDS = frozenset(
    {"con", "y", "para", "por", "a", "el", "la", "los", "las", "mi", "me", "soy", "es", "será", "sera", "somos", "quiero", "necesito", "gracias"}
)
_ACK_WORDS = ("gracias", "ok", "okey", "vale", "listo", "perfecto", "genial", "dale", "excelente", "entendido")

# Campos que, al venir en el mensaje del cliente, cambian la reserva (y por tanto el enlace).
_BOOKING_FIELDS = (
    "date_conflict", "event_date", "start_time", "end_time", "event_type", "location_address", "location_city",
    "members_count", "duration_hours", "requested_discount", "asked_cheaper", "client_fullname",
    "client_email", "guests_count",
)  # fmt: skip


def _human_date(iso: Any) -> str:
    """'2026-11-20' -> 'viernes 20 de noviembre'. Si no se entiende, devuelve el texto tal cual."""
    try:
        d = date.fromisoformat(str(iso))
    except (TypeError, ValueError):
        return str(iso or "")
    return f"{_WEEKDAY_NAMES[d.weekday()]} {d.day} de {_MONTH_NAMES[d.month - 1]}"


def _human_time(value: Any) -> str:
    """'20:00' -> '8:00 p. m.'. Si no se entiende, devuelve el texto tal cual."""
    parsed = parse_time(value)
    return clock_12h(parsed) if parsed else str(value or "")


def _has_district(extracted: dict[str, Any], profile: MusicianProfile, config: MusicianAssistantConfig) -> bool:
    """True si se sabe en qué distrito o ciudad es el evento (dicho o contenido en la dirección)."""
    if extracted.get("location_city"):
        return True
    haystack = address_places(extracted.get("location_address"))
    details = getattr(profile, "details", None) or {}
    known = [
        getattr(profile, "location_city", None),
        *(details.get("other_cities") or []),
        *[z.get("zone") for z in (config.zone_surcharges or []) if isinstance(z, dict)],
    ]
    return any(contains_place(haystack, name) for k in known for name in zone_names(k))


def _date_conflict_message(conflict: dict[str, Any]) -> str:
    """Pregunta cuál fecha quiso decir cuando el día de la semana no coincide con el número."""
    try:
        said = date.fromisoformat(str(conflict.get("date")))
        weekday_idx = _WEEKDAY_MAP[str(conflict.get("weekday")).lower()]
    except (TypeError, ValueError, KeyError):
        return "No me quedó claro el día del evento. ¿Me confirmas la fecha completa?"
    delta = (weekday_idx - said.weekday()) % 7
    if delta > 3:
        delta -= 7
    other = said + timedelta(days=delta)
    month = _MONTH_NAMES[said.month - 1]
    return (
        f"Me dices *{conflict.get('weekday')} {said.day} de {month}*, pero el {said.day} de {month} cae "
        f"{_WEEKDAY_NAMES[said.weekday()]}. ¿Te refieres al *{_human_date(said.isoformat())}* "
        f"o al *{_human_date(other.isoformat())}*?"
    )


def _no_discount_yet_note(config: MusicianAssistantConfig) -> str:
    """Respuesta por reglas a un pedido de rebaja que, por la negociación del músico, todavía no baja el precio."""
    rules = dict(getattr(config, "negotiation_rules", None) or {})
    if rules.get("offer_extra_before_discount", True):
        extra = (rules.get("extra_offer_text") or "1 canción especial sin costo adicional").strip()
        return f"Este es nuestro mejor precio por el show completo, y podemos sumarle *{extra}*."
    return "Este es nuestro mejor precio por el show completo."


def _wa_format(text: str) -> str:
    """WhatsApp pone en negrita con un solo asterisco: '**x**' (Markdown) se vería con los asteriscos a la vista."""
    return re.sub(r"\*\*(.+?)\*\*", r"*\1*", text, flags=re.DOTALL)


def _classify_followup(message: str) -> str | None:
    """'info' si el cliente pregunta por el show/el artista, 'ack' si solo agradece o confirma, si no None."""
    lower = (message or "").strip().lower()
    if not lower:
        return None
    if any(marker in lower for marker in _INFO_QUESTION_MARKERS):
        return "info"
    words = re.findall(r"[a-záéíóúñ]+", lower)
    if words and len(words) <= 4 and any(w in _ACK_WORDS for w in words):
        return "ack"
    return None


def _show_facts(profile: MusicianProfile, config: MusicianAssistantConfig, quote: dict[str, Any]) -> list[str]:
    """Datos reales del perfil para contar qué contiene el show (nunca se inventa nada fuera de esto)."""
    facts: list[str] = []
    bio = (getattr(profile, "bio", None) or getattr(profile, "portfolio_description", None) or "").strip()
    if bio:
        facts.append(f"Sobre el músico: {bio[:320]}")
    pkg_name = quote.get("package_name")
    if pkg_name:
        line = f"Formato cotizado: {pkg_name}"
        for pkg in config.packages or []:
            if pkg.get("name") == pkg_name and pkg.get("description"):
                line += f" — {pkg['description']}"
                break
        facts.append(line)
    details = getattr(profile, "details", None) or {}
    includes = [_INCLUDE_LABELS[i] for i in (details.get("includes") or []) if i in _INCLUDE_LABELS]
    if includes:
        facts.append("El show incluye: " + ", ".join(includes))
    if details.get("setup") in _SETUP_LABELS:
        facts.append(f"Montaje previo: {_SETUP_LABELS[details['setup']]}")
    if details.get("format") in _FORMAT_LABELS:
        facts.append(f"Formato musical: {_FORMAT_LABELS[details['format']]}")
    genres = [g for g in (getattr(profile, "genres", None) or []) if g]
    if genres:
        facts.append("Géneros: " + ", ".join(genres))
    titles = [
        str(r.get("title")) for r in (getattr(profile, "repertoire", None) or [])[:8] if isinstance(r, dict) and r.get("title")
    ] or list((getattr(profile, "songs", None) or [])[:8])
    if titles:
        facts.append("Repertorio de ejemplo: " + ", ".join(titles))
    video = getattr(profile, "showreel_video_url", None) or ((getattr(profile, "videos", None) or [None])[0])
    if video:
        facts.append(f"Video de muestra: {video}")
    return facts


def _info_reply(
    *,
    profile: MusicianProfile,
    config: MusicianAssistantConfig,
    user_message: str,
    quote: dict[str, Any],
    booking_link_url: str | None,
    usage_db: Session | None,
    usage_user_id: Any,
) -> str:
    """Responde una pregunta sobre el show con los datos del perfil; con Gemini si hay cupo, si no por reglas."""
    stage_name = profile.stage_name or "nuestra agrupación"
    facts = _show_facts(profile, config, quote)
    footer = (
        f"\n\nCuando quieras asegurar tu fecha, tu enlace sigue disponible:\n👉 {booking_link_url}"
        if booking_link_url
        else ""
    )
    system_prompt = (
        f"Eres el asistente de reservas de '{stage_name}' en Chivapp. Responde la pregunta del cliente "
        "usando SOLO los datos de abajo; si algo no está en los datos, di que el músico lo confirmará, "
        "sin inventar. Máximo 5 líneas, en español cálido y claro. La conversación ya empezó: no saludes de nuevo. "
        "Usa un solo asterisco para negritas. No des un precio distinto al indicado "
        f"({quote['summary']}). No incluyas enlaces.\n"
        f"Instrucciones del músico: {config.custom_instructions or 'Sé amable, claro y conciso.'}\n"
        f"Estilo: {tone_prompt(config)}\n"
        "Datos:\n- " + "\n- ".join(facts or ["(el perfil aún no tiene más detalles)"])
    )
    try:
        reply = _call_gemini_interaction(
            system_instruction=system_prompt,
            user_content=user_message,
            usage_db=usage_db,
            usage_user_id=usage_user_id,
        )
    except AssistantQuotaExceeded:
        reply = None
    if reply and reply.get("output_text"):
        return reply["output_text"].strip() + footer

    lines = [f"Con gusto te cuento más de *{stage_name}*:"]
    lines.extend(f"• {fact}" for fact in facts)
    if not facts:
        lines.append("• El músico te confirmará los detalles del show por este medio.")
    return "\n".join(lines) + footer


def _path_reply(profile: MusicianProfile, outcome: reply_path.Outcome) -> str:
    """Respuesta por reglas cuando toca un momento del camino que definió el músico."""
    if outcome.handoff:
        return outcome.text or "¡Gracias! Eso lo ve el músico personalmente. Ya le avisé y te responde por aquí en cuanto pueda."
    return outcome.text or f"¡Gracias por escribir a **{profile.stage_name or 'nuestra agrupación'}**!"


def _build_assistant_reply(**kwargs: Any) -> str:
    """Respuesta del asistente lista para WhatsApp (negritas con un solo asterisco)."""
    return _wa_format(_build_assistant_reply_raw(**kwargs))


def _build_assistant_reply_raw(
    *,
    profile: MusicianProfile,
    config: MusicianAssistantConfig,
    conversation: AssistantConversation,
    user_message: str,
    extracted: dict[str, Any],
    quote: dict[str, Any],
    availability_ok: bool | None,
    availability_reason: str | None,
    booking_link_url: str | None,
    usage_db: Session | None = None,
    usage_user_id: Any = None,
    data_changed: bool = True,
    extra_note: str | None = None,
    escalation_note: str | None = None,
    carries_booking_data: bool = False,
    allow_model: bool = True,
    handoff_seen: bool = False,
    own_booking: Booking | None = None,
    closed_name: str | None = None,
    hide_price: bool = False,
) -> str:
    """Construye la respuesta del asistente (vía Gemini 3.8 Flash si hay API key, o motor conversacional estructurado).

    `data_changed` es False cuando el mensaje del cliente no trae datos nuevos de la reserva (una pregunta, un
    «gracias»): entonces no se repite la plantilla del enlace, se contesta lo que preguntó.
    """
    stage_name = profile.stage_name or "nuestra agrupación"
    followup = _classify_followup(user_message)
    link_sent_before = any(
        m.get("booking_link_token") for m in (conversation.messages or []) if isinstance(m, dict)
    )
    repertoire_titles = [
        str(r.get("title")) for r in (profile.repertoire or [])[:6] if isinstance(r, dict) and r.get("title")
    ] or list((profile.songs or [])[:6])
    video_url = profile.showreel_video_url or ((profile.videos or [None])[0] if profile.videos else None)

    if extracted.get("date_conflict"):
        return _date_conflict_message(extracted["date_conflict"])

    if closed_name:
        return (
            f"Gracias por escribir a **{stage_name}**. El {_human_date(extracted.get('event_date'))} no atendemos "
            f"({closed_name}). ¿Te gustaría que revisemos otra fecha?"
        )

    if quote.get("out_of_coverage") and not handoff_seen:
        return (
            f"¡Gracias por escribir a **{stage_name}**! Veo que tu evento es fuera de nuestras zonas habituales "
            f"de cobertura ({profile.location_city or 'nuestra ciudad'}). Ya registré todos tus datos y le avisé "
            "directamente al director de la agrupación para que te confirme el costo de traslado en breve."
        )

    if escalation_note and not handoff_seen:
        return (
            f"¡Gracias por escribir a **{stage_name}**! Este tipo de evento lo coordina el músico personalmente. "
            "Ya le avisé y te responde por aquí en cuanto pueda."
        )

    # Respuesta que el músico enseñó para esta pregunta (no hace falta el modelo). Solo si el mensaje no trae
    # fecha, hora ni lugar: si los trae, se atiende primero la reserva.
    if not carries_booking_data and usage_db is not None:
        taught = match_faq(list_entries(usage_db, profile.id), user_message)
        if taught is not None:
            footer = f"\n\nTu enlace sigue disponible:\n👉 {booking_link_url}" if booking_link_url else ""
            return taught.answer.strip() + footer

    if handoff_seen:
        if followup == "info":
            return _info_reply(
                profile=profile,
                config=config,
                user_message=user_message,
                quote=quote,
                booking_link_url=None,
                usage_db=usage_db if allow_model else None,
                usage_user_id=usage_user_id,
            )
        return "¡Con gusto! Cualquier otra duda, escríbeme por aquí."

    if own_booking is not None:
        if followup == "info":
            return _info_reply(
                profile=profile,
                config=config,
                user_message=user_message,
                quote=quote,
                booking_link_url=None,
                usage_db=usage_db if allow_model else None,
                usage_user_id=usage_user_id,
            )
        if followup == "ack" and not carries_booking_data:
            return "¡Con gusto! Cualquier otra duda, escríbeme por aquí."
        return own_booking_message(own_booking)

    if availability_ok is False:
        return (
            f"Te comento que para esa fecha y hora ({_human_date(extracted.get('event_date'))} a las "
            f"{_human_time(extracted.get('start_time'))}) no podemos: {availability_reason} "
            "¿Te gustaría que revisemos otra hora ese mismo día o una fecha cercana?"
        )

    if booking_link_url:
        # El enlace ya se envió y el cliente no cambió nada de la reserva: se contesta lo que dijo, sin repetir la plantilla.
        if link_sent_before and not data_changed:
            if followup == "info":
                return _info_reply(
                    profile=profile,
                    config=config,
                    user_message=user_message,
                    quote=quote,
                    booking_link_url=booking_link_url,
                    usage_db=usage_db if allow_model else None,
                    usage_user_id=usage_user_id,
                )
            if followup == "ack":
                return f"¡Con gusto! Tu enlace sigue disponible para cuando quieras asegurar tu fecha:\n👉 {booking_link_url}"
        client_label = extracted.get("client_fullname") or conversation.client_name or ""
        greeting_name = f" {client_label}" if client_label and client_label not in ("Cliente de Prueba", "Cliente") else ""
        note = f"{extra_note}\n\n" if extra_note else ""
        return (
            f"¡Excelente{greeting_name}! {note}Tenemos disponibilidad confirmada en agenda para tu **{extracted.get('event_type')}** "
            f"el **{_human_date(extracted.get('event_date'))} a las {_human_time(extracted.get('start_time'))}** en **{extracted.get('location_address')}**.\n\n"
            f"💰 **Cotización:** {quote['summary']}\n\n"
            "Para formalizar la reserva con todas las garantías, ya dejé cargados todos tus datos en Chivapp. "
            f"Solo ingresa a este enlace para revisar el contrato digital, firmarlo y asegurar tu fecha:\n👉 {booking_link_url}"
        )

    # Un saludo sin datos del evento: se saluda y se piden los datos, sin soltar un precio que nadie preguntó.
    has_event_info = any(
        extracted.get(k)
        for k in ("event_date", "start_time", "event_type", "location_address", "location_city", "members_count", "duration_hours")
    )
    asks_price = any(
        k in (user_message or "").lower()
        for k in ("precio", "cuánto", "cuanto", "cotiz", "costo", "tarifa", "cobran", "cobra")
    )
    if not has_event_info and not asks_price and followup != "info":
        return config.greeting_message or (
            f"¡Hola! Soy el asistente de **{stage_name}**. Cuéntame para qué fecha, hora, lugar y tipo de evento "
            "deseas cotizar."
        )

    # Identificar qué datos faltan para poder generar el contrato en Chivapp
    missing_labels: list[str] = []
    if not extracted.get("event_date"):
        missing_labels.append("la **fecha del evento**")
    if not extracted.get("start_time"):
        missing_labels.append("la **hora de inicio**")
    if not extracted.get("event_type"):
        missing_labels.append("el **tipo de evento** (cumpleaños, serenata, boda, etc.)")
    if not extracted.get("location_address"):
        missing_labels.append("la **dirección exacta y distrito** del evento")
    elif not _has_district(extracted, profile, config):
        missing_labels.append("el **distrito o ciudad** del evento")

    # Intentar enriquecer con Gemini 3.8 Flash si GEMINI_API_KEY está configurada
    system_prompt = (
        f"Eres el asistente oficial de reservas de '{stage_name}' en Chivapp.\n"
        f"- Ciudad base: {profile.location_city or 'Perú'}\n"
        f"- Tipo: {'Agrupación' if profile.profile_type == 'group' else 'Solista'}\n"
        f"- Géneros: {', '.join(profile.genres or [])}\n"
        f"- Repertorio destacado: {', '.join(repertoire_titles) if repertoire_titles else 'Variado a pedido'}\n"
        f"- Video de muestra: {video_url or 'En el perfil de Chivapp'}\n"
        f"- Cotización calculada actual: {quote['summary']}\n"
        f"- Estado de agenda: {'Disponible' if availability_ok else 'Por verificar fecha y hora'}\n"
        f"- Instrucciones del músico: {config.custom_instructions or 'Sé amable, claro y conciso.'}\n"
        f"- Estilo: {tone_prompt(config)}\n"
        f"- Datos ya recopilados: {json.dumps(extracted, ensure_ascii=False)}\n"
        f"- Datos que aún faltan para generar el enlace de contrato en Chivapp: {', '.join(missing_labels)}\n"
        + (f"- Dato real del show: {'; '.join(_show_facts(profile, config, quote))}\n" if followup == "info" else "")
        + (f"- Aviso para el cliente: {extra_note}\n" if extra_note else "")
        + "\nREGLA DE ORO: Responde en español en máximo 4 líneas, de forma cálida y profesional. "
        "Si el cliente hizo una pregunta, contéstala primero con los datos de arriba, sin inventar nada. "
        "Dale el precio calculado según la cotización actual (no otro) y TERMINA siempre pidiéndole los datos "
        "que faltan para generarle su enlace de contrato en Chivapp. Usa un solo asterisco para negritas."
    )
    try:
        gemini_reply = _call_gemini_interaction(
            system_instruction=system_prompt,
            user_content=user_message,
            usage_db=usage_db if allow_model else None,
            usage_user_id=usage_user_id,
        )
    except AssistantQuotaExceeded:
        # Sin cupo el asistente sigue respondiendo con la cotización calculada por reglas, sin llamar al modelo.
        gemini_reply = None
    if gemini_reply and gemini_reply.get("output_text"):
        return gemini_reply["output_text"].strip()

    # Respuesta estructurada inteligente (sin requerir API externa)
    intro_parts: list[str] = []
    if len(conversation.messages or []) <= 1:
        intro_parts.append(
            config.greeting_message
            or f"¡Hola! Soy el asistente de **{stage_name}**."
        )
    if followup == "info":
        intro_parts.append(
            "\n".join(f"• {fact}" for fact in _show_facts(profile, config, quote))
            or "El músico te confirmará los detalles del show por este medio."
        )
    if extra_note:
        intro_parts.append(extra_note)
    if availability_ok is True and extracted.get("event_date") and extracted.get("start_time"):
        intro_parts.append(
            f"✅ Te confirmo que **sí tenemos libre el {_human_date(extracted['event_date'])} a las {_human_time(extracted.get('start_time'))}**."
        )
    if not hide_price:
        intro_parts.append(f"💰 Según lo que me comentas, la tarifa es: **{quote['summary']}**.")
    if followup != "info" and repertoire_titles and any(
        k in user_message.lower() for k in ("cancion", "repertorio", "tocan", "temas", "video")
    ):
        intro_parts.append(f"🎵 Tocamos temas como {', '.join(repertoire_titles[:4])} y más.")
    if missing_labels:
        intro_parts.append(
            f"Para avanzar con tu evento, por favor indícame {', '.join(missing_labels)}."
            if hide_price
            else f"Para generarte ahora mismo tu enlace de contrato oficial en Chivapp con todo listo, por favor indícame {', '.join(missing_labels)}."
        )
    return "\n\n".join(intro_parts) or "¡Gracias! Ya tengo los datos de tu evento."


MUSICIAN_TAKEOVER_PAUSE = timedelta(minutes=10)
OUT_OF_COVERAGE_REASON = "Evento fuera de las zonas de cobertura configuradas"
# El músico le dio otro precio al cliente y la IA no pudo leer la conversación: no se cotiza encima.
MUSICIAN_PRICE_REASON = "Ya le diste un precio a este cliente, distinto al de tu configuración"


def pause_for_musician_takeover(conversation: AssistantConversation, now: datetime | None = None) -> None:
    """El músico escribió en el chat (desde su celular o desde Chivapp): el asistente calla 10 minutos.

    Cada nuevo mensaje del músico reinicia el plazo. Solo él puede reactivarlo antes, desde Chivapp. Un chat derivado
    no cambia: ahí el asistente ya calla y no vuelve solo.
    """
    now = now or datetime.utcnow()
    conversation.musician_paused_at = now
    if conversation.status == "needs_musician":
        return
    conversation.status = "paused_by_musician"
    conversation.escalation_reason = None
    conversation.paused_until = now + MUSICIAN_TAKEOVER_PAUSE


def reactivate_conversation(conversation: AssistantConversation) -> None:
    """El músico devuelve el chat al asistente."""
    state = dict(conversation.extracted_data or {})
    if conversation.status == "needs_musician" and conversation.escalation_reason:
        # Ya lo vio: no se vuelve a derivar por lo mismo mientras el cliente no cambie los datos del evento.
        state["escalation_seen"] = conversation.escalation_reason
    conversation.extracted_data = state
    conversation.musician_paused_at = None
    conversation.status = "bot_active"
    conversation.paused_until = None
    conversation.escalation_reason = None


def release_unblocked_conversations(db: Session, user_id: Any, channel: MusicianWhatsAppChannel) -> int:
    """Vuelve a atender los chats que solo callaban por un bloqueo que el músico ya quitó."""
    blocked = blocked_keys(channel)
    rows = (
        db.query(AssistantConversation)
        .filter(
            AssistantConversation.user_id == user_id,
            AssistantConversation.channel == "whatsapp",
            or_(
                AssistantConversation.status == "ignored_personal",
                AssistantConversation.escalation_reason == LEGACY_BLOCKED_REASON,
            ),
        )
        .all()
    )
    released = 0
    for row in rows:
        if conversation_keys(row) & blocked:
            continue
        if channel.ignore_ensemble_members and (row.escalation_reason or "").startswith("Es integrante"):
            continue
        row.status = "bot_active"
        row.paused_until = None
        row.escalation_reason = None
        released += 1
    return released


def current_messages(conversation: AssistantConversation) -> list[dict[str, Any]]:
    """Mensajes guardados ahora mismo, con el chat bloqueado hasta el commit.

    Otra petición (el músico desde su celular, otro mensaje del cliente) pudo agregar uno mientras se preparaba la
    respuesta: escribir sobre la lista leída al empezar lo borraría.
    """
    session = object_session(conversation)
    if session is None or not sa_inspect(conversation).persistent:
        return list(conversation.messages or [])
    session.flush()
    row = (
        session.query(AssistantConversation.messages)
        .filter(AssistantConversation.id == conversation.id)
        .with_for_update()
        .first()
    )
    return list((row[0] if row else conversation.messages) or [])


def append_message(
    conversation: AssistantConversation, sender: str, text: str, media_type: str = "text", **extra: Any
) -> None:
    """Agrega un mensaje al chat (la lista JSONB se reemplaza para que SQLAlchemy detecte el cambio)."""
    now = datetime.utcnow()
    conversation.messages = [
        *current_messages(conversation),
        {
            "id": uuid.uuid4().hex[:12],
            "sender": sender,
            "text": text[:4000],
            "media_type": media_type,
            "created_at": now.isoformat(),
            "booking_link_token": None,
            **extra,
        },
    ]
    conversation.last_message_at = now
    conversation.deleted_at = None
    if sender == "client":
        # Si el cliente vuelve a escribir, el chat archivado regresa a la bandeja.
        conversation.last_client_message_at = now
        conversation.archived_at = None
    elif sender == "musician":
        conversation.last_read_at = now


def mark_last_message_failed(conversation: AssistantConversation) -> None:
    """WhatsApp no aceptó la última respuesta: el cliente no la recibió."""
    _update_last_reply(conversation, delivery="failed")


def note_attachments(conversation: AssistantConversation, attachments: list[dict[str, Any]], text: str) -> None:
    """Qué fotos y videos salieron de verdad, y el texto que finalmente recibió el cliente."""
    _update_last_reply(conversation, attachments=[dict(a) for a in attachments], text=text[:4000])


def note_sent_ids(conversation: AssistantConversation, ids: list[str]) -> None:
    """Guarda los ids de WhatsApp de la última respuesta, para reconocerla si Meta avisa después que no llegó."""
    if ids:
        _update_last_reply(conversation, wa_ids=ids)


def _update_last_reply(conversation: AssistantConversation, **values: Any) -> None:
    messages = [dict(m) for m in current_messages(conversation)]
    for message in reversed(messages):
        if message.get("sender") == "assistant":
            message.update(values)
            conversation.messages = messages
            return


def mark_undelivered(db: Session, *, user_id: Any, client_phone: str, wa_id: str) -> AssistantConversation | None:
    """Meta aceptó el mensaje pero no pudo entregarlo. Devuelve el chat si el mensaje era suyo y no estaba marcado."""
    conversation = find_whatsapp_conversation(db, user_id, client_phone)
    if conversation is None or not wa_id:
        return None
    messages = [dict(m) for m in current_messages(conversation)]
    for message in reversed(messages):
        if wa_id in (message.get("wa_ids") or []):
            if message.get("delivery") == "failed":
                return None
            message["delivery"] = "failed"
            conversation.messages = messages
            return conversation
    return None


def find_whatsapp_conversation(db: Session, user_id: Any, client_phone: str) -> AssistantConversation | None:
    """`client_phone` es la dirección del chat: el número o el identificador de Meta de quien no lo muestra."""
    column = AssistantConversation.client_wa_user_id if is_user_id(client_phone) else AssistantConversation.client_phone
    return (
        db.query(AssistantConversation)
        .filter(
            AssistantConversation.user_id == user_id,
            AssistantConversation.channel == "whatsapp",
            column == (contact_key(client_phone) or client_phone),
        )
        .order_by(AssistantConversation.updated_at.desc())
        .first()
    )


def record_incoming_message(
    db: Session,
    *,
    user: User,
    client_phone: str,
    client_name: str | None,
    text: str,
    media_type: str = "text",
    unless_saved_since: datetime | None = None,
    **extra: Any,
) -> AssistantConversation:
    """Guarda un mensaje del cliente sin procesarlo, para que nunca se pierda aunque el asistente no pueda atenderlo.

    `unless_saved_since`: el turno que falló empezó a esa hora; si alcanzó a guardar el mensaje, no se repite.
    """
    conversation = find_whatsapp_conversation(db, user.id, client_phone)
    if conversation is None:
        profile = resolve_active_profile(db, user)
        conversation = AssistantConversation(
            user_id=user.id,
            profile_id=profile.id if profile else None,
            channel="whatsapp",
            **conversation_fields(db, user.id, client_phone),
            client_name=client_name or "Cliente",
            status="bot_active",
            extracted_data={},
            messages=[],
        )
        db.add(conversation)
        db.flush()
    already_saved = unless_saved_since is not None and any(
        m.get("sender") == "client"
        and str(m.get("created_at") or "") >= unless_saved_since.isoformat()
        and (m.get("media_type") == "audio" or str(m.get("text") or "").strip() == text.strip()[:4000])
        for m in current_messages(conversation)
    )
    if not already_saved:
        append_message(conversation, "client", text, media_type, **extra)
    return conversation


def assistant_chat_link(conversation: AssistantConversation) -> str:
    return f"/musician/assistant?id={conversation.id}"


def escalate_to_musician(
    db: Session, *, user: User, conversation: AssistantConversation, reason: str, message: str
) -> None:
    """Deriva el chat: en WhatsApp el asistente calla hasta que el músico lo reactive. Avisa al músico una sola vez."""
    already = conversation.status == "needs_musician"
    conversation.status = "needs_musician"
    conversation.paused_until = None
    conversation.escalation_reason = reason[:255]
    if already:
        return
    db.flush()
    notify_user(
        db,
        user=user,
        type="assistant_escalation",
        title="Tu asistente requiere tu intervención",
        message=message,
        meta={"conversation_id": str(conversation.id), "link": assistant_chat_link(conversation)},
    )


def resume_if_pause_expired(conversation: AssistantConversation | None, now: datetime | None = None) -> bool:
    """Reactiva el asistente si la pausa por intervención del músico ya venció. Devuelve True si lo reactivó.

    Las pausas sin vencimiento (manual desde Chivapp, anti-spam, contacto excluido) no se tocan.
    """
    if conversation is None or conversation.status != "paused_by_musician" or conversation.paused_until is None:
        return False
    if conversation.paused_until > (now or datetime.utcnow()):
        return False
    conversation.status = "bot_active"
    conversation.paused_until = None
    return True


def is_ignored_contact(db: Session, user: User, channel: MusicianWhatsAppChannel, client_phone: str | None) -> bool:
    """Número bloqueado (o integrante que el músico eligió saltar): de estos chats no se guarda ni se descarga nada."""
    ignored, _reason = should_ignore_incoming_message(
        db, user=user, channel=channel, client_phone=client_phone, message_text="", is_new_conversation=False
    )
    return ignored


def whatsapp_will_stay_silent(db: Session, user: User, client_phone: str | None) -> bool:
    """True si el asistente no responderá a este chat: entonces no se descarga ni se transcribe su audio."""
    wa_channel = get_or_create_whatsapp_channel(db, user)
    if not wa_channel.is_active or wa_channel.admin_paused:
        return True
    existing = find_whatsapp_conversation(db, user.id, client_phone) if client_phone else None
    try:
        profile = resolve_profile_for_conversation(
            db, user, requested_profile_id=existing.profile_id if existing else None, published_only=True
        )
    except HTTPException:
        return True
    if profile.status != ProfileStatus.published or not get_or_create_assistant_config(db, profile).enabled:
        return True
    resume_if_pause_expired(existing)
    if existing and existing.status in SILENT_STATUSES:
        return True
    return is_ignored_contact(db, user, wa_channel, client_phone)


def _purge_stale_reservation_state(db: Session, conversation: AssistantConversation) -> None:
    """Limpia fecha, precio, descuento y enlace vencido cuando el cliente regresa días después."""
    state = dict(conversation.extracted_data or {})
    today = get_lima_now().date()
    is_stale = False

    raw_date = state.get("event_date")
    if raw_date:
        try:
            if date.fromisoformat(str(raw_date)) < today:
                is_stale = True
        except ValueError:
            is_stale = True

    if conversation.last_booking_link_id:
        link = db.get(BookingLink, conversation.last_booking_link_id)
        if link is None:
            conversation.last_booking_link_id = None
        elif link.status == BookingLinkStatus.expired or (
            link.status == BookingLinkStatus.active
            and link.expires_at is not None
            and link.expires_at < datetime.utcnow()
        ):
            if link.status != BookingLinkStatus.expired:
                link.status = BookingLinkStatus.expired
            conversation.last_booking_link_id = None
            is_stale = True

    if is_stale:
        for key in (
            "event_date",
            "start_time",
            "end_time",
            "duration_hours",
            "availability_ok",
            "calculated_price",
            "quote_summary",
            "requested_discount",
            "discount_round",
            "date_conflict",
        ):
            state.pop(key, None)
        conversation.extracted_data = state
        if conversation.status == "link_sent":
            conversation.status = "bot_active"


AUDIO_NOT_PROCESSED = "🎤 Audio"
AUDIO_NOT_UNDERSTOOD = "🎤 Audio que no se pudo entender"
AUDIO_NOT_UNDERSTOOD_REPLY = (
    "No logré entender tu audio. ¿Me lo repites en un lugar con menos ruido o me lo escribes? Así te ayudo enseguida."
)


def _warn_unpublished_profile(db: Session, user: User, conversation: AssistantConversation) -> None:
    """Un aviso al día: hay clientes escribiendo y el asistente no puede atenderlos."""
    if not first_time_today(db, f"unpublished:{user.id}"):
        return
    notify_user(
        db,
        user=user,
        type="assistant_whatsapp_error",
        title="Publica tu perfil para que tu asistente atienda",
        message="Un cliente te escribió por WhatsApp, pero tu perfil no está publicado. Respóndele tú por ahora.",
        meta={"conversation_id": str(conversation.id), "link": assistant_chat_link(conversation)},
    )


def _silenced_meanwhile(db: Session, conversation: AssistantConversation, before: datetime | None) -> bool:
    """El músico pausó, bloqueó o escribió desde que empezó el turno. Bloquea el chat hasta el commit."""
    db.flush()
    paused_at = (
        db.query(AssistantConversation.musician_paused_at)
        .filter(AssistantConversation.id == conversation.id)
        .with_for_update()
        .scalar()
    )
    return paused_at is not None and paused_at != before


def _musician_wrote_meanwhile(conversation: AssistantConversation, client_message_id: str) -> bool:
    """El músico contestó desde su celular mientras el asistente preparaba la respuesta."""
    seen = False
    for message in current_messages(conversation):
        if message.get("id") == client_message_id:
            seen = True
        elif seen and message.get("sender") == "musician":
            return True
    return False


def process_assistant_turn(
    db: Session,
    *,
    user: User,
    channel_type: str,
    message_text: str | None = None,
    audio_base64: str | None = None,
    audio_mime_type: str = "audio/webm",
    conversation_id=None,
    requested_profile_id=None,
    client_phone: str | None = None,
    client_name: str | None = None,
    resume: PausedStretch | None = None,
) -> dict[str, Any]:
    """Procesa un turno de conversación del cliente (en el Simulador o por Webhook de WhatsApp).

    Siempre responde a un mensaje del cliente: el asistente nunca abre una conversación por su cuenta.
    Con `resume`, el músico devolvió el chat y pidió retomarlo: se contesta lo ya guardado, sin un mensaje nuevo.
    Lanza `AssistantQuotaExceeded("audio")` si hay un audio y el músico no tiene cupo para transcribirlo.
    """
    # 0. En WhatsApp, un audio de un chat que el asistente va a ignorar (canal apagado, chat pausado o ignorado,
    #    integrante o teléfono excluido) no se transcribe: cada transcripción la paga Chivapp.
    has_message_slot: bool | None = None  # cupo por hora de este contacto; None = todavía no se descontó
    if audio_base64 and channel_type == "whatsapp":
        skip_audio = whatsapp_will_stay_silent(db, user, client_phone)
        if not skip_audio and client_phone:
            # El límite anti-spam se revisa antes de pagar la transcripción, no después.
            has_message_slot = consume_contact_message_slot(db, user.id, contact_key(client_phone))
            skip_audio = not has_message_slot
        if skip_audio:
            audio_base64 = None
            if not (message_text or "").strip():
                message_text = AUDIO_NOT_PROCESSED

    # 1. Si viene audio, transcribir/extraer primero
    media_type = "audio" if audio_base64 else "text"
    audio_extracted: dict[str, Any] = {}
    if audio_base64:
        audio_extracted = extract_booking_fields_from_text_or_audio(
            text=message_text,
            audio_base64=audio_base64,
            audio_mime_type=audio_mime_type,
            usage_db=db,
            usage_user_id=user.id,
            usage_channel=channel_type,
        )
        if not message_text or not message_text.strip():
            message_text = audio_extracted.get("transcript")
            understood = any(audio_extracted.get(k) not in (None, "") for k in _BOOKING_FIELDS)
            if not (message_text or "").strip():
                message_text = "🎤 Audio" if understood else AUDIO_NOT_UNDERSTOOD

    clean_text = (resume.pending_text if resume else message_text or "").strip()
    if not clean_text and resume is None:
        raise HTTPException(status_code=400, detail="Envía un mensaje de texto o nota de voz.")

    # 2. Buscar o crear la conversación
    conversation: AssistantConversation | None = None
    if conversation_id:
        conversation = (
            db.query(AssistantConversation)
            .filter(
                AssistantConversation.id == conversation_id,
                AssistantConversation.user_id == user.id,
            )
            .first()
        )
    elif channel_type == "whatsapp" and client_phone:
        conversation = find_whatsapp_conversation(db, user.id, client_phone)

    is_new_conv = conversation is None
    profile = resolve_profile_for_conversation(
        db,
        user,
        requested_profile_id=requested_profile_id or (conversation.profile_id if conversation else None),
        message_text=clean_text,
        published_only=channel_type == "whatsapp",
    )
    config = get_or_create_assistant_config(db, profile)

    if conversation is None:
        conversation = AssistantConversation(
            user_id=user.id,
            profile_id=profile.id,
            channel=channel_type,
            **(
                conversation_fields(db, user.id, client_phone)
                if channel_type == "whatsapp" and client_phone
                else {"client_phone": normalize_phone(client_phone)}
            ),
            client_name=client_name or "Cliente",
            status="bot_active",
            extracted_data={},
            messages=[],
        )
        db.add(conversation)
        db.flush()
    else:
        conversation.profile_id = profile.id
        _purge_stale_reservation_state(db, conversation)

    # Registrar el mensaje entrante del cliente
    if resume is None:
        append_message(conversation, "client", clean_text, media_type)
    else:
        has_message_slot = True  # lo pide el músico: no cuenta como otro mensaje del cliente
    client_message_id = conversation.messages[-1]["id"]
    # Se guarda ya: el músico lo ve de inmediato y, mientras se prepara la respuesta, el chat no queda bloqueado.
    db.commit()
    db.refresh(conversation)
    paused_before = conversation.musician_paused_at

    def finish(reply_text: str, link: BookingLink | None, **extra: Any) -> bool:
        """Guarda la respuesta. False si el músico intervino mientras se preparaba: entonces no se envía nada."""
        if channel_type == "whatsapp":
            live_channel = get_or_create_whatsapp_channel(db, user)
            db.refresh(live_channel)
            db.refresh(config, ["enabled"])
            if _silenced_meanwhile(db, conversation, paused_before):
                if is_ignored_contact(db, user, live_channel, conversation_address(conversation)):
                    conversation.status = "ignored_personal"
                    conversation.escalation_reason = BLOCKED_REASON
                elif conversation.status != "needs_musician":
                    # `paused_until` ya lo dejó la pausa del músico: con hora si escribió, sin ella si pausó a mano.
                    conversation.status = "paused_by_musician"
                db.commit()
                return False
            if not live_channel.is_active or not config.enabled:
                db.commit()
                return False
        if channel_type == "whatsapp" and _musician_wrote_meanwhile(conversation, client_message_id):
            if get_or_create_whatsapp_channel(db, user).auto_pause_on_human_reply:
                if conversation.status != "needs_musician":
                    pause_for_musician_takeover(conversation)
                db.commit()
                return False
        append_message(conversation, "assistant", reply_text, booking_link_token=link.token if link else None, **extra)
        db.commit()
        db.refresh(conversation)
        return True

    # 3. En WhatsApp, verificar si el número está bloqueado o si el chat está pausado o derivado al músico
    if channel_type == "whatsapp":
        wa_channel = get_or_create_whatsapp_channel(db, user)
        if not wa_channel.is_active or wa_channel.admin_paused or not config.enabled:
            db.commit()
            return {
                "conversation": conversation,
                "profile": profile,
                "reply": None,
                "quote": None,
                "booking_link": None,
            }
        resume_if_pause_expired(conversation)
        ignore, reason = should_ignore_incoming_message(
            db,
            user=user,
            channel=wa_channel,
            client_phone=conversation_address(conversation),
            message_text=clean_text,
            is_new_conversation=is_new_conv,
        )
        if ignore:
            conversation.status = "ignored_personal"
            conversation.paused_until = None
            conversation.escalation_reason = reason
            db.commit()
            return {
                "conversation": conversation,
                "profile": profile,
                "reply": None,
                "quote": None,
                "booking_link": None,
            }
        if conversation.status == "ignored_personal" or conversation.escalation_reason == LEGACY_BLOCKED_REASON:
            # Callaba por el filtro anterior de chats personales o por un bloqueo que ya no existe: se vuelve a atender.
            conversation.status = "bot_active"
            conversation.escalation_reason = None
        if conversation.status in SILENT_STATUSES:
            db.commit()
            return {
                "conversation": conversation,
                "profile": profile,
                "reply": None,
                "quote": None,
                "booking_link": None,
            }
        if profile.status != ProfileStatus.published:
            # Su página y sus enlaces de pago no abren: el asistente no ofrece fechas ni precios por un perfil oculto.
            _warn_unpublished_profile(db, user, conversation)
            db.commit()
            return {
                "conversation": conversation,
                "profile": profile,
                "reply": None,
                "quote": None,
                "booking_link": None,
            }
        contact = contact_key(conversation_address(conversation))
        if has_message_slot is None:
            has_message_slot = not contact or consume_contact_message_slot(db, user.id, contact)
        if not has_message_slot:
            conversation.status = "paused_by_musician"
            conversation.paused_until = None  # no vence sola: el músico la revisa y reactiva
            conversation.escalation_reason = "Pausado por actividad inusual (límite anti-spam)"
            try:
                from app.models.notification import Notification

                db.add(
                    Notification(
                        user_id=user.id,
                        type="assistant_spam_paused",
                        title="Chat pausado por actividad inusual",
                        message=(
                            f"El contacto {conversation.client_name or conversation.client_phone} "
                            "envió demasiados mensajes en poco tiempo. Pausamos la IA en este chat "
                            "para proteger tu cupo; puedes reactivarlo cuando gustes."
                        ),
                        meta={
                            "conversation_id": str(conversation.id),
                            "link": assistant_chat_link(conversation),
                        },
                    )
                )
            except Exception:
                logger.exception("No se pudo crear notificación de anti-spam.")
            db.commit()
            return {
                "conversation": conversation,
                "profile": profile,
                "reply": None,
                "quote": None,
                "booking_link": None,
            }

    if clean_text == AUDIO_NOT_UNDERSTOOD:
        sent = finish(AUDIO_NOT_UNDERSTOOD_REPLY, None)
        return {
            "conversation": conversation,
            "profile": profile,
            "reply": AUDIO_NOT_UNDERSTOOD_REPLY if sent else None,
            "quote": None,
            "booking_link": None,
        }

    # Extraer coordenadas GPS de pines de WhatsApp o enlaces de Google Maps antes de ambos motores
    _gps_match = re.search(
        r"(?:[?&](?:q|ll)=|@)(-?\d{1,2}\.\d{3,8})\s*,\s*(-?\d{1,3}\.\d{3,8})",
        clean_text,
    )
    if _gps_match:
        _lat_v, _lng_v = float(_gps_match.group(1)), float(_gps_match.group(2))
        if -90.0 <= _lat_v <= 90.0 and -180.0 <= _lng_v <= 180.0:
            _before = dict(conversation.extracted_data or {})
            _ext = dict(_before)
            reconcile_changes(_before, _ext, {"event_lat": _lat_v, "event_lng": _lng_v})
            conversation.extracted_data = _ext

    round_before = int((conversation.extracted_data or {}).get("discount_round") or 0)
    agent_failed = False
    # 3b. Motor con memoria y herramientas (opcional, `ASSISTANT_ENGINE=agent`). Si no hay clave ni cupo, si falla o si
    #     la respuesta no pasa la validación, el turno lo atiende el motor por reglas de más abajo, como siempre.
    if getattr(settings, "ASSISTANT_ENGINE", "rules") == "agent":
        from app.services.assistant_agent import run_agent_turn

        agent_res: dict[str, Any] | None = None
        try:
            agent_res = run_agent_turn(
                db,
                user=user,
                profile=profile,
                config=config,
                conversation=conversation,
                user_message=clean_text,
                channel_type=channel_type,
                resume=resume,
            )
        except AssistantQuotaExceeded:
            agent_res = None
        except Exception:
            logger.exception("Falló el motor con herramientas del asistente; atiende el motor por reglas.")
            agent_res = None
        agent_failed = agent_res is None
        if agent_res is not None:
            agent_link = agent_res.get("booking_link")
            attachments = (agent_res.get("whatsapp_actions") or {}).get("attachments")
            sent = finish(
                agent_res["reply"],
                agent_link,
                trace=agent_res.get("trace"),
                **({"attachments": attachments} if attachments else {}),
            )
            return {
                "conversation": conversation,
                "profile": profile,
                "reply": agent_res["reply"] if sent else None,
                "quote": agent_res.get("quote"),
                "booking_link": agent_link,
                "booking_link_url": agent_res.get("booking_link_url"),
                "whatsapp_actions": agent_res.get("whatsapp_actions") or {},
            }

    if resume is not None and (not clean_text or resume.musician_wrote):
        # Las reglas no leen lo que el músico habló con el cliente: podrían contradecirlo o repetir lo ya resuelto.
        db.commit()
        return {"conversation": conversation, "profile": profile, "reply": None, "quote": None, "booking_link": None}

    now_lima = get_lima_now()
    if (conversation.extracted_data or {}).get("callback_pending") and reply_path.answers_callback(clean_text):
        # Se le preguntó cuándo llamarlo y ya lo dijo: el músico recibe el aviso.
        conversation.extracted_data = {k: v for k, v in conversation.extracted_data.items() if k != "callback_pending"}
        reason = reply_path.callback_reason(conversation, clean_text)
        client_label = conversation.client_name or conversation.client_phone or "Chat"
        escalate_to_musician(db, user=user, conversation=conversation, reason=reason, message=f"{client_label}: {reason}")
        reply_text = "¡Listo! Ya le avisé al músico para que te llame."
        sent = finish(reply_text, None)
        return {
            "conversation": conversation,
            "profile": profile,
            "reply": reply_text if sent else None,
            "quote": None,
            "booking_link": None,
        }

    # 4. Actualizar datos extraídos acumulados en la conversación
    current_data = dict(conversation.extracted_data or {})
    previous_data = dict(current_data)
    newly_extracted = {**_extract_fields_heuristic(clean_text), **{k: v for k, v in audio_extracted.items() if v is not None}}
    data_changed = any(newly_extracted.get(k) not in (None, "") for k in _BOOKING_FIELDS)
    for k, v in newly_extracted.items():
        if v is not None and v != "":
            current_data[k] = v
    asked_cheaper = bool(current_data.pop("asked_cheaper", None))
    if newly_extracted.get("date_conflict"):
        current_data.pop("event_date", None)  # no se adivina: se le pregunta
    elif newly_extracted.get("event_date"):
        current_data.pop("date_conflict", None)
    if (
        current_data.get("location_address")
        and not _has_district(current_data, profile, config)
        and not any(newly_extracted.get(k) for k in _BOOKING_FIELDS)
        and _classify_followup(clean_text) is None
        and len(clean_text.split()) <= 4
        and not re.search(r"\d", clean_text)
    ):
        # El asistente pidió el distrito y el cliente contestó solo con eso («Comas», «en Surco»).
        bare = re.sub(r"^(?:en|distrito de|en el distrito de)\s+", "", clean_text.strip(" .,"), flags=re.IGNORECASE)
        if bare:
            current_data["location_city"] = bare.title()
            newly_extracted["location_city"] = bare.title()
            data_changed = True
    # Una dirección o un horario nuevos no conservan coordenadas, recargo ni hora de fin de los anteriores.
    reconcile_changes(previous_data, current_data, newly_extracted)
    if conversation.client_phone and not current_data.get("client_phone"):
        current_data["client_phone"] = conversation.client_phone
    if conversation.client_name and conversation.client_name != "Cliente de Prueba" and not current_data.get("client_fullname"):
        current_data["client_fullname"] = conversation.client_name

    # 5. Verificar disponibilidad si ya tenemos fecha y hora
    availability_ok: bool | None = None
    availability_reason: str | None = None
    own_booking: Booking | None = None
    ev_date_obj: date | None = None
    st_time_obj: time | None = None
    et_time_obj: time | None = None

    if current_data.get("event_date"):
        try:
            ev_date_obj = date.fromisoformat(str(current_data["event_date"]))
        except ValueError:
            ev_date_obj = None
    if current_data.get("start_time"):
        try:
            parts = [int(x) for x in str(current_data["start_time"]).split(":")[:2]]
            st_time_obj = time(parts[0], parts[1])
        except ValueError:
            st_time_obj = None
    if current_data.get("end_time"):
        try:
            parts = [int(x) for x in str(current_data["end_time"]).split(":")[:2]]
            et_time_obj = time(parts[0], parts[1])
        except ValueError:
            et_time_obj = None

    calendar_unverified = False
    if ev_date_obj and st_time_obj:
        if et_time_obj is None:
            et_time_obj = end_time_for(
                st_time_obj,
                current_data.get("duration_hours")
                or calculate_smart_quote(profile, config, members_count=current_data.get("members_count"))["duration_hours"],
            )
        availability_ok, availability_reason = check_profile_availability_summary(
            db,
            profile,
            ev_date_obj,
            st_time_obj,
            et_time_obj,
            config,
        )
        if availability_reason == CALENDAR_UNVERIFIED:
            calendar_unverified, availability_ok, availability_reason = True, None, None
        elif not availability_ok:
            own_booking = client_own_booking(
                db,
                profile=profile,
                conversation=conversation,
                event_date=ev_date_obj,
                start_time=st_time_obj,
                end_time=et_time_obj,
            )

    # 5b. «¿Hay algo más económico?»: primero se ofrece el paquete inmediatamente más barato; sin uno, se
    #     aplica el descuento máximo que configuró el músico (si lo hay).
    extra_note: str | None = None
    asks_discount = bool(newly_extracted.get("requested_discount"))
    if asked_cheaper:
        option = cheaper_option(
            profile,
            config,
            members_count=current_data.get("members_count"),
            duration_hours=current_data.get("duration_hours"),
        )
        if option:
            current_data["members_count"] = option["members_count"]
            extra_note = f"Para algo más económico te propongo *{option['package_name']}*."
        elif float(config.max_discount_amount or 0) > 0 or float(config.max_discount_percent or 0) > 0:
            asks_discount = True
    path_step: str | None = None
    if asks_discount and reply_path.step_action(config, "discount") != "auto":
        asks_discount, path_step = False, "discount"  # la rebaja la ve el músico: no se descuenta nada
        current_data.pop("requested_discount", None)
    if asks_discount:
        current_data["requested_discount"] = True
        # Desde lo guardado antes de este mensaje: si el motor con herramientas ya lo contó y falló, no se cuenta dos veces.
        current_data["discount_round"] = round_before + 1

    # 5b. Si hay anillos de cobertura configurados pero falta lat/lng, intentar geocodificar con Google Maps
    has_rings = bool(
        list(getattr(config, "coverage_rings", None) or [])
        or list(getattr(profile, "coverage_rings", None) or [])
    )
    if (
        has_rings
        and (current_data.get("event_lat") is None or current_data.get("event_lng") is None)
        and (current_data.get("location_address") or current_data.get("location_city"))
    ):
        addr_query = ", ".join(
            p
            for p in (
                str(current_data.get("location_address") or "").strip(),
                str(current_data.get("location_city") or "").strip(),
            )
            if p
        )
        geo = geocode_address_google(addr_query)
        if geo is not None:
            current_data["event_lat"], current_data["event_lng"] = geo
            current_data["coords_source"] = "geocode"

    # 5c. Calcular distancia/tiempo real en auto (Google Routes API) una sola vez por par de coordenadas
    c_lat = (
        config.coverage_center_lat
        if getattr(config, "coverage_center_lat", None) is not None
        else getattr(profile, "coverage_center_lat", None)
    )
    c_lng = (
        config.coverage_center_lng
        if getattr(config, "coverage_center_lng", None) is not None
        else getattr(profile, "coverage_center_lng", None)
    )
    if (
        c_lat is not None
        and c_lng is not None
        and current_data.get("event_lat") is not None
        and current_data.get("event_lng") is not None
    ):
        route_key = f"{float(c_lat):.4f},{float(c_lng):.4f}->{float(current_data['event_lat']):.4f},{float(current_data['event_lng']):.4f}"
        if current_data.get("route_coords_key") != route_key:
            route = compute_driving_route_google(
                float(c_lat),
                float(c_lng),
                float(current_data["event_lat"]),
                float(current_data["event_lng"]),
            )
            current_data["route_coords_key"] = route_key
            current_data.pop("driving_distance_km", None)
            current_data.pop("driving_duration_minutes", None)
            if route is not None:
                current_data["driving_distance_km"], current_data["driving_duration_minutes"] = route

    # 6. Calcular cotización inteligente según reglas del perfil
    quote = calculate_smart_quote(
        profile,
        config,
        members_count=current_data.get("members_count"),
        duration_hours=current_data.get("duration_hours"),
        zone_or_city=current_data.get("location_city"),
        address=current_data.get("location_address"),
        event_lat=current_data.get("event_lat"),
        event_lng=current_data.get("event_lng"),
        driving_distance_km=current_data.get("driving_distance_km"),
        driving_duration_minutes=current_data.get("driving_duration_minutes"),
        start_time=st_time_obj,
        event_date=ev_date_obj,
        requested_discount=bool(current_data.get("requested_discount")),
        discount_round=int(current_data.get("discount_round") or 0),
    )
    if asks_discount and extra_note is None and not quote["discount_applied"] and quote.get("negotiation_note"):
        extra_note = _no_discount_yet_note(config)
    current_data["calculated_price"] = quote["final_price"]
    current_data["quote_summary"] = quote["summary"]
    conversation.extracted_data = current_data

    # 7. Si está fuera de cobertura, escalar al músico
    booking_link: BookingLink | None = None
    booking_link_url: str | None = None

    rules_reason = escalation_reason(
        get_escalation_rules(config),
        guests_count=current_data.get("guests_count"),
        event_date=ev_date_obj,
        config=config,
    )
    if calendar_unverified and not quote.get("out_of_coverage"):
        rules_reason = rules_reason or CALENDAR_UNVERIFIED
    from app.services.assistant_agent import musician_offer

    offered = musician_offer(conversation)
    if offered and round(float(quote["final_price"] or 0), 2) not in offered:
        rules_reason = rules_reason or MUSICIAN_PRICE_REASON
    handoff_reason = OUT_OF_COVERAGE_REASON if quote.get("out_of_coverage") else rules_reason
    if own_booking is not None:
        handoff_reason = rules_reason = None  # ya reservó y pagó ese show: no hay nada que derivar
        quote["out_of_coverage"] = False
    closed_name = closed_reason(config, ev_date_obj) if own_booking is None else None
    if closed_name:
        handoff_reason = rules_reason = None  # ese día no atiende: se ofrece otra fecha
        quote["out_of_coverage"] = False
    # El músico ya vio esta derivación y reactivó la IA: una pregunta suelta se contesta sin volver a derivar.
    handoff_seen = bool(
        handoff_reason
        and current_data.get("escalation_seen") == handoff_reason[:255]
        and not data_changed
        and (_classify_followup(clean_text) or match_faq(list_entries(db, profile.id), clean_text))
    )
    data_complete = bool(
        availability_ok is True
        and ev_date_obj is not None
        and st_time_obj is not None
        and current_data.get("event_type")
        and current_data.get("location_address")
        and _has_district(current_data, profile, config)
    )
    # 7b. El camino que definió el músico. Una respuesta que él enseñó para esa pregunta va antes.
    outcome: reply_path.Outcome | None = None
    hide_price = reply_path.hides_price(config)
    if not handoff_reason and own_booking is None and not closed_name and not current_data.get("date_conflict"):
        asked = path_step is not None
        if reply_path.wants_call(clean_text) and reply_path.step_action(config, "call") != "auto":
            path_step, asked = "call", True
        elif path_step is None and hide_price and reply_path.asks_price(clean_text):
            path_step, asked = "price", True
        elif path_step is None and data_complete and reply_path.step_action(config, "booking") != "auto":
            path_step, asked = "booking", data_changed
        if path_step and not (
            path_step == "price" and match_faq(list_entries(db, profile.id), clean_text) is not None
        ):
            outcome = reply_path.run_step(
                config, conversation, current_data, path_step, now=now_lima, asked_now=asked and resume is None
            )
        if outcome is not None and outcome.repeated:
            outcome = None
        conversation.extracted_data = dict(current_data)

    if handoff_reason and not handoff_seen:
        client_label = conversation.client_name or conversation.client_phone or "Chat"
        escalate_to_musician(
            db,
            user=user,
            conversation=conversation,
            reason=handoff_reason,
            message=(
                f"Un cliente ({client_label}) consultó por un evento fuera de tus zonas configuradas."
                if quote.get("out_of_coverage")
                else f"Un cliente ({client_label}): {handoff_reason}."
            ),
        )
    elif handoff_seen:
        pass  # sin enlace automático: el precio de este evento lo acuerda el músico
    elif outcome is not None:
        if outcome.handoff:
            client_label = conversation.client_name or conversation.client_phone or "Chat"
            escalate_to_musician(
                db,
                user=user,
                conversation=conversation,
                reason=outcome.handoff,
                message=f"Un cliente ({client_label}): {outcome.handoff}.",
            )
    elif data_complete and reply_path.step_action(config, "booking") == "auto":
        # ¡Tenemos todos los datos clave y el horario está libre! Generar el BookingLink pre-llenado en Chivapp
        booking_link = _create_or_update_prefilled_booking_link(
            db,
            profile=profile,
            conversation=conversation,
            extracted=current_data,
            quote=quote,
            source="assistant_whatsapp" if channel_type == "whatsapp" else "assistant_simulator",
        )
        frontend_base = (getattr(settings, "FRONTEND_URL", None) or "https://chiv.app").rstrip("/")
        booking_link_url = f"{frontend_base}/p/{booking_link.token}"
        conversation.status = "link_sent"

    # 8. Generar respuesta del asistente y guardarla en el historial
    first_reply = not any(isinstance(m, dict) and m.get("sender") == "assistant" for m in conversation.messages or [])
    reply_text = _path_reply(profile, outcome) if outcome is not None else _build_assistant_reply(
        profile=profile,
        config=config,
        conversation=conversation,
        user_message=clean_text,
        extracted=current_data,
        quote=quote,
        availability_ok=availability_ok,
        availability_reason=availability_reason,
        booking_link_url=booking_link_url,
        usage_db=db,
        usage_user_id=user.id,
        data_changed=data_changed,
        extra_note=extra_note,
        escalation_note=rules_reason if not quote.get("out_of_coverage") else None,
        handoff_seen=handoff_seen,
        own_booking=own_booking,
        carries_booking_data=any(
            newly_extracted.get(k) for k in ("event_date", "start_time", "location_address", "location_city", "date_conflict")
        ),
        # Si el motor con herramientas ya falló o se pasó de tiempo, el respaldo responde con plantillas, sin otra
        # llamada al modelo (acota el tiempo del turno y evita pagar dos veces).
        # Si el precio lo da el músico tampoco redacta el modelo: podría mencionarlo.
        allow_model=not agent_failed and not hide_price,
        closed_name=closed_name,
        hide_price=hide_price,
    )
    if first_reply and outcome is not None and not outcome.handoff:
        reply_text = f"¡Hola! Gracias por escribir a **{profile.stage_name or 'nuestra agrupación'}**.\n\n{reply_text}"
    if first_reply and conversation.status not in SILENT_STATUSES:
        start_state = dict(conversation.extracted_data or {})
        start = reply_path.run_step(config, conversation, start_state, "start", now=now_lima)
        conversation.extracted_data = start_state
        if start is not None and start.text and start.text not in reply_text:
            reply_text = f"{reply_text}\n\n{start.text}"

    sent = finish(reply_text, booking_link)

    return {
        "conversation": conversation,
        "profile": profile,
        "reply": reply_text if sent else None,
        "quote": None if hide_price and booking_link is None else quote,
        "booking_link": booking_link,
        "booking_link_url": booking_link_url,
    }
