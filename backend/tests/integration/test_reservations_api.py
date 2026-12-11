import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import func, select

from app.core.config import get_settings
from app.core.errors import ConflictError
from app.modules.reservations import service as reservation_service
from app.modules.reservations.models import Reservation
from app.modules.reservations.schemas import ReservationIn
from tests.conftest import TEST_DATABASE_URL
from tests.data import USER
from tests.integration.conftest import register_and_login

VIETNAM = timezone(timedelta(hours=7))
NOW = datetime(2026, 10, 29, 18, 0, tzinfo=VIETNAM)
TODAY = NOW.date()


@pytest.fixture(autouse=True)
def frozen_clock(monkeypatch):
    monkeypatch.setattr(reservation_service, "restaurant_now", lambda: NOW)


def booking(catalog, **overrides) -> dict:
    return {
        "location_id": catalog.district1.id,
        "customer_name": "Vo Van F",
        "customer_phone": "0933333333",
        "reservation_date": (TODAY + timedelta(days=1)).isoformat(),
        "reservation_time": "19:30",
        "guest_count": 4,
        "special_requests": "  Window seat, please  ",
        **overrides,
    }


def book(client, catalog, **overrides):
    return client.post("/api/reservations", json=booking(catalog, **overrides))


class TestPolicy:
    def test_describes_bookable_window(self, client):
        assert client.get("/api/reservations/policy").json() == {
            "timezone": "Asia/Ho_Chi_Minh",
            "today": "2026-10-29",
            "last_bookable_date": "2026-11-01",
            "max_guests": 10,
            "opening_time": "10:00:00",
            "last_seating_time": "21:00:00",
        }


class TestCreate:
    def test_guest_can_book_without_account(self, client, catalog):
        response = book(client, catalog)

        assert response.status_code == 201
        body = response.json()
        assert body["status"] == "PENDING"
        assert body["location"]["name"]["en"] == "District 1"
        assert body["reservation_time"] == "19:30:00"
        assert body["special_requests"] == "Window seat, please"
        assert body["can_cancel"] is True

    def test_signed_in_booking_shows_in_my_reservations(self, client, catalog):
        book(client, catalog)  # anonymous booking must not be attributed later
        register_and_login(client, USER)
        mine = book(client, catalog, reservation_date="2026-10-31").json()

        assert [r["id"] for r in client.get("/api/reservations/mine").json()] == [mine["id"]]

    @pytest.mark.parametrize(
        ("day", "time"),
        [
            (TODAY, "18:30"),  # later today
            (TODAY + timedelta(days=3), "11:00"),  # last bookable day
            (TODAY + timedelta(days=1), "10:00"),  # opening
            (TODAY + timedelta(days=1), "21:00"),  # last seating
        ],
    )
    def test_accepts_dates_inside_window(self, client, catalog, day, time):
        response = book(client, catalog, reservation_date=day.isoformat(), reservation_time=time)
        assert response.status_code == 201

    @pytest.mark.parametrize(
        ("day", "time", "code"),
        [
            (TODAY + timedelta(days=4), "19:00", "date_too_far"),
            (TODAY - timedelta(days=1), "19:00", "date_in_past"),
            (TODAY, "17:59", "time_passed"),
            (TODAY, "18:00", "time_passed"),
            (TODAY + timedelta(days=1), "09:59", "outside_opening_hours"),
            (TODAY + timedelta(days=1), "21:01", "outside_opening_hours"),
        ],
    )
    def test_rejects_dates_outside_window(self, client, catalog, day, time, code):
        response = book(client, catalog, reservation_date=day.isoformat(), reservation_time=time)

        assert response.status_code == 400
        assert response.json()["code"] == code

    def test_limits_party_size(self, client, catalog):
        assert book(client, catalog, guest_count=10).status_code == 201
        too_many = book(client, catalog, guest_count=11)
        assert too_many.status_code == 400
        assert too_many.json()["code"] == "too_many_guests"
        assert too_many.json()["params"] == {"max_guests": 10}

    def test_enforces_branch_slot_capacity(self, client, catalog):
        for _ in range(4):
            assert book(client, catalog, guest_count=10).status_code == 201
        overflow = book(client, catalog, guest_count=1)
        assert overflow.status_code == 409
        assert overflow.json()["code"] == "slot_full"
        assert overflow.json()["params"] == {"available_seats": 0}

    @pytest.mark.skipif(
        not TEST_DATABASE_URL.startswith("postgresql"),
        reason="SQLite serialises every writer; the race needs real concurrent transactions",
    )
    def test_concurrent_bookings_never_overfill_a_slot(
        self, catalog, db_session_factory, monkeypatch
    ):
        # Widens the gap between counting the booked seats and inserting, so every booking
        # counts before any commits unless the check is serialised per branch.
        real_settings = reservation_service.get_settings

        def slow_settings():
            time.sleep(0.05)
            return real_settings()

        monkeypatch.setattr(reservation_service, "get_settings", slow_settings)
        data = ReservationIn(**booking(catalog, guest_count=10))
        start = threading.Barrier(6)

        def attempt() -> str:
            start.wait()
            with db_session_factory() as session:
                try:
                    reservation_service.create_reservation(session, None, data)
                    return "booked"
                except ConflictError as exc:
                    return exc.code

        with ThreadPoolExecutor(max_workers=6) as pool:
            outcomes = sorted(pool.map(lambda _: attempt(), range(6)))

        assert outcomes == ["booked"] * 4 + ["slot_full"] * 2
        with db_session_factory() as session:
            seated = session.scalar(select(func.sum(Reservation.guest_count)))
        assert seated == get_settings().reservation_slot_max_guests

    def test_idempotency_key_prevents_duplicate_bookings(self, client, catalog):
        headers = {"Idempotency-Key": "booking-retry-123"}
        first = client.post("/api/reservations", json=booking(catalog), headers=headers)
        second = client.post("/api/reservations", json=booking(catalog), headers=headers)
        assert first.status_code == 201
        assert second.status_code == 201
        assert first.json()["id"] == second.json()["id"]

    def test_concurrent_retries_with_one_key_book_once(self, client, catalog, monkeypatch):
        # A client that times out and retries while the first attempt is still being saved
        # must not get a second booking; holding the first one open makes the overlap certain.
        real_create = reservation_service.create_reservation
        first_inside = threading.Event()
        let_first_finish = threading.Event()

        def slow_create(*args, **kwargs):
            first_inside.set()
            let_first_finish.wait(5)
            return real_create(*args, **kwargs)

        monkeypatch.setattr(reservation_service, "create_reservation", slow_create)
        headers = {"Idempotency-Key": "booking-overlap-1"}

        with ThreadPoolExecutor(max_workers=1) as pool:
            first = pool.submit(
                client.post, "/api/reservations", json=booking(catalog), headers=headers
            )
            assert first_inside.wait(5)
            retry = client.post("/api/reservations", json=booking(catalog), headers=headers)
            let_first_finish.set()
            first_response = first.result(10)

        assert first_response.status_code == 201
        assert retry.status_code == 409
        assert retry.json()["code"] == "request_in_progress"
        replay = client.post("/api/reservations", json=booking(catalog), headers=headers)
        assert replay.status_code == 201
        assert replay.json()["id"] == first_response.json()["id"]

    def test_failed_attempt_frees_its_key(self, client, catalog):
        headers = {"Idempotency-Key": "booking-after-error"}
        failed = client.post(
            "/api/reservations", json=booking(catalog, location_id=999), headers=headers
        )
        assert failed.status_code == 400
        fixed = client.post("/api/reservations", json=booking(catalog), headers=headers)
        assert fixed.status_code == 201

    def test_unknown_branch(self, client, catalog):
        response = book(client, catalog, location_id=999)
        assert response.status_code == 400

    @pytest.mark.parametrize(
        "overrides",
        [
            {"guest_count": 0},
            {"customer_phone": "12345"},
            {"customer_name": "  "},
            {"reservation_date": "not-a-date"},
            {"reservation_time": "25:00"},
            {"special_requests": "x" * 1001},
        ],
    )
    def test_validates_fields(self, client, catalog, overrides):
        assert book(client, catalog, **overrides).status_code == 422


