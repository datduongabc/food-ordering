"""Server-Sent Events (SSE) broker with Redis Pub/Sub fan-out for real-time order and
reservation status updates across uvicorn workers.
"""

import asyncio
import contextlib
import json
import logging
import threading
from collections import defaultdict
from collections.abc import AsyncIterator
from typing import Annotated, Any

from fastapi import Depends, Request
from fastapi.responses import StreamingResponse
from redis import Redis
from redis.exceptions import RedisError
from sqlalchemy.orm import Session

from app.core.config import Settings, get_settings

logger = logging.getLogger(__name__)

Subscriber = tuple[asyncio.AbstractEventLoop, asyncio.Queue[dict[str, Any]]]


def format_sse(event: str, data: dict[str, Any]) -> str:
    return f"event: {event}\ndata: {json.dumps(data)}\n\n"


class EventBroker:
    """In-process pub/sub broker with optional Redis fan-out across workers.

    With Redis, every update goes through it, and each process's listener thread hands it to
    that process's open streams, the publishing process included. A worker's own queues alone
    would miss the streams the load balancer sent to the other workers.
    """

    LISTEN_POLL_SECONDS = 1.0
    RECONNECT_DELAY_SECONDS = 1.0

    def __init__(self, redis_client: Redis | None = None, *, prefix: str = "dateno") -> None:
        self._redis = redis_client
        self._prefix = prefix
        self._lock = threading.Lock()
        self._subscribers: dict[str, set[Subscriber]] = defaultdict(set)
        self._latest: dict[str, dict[str, Any]] = {}
        self._listener: threading.Thread | None = None
        self._stop = threading.Event()
        self.published_count = 0

    def _redis_channel(self, channel: str) -> str:
        return f"{self._prefix}:events:{channel}"

    def _redis_latest_key(self, channel: str) -> str:
        return f"{self._prefix}:events:latest:{channel}"

    def publish(self, channel: str, payload: dict[str, Any]) -> None:
        with self._lock:
            self.published_count += 1
            self._latest[channel] = payload

        if self._redis is not None:
            try:
                encoded = json.dumps(payload)
                self._redis.setex(self._redis_latest_key(channel), 3600, encoded)
                self._redis.publish(self._redis_channel(channel), encoded)
                return
            except RedisError:
                # Streams on other workers miss this one, but local ones still get it.
                logger.warning("Failed to publish SSE event to Redis channel %s", channel)
        self._deliver(channel, payload)

    def _deliver(self, channel: str, payload: dict[str, Any]) -> None:
        with self._lock:
            subscribers = list(self._subscribers.get(channel, ()))
        for loop, queue in subscribers:
            # Publishers run in the threadpool or the listener thread; asyncio queues may only
            # be touched from their own loop.
            with contextlib.suppress(RuntimeError):  # loop already closed
                loop.call_soon_threadsafe(_offer, queue, payload)

    def _ensure_listener(self) -> None:
        if self._redis is None:
            return
        with self._lock:
            if self._listener is not None and self._listener.is_alive():
                return
            subscribed = threading.Event()
            self._listener = threading.Thread(
                target=self._listen, args=(subscribed,), name="sse-redis-listener", daemon=True
            )
            self._listener.start()
        # Updates published before the subscription exists would be lost to this stream.
        subscribed.wait(timeout=2.0)

    def _listen(self, subscribed: threading.Event) -> None:
        assert self._redis is not None
        channel_prefix = self._redis_channel("")
        while not self._stop.is_set():
            pubsub = self._redis.pubsub(ignore_subscribe_messages=True)
            try:
                pubsub.psubscribe(f"{channel_prefix}*")
                subscribed.set()
                while not self._stop.is_set():
                    message = pubsub.get_message(timeout=self.LISTEN_POLL_SECONDS)
                    if message is None or message.get("type") != "pmessage":
                        continue
                    name = message["channel"]
                    if isinstance(name, bytes):
                        name = name.decode()
                    try:
                        payload = json.loads(message["data"])
                    except (TypeError, json.JSONDecodeError):
                        logger.warning("Dropping malformed SSE event on %s", name)
                        continue
                    self._deliver(name.removeprefix(channel_prefix), payload)
            except RedisError:
                logger.warning("SSE Redis listener lost its connection; reconnecting")
                self._stop.wait(self.RECONNECT_DELAY_SECONDS)
            finally:
                with contextlib.suppress(RedisError):
                    pubsub.close()

    def close(self) -> None:
        self._stop.set()
        listener = self._listener
        if listener is not None:
            listener.join(timeout=self.LISTEN_POLL_SECONDS * 3)

    def latest(self, channel: str) -> dict[str, Any] | None:
        if self._redis is not None:
            try:
                raw = self._redis.get(self._redis_latest_key(channel))
                if raw is not None:
                    return json.loads(raw)
            except (RedisError, json.JSONDecodeError):
                pass
        with self._lock:
            return self._latest.get(channel)

    async def stream(
        self,
        channel: str,
        initial: dict[str, Any],
        *,
        once: bool = False,
        timeout_seconds: float = 15.0,
    ) -> AsyncIterator[str]:
        q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=32)
        subscriber: Subscriber = (asyncio.get_running_loop(), q)
        with self._lock:
            self._subscribers[channel].add(subscriber)
        try:
            if not once:
                await asyncio.to_thread(self._ensure_listener)
            yield format_sse("snapshot", initial)
            if once:
                latest = self.latest(channel)
                if latest is not None and latest != initial:
                    yield format_sse("update", latest)
                return

            while True:
                try:
                    payload = await asyncio.wait_for(q.get(), timeout=timeout_seconds)
                    yield format_sse("update", payload)
                except TimeoutError:
                    yield ": keepalive\n\n"
        finally:
            with self._lock:
                subs = self._subscribers.get(channel)
                if subs is not None:
                    subs.discard(subscriber)
                    if not subs:
                        self._subscribers.pop(channel, None)


def _offer(queue: asyncio.Queue[dict[str, Any]], payload: dict[str, Any]) -> None:
    # A client 32 updates behind gets no more until it catches up; every payload carries the
    # whole order or booking, so the next one it does get is complete.
    with contextlib.suppress(asyncio.QueueFull):
        queue.put_nowait(payload)


def event_stream(
    broker: EventBroker,
    channel: str,
    initial: dict[str, Any],
    *,
    db: Session,
    once: bool = False,
) -> StreamingResponse:
    """Streams `channel` after giving the request's database connection back to the pool.

    A stream stays open for as long as the customer watches the page, while the request's
    session would otherwise keep its connection checked out (idle in transaction) until the
    stream ends; a few hundred watchers would drain every pool. The snapshot is already read.
    """
    db.close()
    return StreamingResponse(
        broker.stream(channel, initial, once=once),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


def build_event_broker(settings: Settings | None = None) -> EventBroker:
    cfg = settings or get_settings()
    if not cfg.redis_configured:
        return EventBroker()
    client = Redis.from_url(
        cfg.redis_url,
        decode_responses=True,
        socket_connect_timeout=2,
        socket_timeout=2,
        health_check_interval=30,
    )
    return EventBroker(client, prefix=cfg.redis_key_prefix)


def get_event_broker(request: Request) -> EventBroker:
    broker: EventBroker | None = getattr(request.app.state, "event_broker", None)
    if broker is None:
        broker = EventBroker()
        request.app.state.event_broker = broker
    return broker


BrokerDep = Annotated[EventBroker, Depends(get_event_broker)]
