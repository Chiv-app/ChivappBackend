"""Lugares por palabras completas y cambios de la reserva (I1 e I7)."""

from datetime import time
from types import SimpleNamespace

import pytest

from app.services.assistant_reservation import address_places, end_time_for, match_zone, reconcile_changes
from app.services.musician_assistant import _has_district, calculate_smart_quote

ZONES = [
    {"zone": "Lima", "surcharge": 0.0},
    {"zone": "Comas", "surcharge": 50.0},
    {"zone": "San Juan", "surcharge": 20.0},
    {"zone": "San Juan de Lurigancho", "surcharge": 80.0},
    {"zone": "Miraflores / Surco", "surcharge": 30.0},
]


def _profile(city="Lima"):
    return SimpleNamespace(
        location_city=city, details={}, price_per_hour=None, price_per_event=None, coverage_center_lat=None,
        coverage_center_lng=None, coverage_rings=[],
    )


def _config(zones=ZONES, hours=1.0):
    return SimpleNamespace(
        packages=[{"id": "p", "name": "Show", "members_count": 4, "duration_hours": hours, "price": 400.0}],
        additional_hour_price=100, zone_surcharges=zones, per_km_rate=None, night_surcharge_amount=0,
        night_surcharge_start_hour=23, special_date_surcharge_percent=0, max_discount_amount=0, max_discount_percent=0,
        negotiation_rules={}, coverage_center_lat=None, coverage_center_lng=None, coverage_rings=[],
    )


@pytest.mark.parametrize(
    ("address", "places"),
    [
        ("Jr. Lima 450, Comas", "comas"),
        ("Av. Arequipa 1200", ""),
        ("Jr. Los Pinos 123 Comas", "comas"),
        ("Salón Miraflores", ""),
        ("Plaza de Armas de Arequipa", "plaza de armas de arequipa"),
        (None, ""),
    ],
)
def test_de_una_direccion_solo_cuentan_el_distrito_y_la_ciudad(address, places):
    assert address_places(address) == places


@pytest.mark.parametrize(
    ("city", "address", "expected"),
    [
        ("Comas", "Jr. Miraflores 200", 50.0),
        ("Lima", "Jr. Los Pinos 123, Comas", 50.0),
        ("Comas, Lima", None, 50.0),
        ("San Juan de Lurigancho", None, 80.0),
        ("SURCO", None, 30.0),
        ("Lima", "Av. Arequipa 1200", 0.0),
    ],
)
def test_la_zona_se_elige_por_distrito_y_no_por_la_calle(city, address, expected):
    zone = match_zone(ZONES, city=city, address=address, base_city="Lima")
    assert zone is not None and zone["surcharge"] == expected


def test_no_confunde_partes_de_palabras():
    assert match_zone([{"zone": "Ica", "surcharge": 90}], city="Chiclayo", address="Mz. Ica 4, Huaricanga") is None
    quote = calculate_smart_quote(_profile(), _config(), zone_or_city="Barranco", address="Av. Tacna 400")
    assert quote["out_of_coverage"] is False
    assert calculate_smart_quote(_profile(), _config(), zone_or_city="Arequipa")["out_of_coverage"] is True


def test_el_nombre_de_la_calle_no_cuenta_como_distrito():
    assert _has_district({"location_address": "Av. Comas 120"}, _profile(), _config()) is False
    assert _has_district({"location_address": "Jr. Los Pinos 120, Comas"}, _profile(), _config()) is True


def test_cambiar_la_direccion_limpia_coordenadas_ruta_y_distrito():
    before = {
        "location_address": "Jr. Los Pinos 123", "location_city": "Comas", "event_lat": -11.9, "event_lng": -77.0,
        "coords_source": "geocode", "route_coords_key": "x", "driving_distance_km": 20.0, "driving_duration_minutes": 50,
        "calculated_price": 500.0,
    }
    state = {**before, "location_address": "Av. Larco 500"}
    reconcile_changes(before, state, {"location_address": "Av. Larco 500"})
    assert state == {"location_address": "Av. Larco 500"}


def test_completar_la_direccion_de_un_pin_conserva_el_pin():
    before = {"event_lat": -11.9, "event_lng": -77.0, "coords_source": "pin"}
    state = {**before, "location_address": "Jr. Los Pinos 123"}
    reconcile_changes(before, state, {"location_address": "Jr. Los Pinos 123"})
    assert state["event_lat"] == -11.9


def test_un_dato_que_no_es_del_lugar_no_borra_las_coordenadas():
    before = {"location_address": "Jr. Los Pinos 123", "event_lat": -11.9, "event_lng": -77.0, "coords_source": "geocode"}
    state = {**before, "event_type": "Boda"}
    reconcile_changes(before, state, {"event_type": "Boda"})
    assert state["event_lat"] == -11.9


def test_la_hora_de_fin_sigue_a_la_hora_de_inicio_y_a_la_duracion():
    state = {"start_time": "20:00", "duration_hours": 2.0, "end_time": "21:00"}
    reconcile_changes({"start_time": "20:00", "end_time": "21:00", "duration_hours": 1.0}, state, {"duration_hours": 2.0})
    assert state["end_time"] == "22:00"
    before = dict(state)
    state["start_time"] = "21:30"
    reconcile_changes(before, state, {"start_time": "21:30"})
    assert state["end_time"] == "23:30"
    assert end_time_for(time(23, 0), 2) == time(1, 0)


def test_sin_duracion_pedida_la_cotizacion_usa_la_del_paquete():
    assert calculate_smart_quote(_profile(), _config(hours=2.0))["duration_hours"] == 2.0
    assert calculate_smart_quote(_profile(), _config(hours=2.0), duration_hours=3)["duration_hours"] == 3.0
