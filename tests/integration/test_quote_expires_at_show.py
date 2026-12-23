"""Una cotización pendiente vence al llegar la hora del show, aunque no hayan pasado 48 horas."""

from datetime import datetime, timedelta

from app.models.booking import BookingStatus
from tests.integration.test_booking_flow_dec23 import pytestmark, world  # noqa: F401


def test_pending_quote_expires_when_the_show_time_arrives(world):  # noqa: F811
    booking = world.booking(
        status=BookingStatus.accepted, ends_hours_ago=1, quoted_at=datetime.utcnow() - timedelta(hours=5)
    )
    assert world.get(booking)["status"] == "cancelled"


def test_pending_quote_stays_valid_before_the_show(world):  # noqa: F811
    booking = world.booking(
        status=BookingStatus.accepted, days=1, quoted_at=datetime.utcnow() - timedelta(hours=1)
    )
    assert world.get(booking)["status"] == "accepted"