class TestMyReservations:
    def test_requires_sign_in(self, client):
        assert client.get("/api/reservations/mine").status_code == 401

    def test_latest_slot_first(self, client, catalog):
        register_and_login(client, USER)
        book(client, catalog, reservation_date="2026-10-30", reservation_time="12:00")
        book(client, catalog, reservation_date="2026-10-31", reservation_time="11:00")
        book(client, catalog, reservation_date="2026-10-30", reservation_time="20:00")

        slots = [
            (r["reservation_date"], r["reservation_time"])
            for r in client.get("/api/reservations/mine").json()
        ]
        assert slots == [
            ("2026-10-31", "11:00:00"),
            ("2026-10-30", "20:00:00"),
            ("2026-10-30", "12:00:00"),
        ]

    def test_cancel_pending_once(self, client, catalog):
        register_and_login(client, USER)
        reservation_id = book(client, catalog).json()["id"]

        cancelled = client.post(f"/api/reservations/{reservation_id}/cancel")

        assert cancelled.status_code == 200
        assert cancelled.json()["status"] == "CANCELLED"
        assert cancelled.json()["cancelled_at"] is not None
        assert client.post(f"/api/reservations/{reservation_id}/cancel").status_code == 409

    def test_cannot_cancel_someone_elses_or_anonymous_booking(self, client, catalog):
        anonymous_id = book(client, catalog).json()["id"]
        register_and_login(client, USER)
        own_id = book(client, catalog).json()["id"]
        client.post("/api/auth/logout")
        register_and_login(client, {**USER, "email": "z@example.com", "phone": "0944444444"})

        assert client.post(f"/api/reservations/{own_id}/cancel").status_code == 404
        assert client.post(f"/api/reservations/{anonymous_id}/cancel").status_code == 404
