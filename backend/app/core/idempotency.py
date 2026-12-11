"""Idempotency-Key store for mutating endpoints (`POST /api/orders`, `POST /api/reservations`).

When a mobile or slow client times out while the server commits an order or booking, retrying
with the same `Idempotency-Key` header returns the original `201 Created` payload instead of
failing with `cart_empty` or creating duplicate reservations.

A request first claims its key. Only one request per key runs at a time: a retry that arrives
while the first attempt is still being saved gets `409 request_in_progress` instead of running
in parallel and creating a second booking. A failed attempt releases its key so the client can
retry it.
"""

import json
import logging
import threading
import time
from typing import Annotated, Any

from fastapi import Depends, Request
from redis import Redis
from redis.exceptions import RedisError

from app.core.config import Settings, get_settings
from app.core.errors import ConflictError

logger = logging.getLogger(__name__)

DEFAULT_IDEMPOTENCY_TTL = 300
# A claim expires on its own if the process holding it dies, so the key is not stuck for the
# full result TTL; a request still running after this long has failed anyway.
PENDING_TTL = 60
# Stored while a request runs; a real payload is always a JSON object.
PENDING = "__pending__"


def _in_progress() -> ConflictError:
    return ConflictError(
        "An earlier attempt of this request is still being processed. Wait a moment and retry.",
        code="request_in_progress",
    )


def _usable(key: str | None) -> bool:
    return bool(key and key.strip())


class IdempotencyStore:
    """In-memory idempotency store with TTL."""

    def __init__(self, *, ttl_seconds: int = DEFAULT_IDEMPOTENCY_TTL) -> None:
        self.ttl_seconds = ttl_seconds
        self._lock = threading.Lock()
        self._entries: dict[str, tuple[float, Any]] = {}

    def _compose_key(self, scope: str, key: str) -> str:
        return f"{scope}:{key.strip()}"

    def _live(self, ckey: str) -> Any | None:
        """The stored value, dropping it once expired. Caller holds the lock."""
        entry = self._entries.get(ckey)
        if entry is None:
            return None
        expires_at, payload = entry
        if expires_at <= time.monotonic():
            self._entries.pop(ckey, None)
            return None
        return payload

    def get(self, scope: str, key: str | None) -> Any | None:
        if not _usable(key):
            return None
        with self._lock:
            payload = self._live(self._compose_key(scope, key))
        return None if payload == PENDING else payload

    def claim(self, scope: str, key: str | None) -> Any | None:
        """The earlier result to replay, or None once this request may run.

        Raises ConflictError while another request with the same key is running.
        """
        if not _usable(key):
            return None
        ckey = self._compose_key(scope, key)
        with self._lock:
            payload = self._live(ckey)
            if payload == PENDING:
                raise _in_progress()
            if payload is not None:
                return payload
            self._entries[ckey] = (time.monotonic() + PENDING_TTL, PENDING)
            return None

    def release(self, scope: str, key: str | None) -> None:
        """Frees a claim whose request failed, so a retry runs instead of being refused."""
        if not _usable(key):
            return
        ckey = self._compose_key(scope, key)
        with self._lock:
            if self._live(ckey) == PENDING:
                self._entries.pop(ckey, None)

    def set(self, scope: str, key: str | None, payload: Any) -> None:
        if not _usable(key):
            return
        ckey = self._compose_key(scope, key)
        with self._lock:
            self._entries[ckey] = (time.monotonic() + self.ttl_seconds, payload)


class RedisIdempotencyStore(IdempotencyStore):
    """Shared Redis-backed idempotency store across uvicorn workers."""

    def __init__(
        self,
        client: Redis,
        *,
        prefix: str = "dateno",
        ttl_seconds: int = DEFAULT_IDEMPOTENCY_TTL,
    ) -> None:
        super().__init__(ttl_seconds=ttl_seconds)
        self._redis = client
        self._prefix = prefix
        self._fallback = IdempotencyStore(ttl_seconds=ttl_seconds)

    def _redis_key(self, scope: str, key: str) -> str:
        return f"{self._prefix}:idem:{scope}:{key.strip()}"

    def _read(self, scope: str, key: str) -> Any | None:
        raw = self._redis.get(self._redis_key(scope, key))
        if raw is None or raw == PENDING:
            return raw
        return json.loads(raw)

    def get(self, scope: str, key: str | None) -> Any | None:
        if not _usable(key):
            return None
        try:
            payload = self._read(scope, key)
        except (RedisError, json.JSONDecodeError):
            logger.warning("Redis idempotency read failed; using fallback", exc_info=True)
            return self._fallback.get(scope, key)
        return None if payload == PENDING else payload

    def claim(self, scope: str, key: str | None) -> Any | None:
        if not _usable(key):
            return None
        try:
            # SET NX is the atomic step: of several workers racing on one key, exactly one
            # stores the marker and runs; a read-then-write would let all of them through.
            if self._redis.set(self._redis_key(scope, key), PENDING, nx=True, ex=PENDING_TTL):
                return None
            payload = self._read(scope, key)
        except (RedisError, json.JSONDecodeError):
            logger.warning("Redis idempotency claim failed; using fallback", exc_info=True)
            return self._fallback.claim(scope, key)
        if payload is None:
            # The earlier claim expired between SET and GET; take the key again.
            return self.claim(scope, key)
        if payload == PENDING:
            raise _in_progress()
        return payload

    def release(self, scope: str, key: str | None) -> None:
        if not _usable(key):
            return
        self._fallback.release(scope, key)
        try:
            if self._redis.get(self._redis_key(scope, key)) == PENDING:
                self._redis.delete(self._redis_key(scope, key))
        except RedisError:
            # The claim still expires after PENDING_TTL.
            logger.warning("Redis idempotency release failed", exc_info=True)

    def set(self, scope: str, key: str | None, payload: Any) -> None:
        if not _usable(key):
            return
        self._fallback.set(scope, key, payload)
        try:
            self._redis.setex(
                self._redis_key(scope, key),
                self.ttl_seconds,
                json.dumps(payload),
            )
        except (RedisError, TypeError):
            logger.warning("Redis idempotency write failed", exc_info=True)


def build_idempotency_store(settings: Settings | None = None) -> IdempotencyStore:
    cfg = settings or get_settings()
    if not cfg.redis_configured:
        return IdempotencyStore()
    client = Redis.from_url(
        cfg.redis_url,
        decode_responses=True,
        socket_connect_timeout=2,
        socket_timeout=2,
    )
    return RedisIdempotencyStore(client, prefix=cfg.redis_key_prefix)


def get_idempotency_store(request: Request) -> IdempotencyStore:
    store: IdempotencyStore | None = getattr(request.app.state, "idempotency_store", None)
    if store is None:
        store = IdempotencyStore()
        request.app.state.idempotency_store = store
    return store


IdempotencyDep = Annotated[IdempotencyStore, Depends(get_idempotency_store)]
