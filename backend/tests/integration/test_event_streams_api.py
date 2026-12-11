"""Live order and booking streams stay open for minutes, so they must not pin a database
connection for that long: a few hundred open tabs would otherwise drain every pool."""

from collections.abc import Iterator

import pytest
from sqlalchemy.orm import Session

from app.core.db import get_db
from app.core.events import EventBroker, format_sse
from tests.integration.test_orders_api import checkout, fill_cart

# frozen_clock is autouse: bookings are validated against the same fixed day as there.
from tests.integration.test_reservations_api import book, frozen_clock  # noqa: F401


class ProbeBroker(EventBroker):
    """Records, once the stream starts, whether any request session still holds a transaction."""

    def __init__(self, sessions: list[Session]) -> None:
        super().__init__()
        self.sessions = sessions
        self.open_transactions: list[bool] | None = None

    async def stream(self, channel, initial, *, once=False, timeout_seconds=15.0):
        self.open_transactions = [s.in_transaction() for s in self.sessions]
        yield format_sse("snapshot", initial)


@pytest.fixture
def probe(client, db_session_factory) -> ProbeBroker:
    sessions: list[Session] = []

    def tracked_db() -> Iterator[Session]:
        with db_session_factory() as session:
            sessions.append(session)
            yield session

    client.app.dependency_overrides[get_db] = tracked_db
    broker = ProbeBroker(sessions)
    client.app.state.event_broker = broker
    return broker


def test_order_stream_releases_its_database_session(shopper, catalog, probe):
    fill_cart(shopper, catalog, pho_bo=1)
    order_id = checkout(shopper).json()["id"]
    probe.sessions.clear()  # only the stream request's own session matters

    res = shopper.get(f"/api/orders/{order_id}/stream")

    assert res.status_code == 200
    assert "event: snapshot" in res.text
    assert probe.open_transactions == [False]


def test_reservation_stream_releases_its_database_session(shopper, catalog, probe):
    reservation_id = book(shopper, catalog).json()["id"]
    probe.sessions.clear()

    res = shopper.get(f"/api/reservations/{reservation_id}/stream")

    assert res.status_code == 200
    assert "event: snapshot" in res.text
    assert probe.open_transactions == [False]
