"""Horas en 12 h, avisos dirigidos a quien los lee y precios ordenados en todo el catálogo."""

from datetime import time

import pytest
from fastapi import HTTPException

from app.core.timezone import clock_12h
from app.models.booking import BookingStatus
from app.models.musician_profile import AvailabilityType
from app.services.availability_match import assert_musician_available

from tests.integration.test_booking_flow_dec23 import World
from tests.integration.test_search_profile_filters import _published

pytestmark = pytest.mark.db


@pytest.fixture
def world(db_session, client):
    yield World(db_session, client)
    client.headers.pop("X-Musician-Profile-Id", None)


@pytest.mark.parametrize(
    ("value", "text"),
    [
        (time(0, 0), "12:00 a. m."),
        (time(9, 5), "9:05 a. m."),
        (time(12, 0), "12:00 p. m."),
        (time(20, 30), "8:30 p. m."),
    ],
)
def test_the_clock_reads_the_same_everywhere(value, text):
    assert clock_12h(value) == text


def test_a_clash_speaks_to_whoever_reads_it(world):
    booking = world.booking(status=BookingStatus.payment_retained)
    args = (world.db, booking.musician_id, booking.event_date, booking.start_time, booking.end_time)

    with pytest.raises(HTTPException) as own:
        assert_musician_available(*args, respect_published_hours=False)
    with pytest.raises(HTTPException) as client_side:
        assert_musician_available(*args)

    assert own.value.detail == "Ya tienes una reserva a esa hora."
    assert client_side.value.detail == "El músico ya tiene una reserva a esa hora."


def _priced(db, name, kind, event=None, hour=None):
    profile = _published(db, name)
    profile.availability_type = kind
    profile.price_per_event = event
    profile.price_per_hour = hour
    db.commit()


@pytest.fixture
def catalog(db_session, client):
    _priced(db_session, "Caro", AvailabilityType.per_event, event=900)
    _priced(db_session, "Barato", AvailabilityType.both, event=300, hour=150)
    # Conserva un precio por evento antiguo que ya no ofrece.
    _priced(db_session, "Por hora", AvailabilityType.hourly, event=100, hour=200)

    def search(**filters):
        res = client.post("/api/v1/musicians/search", json=filters)
        assert res.status_code == 200, res.text
        return res.json()

    return search


def test_price_order_covers_every_page(catalog):
    first = catalog(sort_by="price_asc", limit=1)
    second = catalog(sort_by="price_asc", limit=1, skip=1)
    third = catalog(sort_by="price_asc", limit=1, skip=2)
    assert [r[0]["stage_name"] for r in (first, second, third)] == ["Barato", "Caro", "Por hora"]
    assert [r["stage_name"] for r in catalog(sort_by="price_desc")] == ["Caro", "Barato", "Por hora"]


def test_hourly_musicians_show_their_real_price_and_stay_in_budget_searches(catalog):
    hourly = next(r for r in catalog() if r["stage_name"] == "Por hora")
    assert (hourly["price_per_event"], hourly["price_per_hour"]) == (None, 200.0)
    assert {r["stage_name"] for r in catalog(max_price_per_event=400)} == {"Barato", "Por hora"}
    assert {r["stage_name"] for r in catalog(max_price_per_event=180)} == set()
    assert {r["stage_name"] for r in catalog(min_price_per_event=500)} == {"Caro", "Por hora"}


def test_unknown_order_is_rejected(client):
    assert client.post("/api/v1/musicians/search", json={"sort_by": "x"}).status_code == 422


def test_opening_the_assistant_twice_at_once_does_not_fail(world):
    """La pantalla pide varias cosas a la vez: la segunda petición encuentra la fila recién creada por la primera."""
    from app.db.insert_once import insert_once
    from app.models.musician_assistant import MusicianWhatsAppChannel
    from app.services.musician_assistant import get_or_create_whatsapp_channel

    user = world.musician.user
    first = get_or_create_whatsapp_channel(world.db, user)
    late = MusicianWhatsAppChannel(user_id=user.id, webhook_verify_token="otro", is_active=True)

    def find():
        return world.db.query(MusicianWhatsAppChannel).filter_by(user_id=user.id).first()

    assert insert_once(world.db, late, find).id == first.id
    assert world.db.query(MusicianWhatsAppChannel).filter_by(user_id=user.id).count() == 1
