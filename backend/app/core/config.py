from datetime import time
from functools import lru_cache
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

BACKEND_DIR = Path(__file__).resolve().parents[2]


DEFAULT_SECRET_KEY = "change-me-in-production"
MIN_SECRET_KEY_LENGTH = 32
LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    app_env: Literal["local", "test", "production"] = "local"
    secret_key: str = DEFAULT_SECRET_KEY

    database_url: str = "postgresql+psycopg://postgres:postgres@localhost:5432/food_ordering_db"
    db_pool_size: int = 20
    db_max_overflow: int = 20
    db_pool_timeout: int = 30
    db_pool_recycle: int = 1800

    # Shared store for rate limits, brute-force counters, phantom reset codes and email queue
    # across uvicorn workers. Empty falls back to in-process memory for local dev and unit tests.
    redis_url: str = ""
    redis_key_prefix: str = "dateno"

    # Uploaded and seeded images; served at /media. Mount a volume here in production.
    media_dir: Path = BACKEND_DIR / "media"
    media_url: str = "/media"

    # Cookies are only marked Secure outside local development, where the dev server is plain HTTP.
    session_cookie_name: str = "dateno_session"
    csrf_cookie_name: str = "dateno_csrf"
    session_ttl_hours: int = 12
    remember_me_ttl_days: int = 7

    otp_ttl_minutes: int = 15
    otp_max_attempts: int = 5

    # Booking rules are evaluated in the restaurant's local time, not the server's.
    restaurant_timezone: str = "Asia/Ho_Chi_Minh"
    reservation_max_days_ahead: int = 3
    reservation_max_guests: int = 10
    reservation_slot_max_guests: int = 40
    # First and last time a table can be booked for; the kitchen closes an hour after.
    reservation_opening_time: time = time(10, 0)
    reservation_last_seating_time: time = time(21, 0)

    # Off only for end-to-end suites, which sign up many accounts from one address in seconds.
    # Failed sign-ins and reset codes are always counted.
    rate_limits_enabled: bool = True

    # Where customers reach the site; MoMo sends them back here and posts results to it.
    public_url: str = "http://localhost:8000"

    # Live MoMo payments once all three are set; locally without them, a built-in sandbox.
    momo_partner_code: str = ""
    momo_access_key: str = ""
    momo_secret_key: str = ""
    # MoMo's test environment; https://payment.momo.vn takes real money.
    momo_endpoint: str = "https://test-payment.momo.vn"

    # "json" writes one object per line, for log collectors; "text" is easier to read by eye.
    log_format: Literal["text", "json"] = "text"
    # Errors go to Sentry when set; the share of requests also traced for performance.
    sentry_dsn: str = ""
    sentry_traces_sample_rate: float = 0.0

    smtp_host: str = "smtp.gmail.com"
    smtp_port: int = 587
    smtp_username: str = ""
    smtp_password: str = ""
    smtp_use_tls: bool = True
    smtp_use_ssl: bool = False
    smtp_timeout_seconds: int = 10
    smtp_max_retries: int = 3
    mail_from: str = ""
    email_worker_enabled: bool = False

    @model_validator(mode="after")
    def _production_needs_a_real_secret(self) -> "Settings":
        # The key signs one-time codes; a guessable one would let anyone forge them.
        if self.app_env == "production" and (
            self.secret_key == DEFAULT_SECRET_KEY or len(self.secret_key) < MIN_SECRET_KEY_LENGTH
        ):
            raise ValueError(
                f"SECRET_KEY must be set to a random value of at least {MIN_SECRET_KEY_LENGTH} "
                "characters in production."
            )
        return self

    @model_validator(mode="after")
    def _local_mode_stays_on_this_machine(self) -> "Settings":
        # Local mode seeds an admin whose password is published, prints sign-in codes to the
        # log, takes sandbox "payments" that charge nothing and serves cookies without Secure.
        # A public address means the site is reachable by others, where none of that is safe.
        if self.app_env == "local" and urlsplit(self.public_url).hostname not in LOOPBACK_HOSTS:
            raise ValueError(
                f"APP_ENV=local only runs with PUBLIC_URL on this machine (got {self.public_url})."
                " Use APP_ENV=production for a server others can reach."
            )
        return self

    @property
    def is_local(self) -> bool:
        return self.app_env in ("local", "test")

    @property
    def momo_configured(self) -> bool:
        return bool(self.momo_partner_code and self.momo_access_key and self.momo_secret_key)

    @property
    def smtp_configured(self) -> bool:
        return bool(self.smtp_username and self.smtp_password)

    @property
    def redis_configured(self) -> bool:
        return bool(self.redis_url)


@lru_cache
def get_settings() -> Settings:
    return Settings()
