import runpy
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.core.config import Settings, get_settings
from app.core.rate_limit import API_WRITES, LOGIN, PASSWORD_RESET_PER_EMAIL, REGISTER
from app.main import create_app
from app.modules.auth.service import PUBLIC_SEED_PASSWORD_HASH
from app.modules.users.models import Role, User
from tests.data import USER


def login(client: TestClient, email: str = "nobody@example.com"):
    return client.post("/api/auth/login", json={"email": email, "password": "wrong-password"})


def assert_rate_limited(response, window: int) -> None:
    assert response.status_code == 429
    body = response.json()
    assert body["code"] == "rate_limited"
    assert 0 < body["params"]["seconds"] <= window
    assert response.headers["Retry-After"] == str(body["params"]["seconds"])


class TestRouteLimits:
    def test_login_attempts_are_limited_per_address(self, client):
        # A new email each time, so the per-email failure count never steps in.
        for n in range(LOGIN.requests):
            assert login(client, f"nobody{n}@example.com").status_code == 401

        assert_rate_limited(login(client), LOGIN.seconds)
        # The limit is on the caller, not the account they try.
        assert_rate_limited(login(client, "someone-else@example.com"), LOGIN.seconds)

    def test_sign_ups_are_limited_per_address(self, client):
        for n in range(REGISTER.requests):
            account = {**USER, "email": f"user{n}@example.com", "phone": f"090000000{n}"}
            assert client.post("/api/auth/register", json=account).status_code == 201

        response = client.post(
            "/api/auth/register", json={**USER, "email": "late@example.com", "phone": "0911111111"}
        )
        assert_rate_limited(response, REGISTER.seconds)

    def test_reset_emails_are_limited_per_address_whatever_its_case(self, client, registered_user):
        def forgot(email):
            return client.post("/api/auth/password/forgot", json={"email": email})

        for _ in range(PASSWORD_RESET_PER_EMAIL.requests):
            assert forgot(USER["email"]).status_code == 202

        assert_rate_limited(forgot(USER["email"].upper()), PASSWORD_RESET_PER_EMAIL.seconds)
        # Unknown addresses are counted the same, and other inboxes are unaffected.
        assert forgot("other@example.com").status_code == 202

    def test_verification_emails_are_limited_per_account(self, logged_in_client, outbox):
        for _ in range(3):
            assert logged_in_client.post("/api/auth/email/verification").status_code == 202

        response = logged_in_client.post("/api/auth/email/verification")
        assert_rate_limited(response, 900)
        assert len(outbox.sent) == 3

    def test_limits_can_be_switched_off(self, client, monkeypatch):
        monkeypatch.setattr(get_settings(), "rate_limits_enabled", False)
        for n in range(LOGIN.requests + 1):
            assert login(client, f"nobody{n}@example.com").status_code == 401


class TestApiWideLimit:
    def test_writes_are_limited_across_endpoints(self, client):
        for _ in range(API_WRITES.requests):
            assert client.post("/api/auth/logout").status_code == 204

        assert_rate_limited(client.post("/api/cart/items", json={}), API_WRITES.seconds)
        # Reads have their own allowance, and the health check is never limited.
        assert client.get("/api/auth/me").status_code == 401
        assert client.get("/api/health").status_code == 200

    def test_each_app_counts_on_its_own(self, client):
        for _ in range(API_WRITES.requests):
            client.post("/api/auth/logout")

        with TestClient(create_app()) as fresh:
            fresh.get("/api/health")
            fresh.headers["X-CSRF-Token"] = fresh.cookies[get_settings().csrf_cookie_name]
            assert fresh.post("/api/auth/logout").status_code == 204


class TestHeaders:
    def test_api_responses_are_hardened_and_never_cached(self, client):
        response = client.get("/api/health")

        assert response.headers["X-Content-Type-Options"] == "nosniff"
        assert response.headers["X-Frame-Options"] == "DENY"
        assert response.headers["Referrer-Policy"] == "strict-origin-when-cross-origin"
        assert response.headers["Cache-Control"] == "no-store"

    def test_errors_carry_the_headers_too(self, client):
        response = client.get("/api/auth/me")
        assert response.status_code == 401
        assert response.headers["X-Content-Type-Options"] == "nosniff"

    def test_media_is_hardened_but_cacheable(self, client, media_dir):
        (media_dir / "products" / "pho.jpg").write_bytes(b"\xff\xd8\xff")

        response = client.get("/media/products/pho.jpg")

        assert response.status_code == 200
        assert response.headers["X-Content-Type-Options"] == "nosniff"
        assert "no-store" not in response.headers.get("Cache-Control", "")


class TestProduction:
    def test_api_docs_are_hidden(self, monkeypatch):
        monkeypatch.setattr(get_settings(), "app_env", "production")
        with TestClient(create_app()) as client:
            assert client.get("/api/docs").status_code == 404
            assert client.get("/api/openapi.json").status_code == 404

    def test_api_docs_are_served_locally(self):
        with TestClient(create_app()) as client:
            assert client.get("/api/openapi.json").status_code == 200

    @pytest.mark.parametrize("secret", ["change-me-in-production", "too-short"])
    def test_refuses_to_start_without_a_real_secret(self, secret):
        with pytest.raises(ValidationError, match="SECRET_KEY"):
            Settings(app_env="production", secret_key=secret)

    def test_accepts_a_long_random_secret(self):
        settings = Settings(app_env="production", secret_key="x" * 32)
        assert settings.secret_key == "x" * 32

    @pytest.mark.parametrize(
        "url", ["http://20.205.10.7:8000", "https://dateno.example.com", "http://dateno.vn"]
    )
    def test_local_mode_refuses_a_public_address(self, url):
        # Local mode seeds an admin with a published password and takes sandbox "payments".
        with pytest.raises(ValidationError, match="APP_ENV=local"):
            Settings(app_env="local", public_url=url)

    @pytest.mark.parametrize(
        "url", ["http://localhost:8000", "http://127.0.0.1:5173", "http://[::1]:8000"]
    )
    def test_local_mode_runs_on_this_machine(self, url):
        assert Settings(app_env="local", public_url=url).public_url == url

    def test_public_seed_password_never_signs_in_outside_local(self, client, db, monkeypatch):
        # A database first migrated in local mode keeps the seeded admin; its password is
        # in the README, so production must not accept it even if nobody changed it.
        db.add(
            User(
                name="Seed Admin",
                email="seed.admin@example.com",
                phone="0811111111",
                password_hash=PUBLIC_SEED_PASSWORD_HASH,
                role=Role.ADMIN,
            )
        )
        db.commit()
        login = {"email": "seed.admin@example.com", "password": "12345678"}

        assert client.post("/api/auth/login", json=login).status_code == 200

        monkeypatch.setattr(get_settings(), "app_env", "production")
        refused = client.post("/api/auth/login", json=login)
        assert refused.status_code == 401
        assert refused.json()["code"] == "invalid_credentials"

    def test_seed_password_hash_matches_the_migration(self):
        migration = next(Path(__file__).parents[2].glob("alembic/versions/*_seed_local_admin.py"))
        namespace = runpy.run_path(str(migration))
        assert namespace["ADMIN_PASSWORD_HASH"] == PUBLIC_SEED_PASSWORD_HASH


class TestOutOfRangeValues:
    def test_huge_page_numbers_are_refused_not_crashing(self, client):
        response = client.get("/api/products", params={"page": 10**20})
        assert response.status_code == 422

    def test_ids_past_the_integer_range_are_a_bad_request(self, logged_in_client):
        response = logged_in_client.get(f"/api/orders/{2**63}")
        assert response.status_code == 400
        assert response.json()["code"] == "value_out_of_range"
