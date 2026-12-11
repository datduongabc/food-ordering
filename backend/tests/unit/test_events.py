import asyncio
import fnmatch
import threading

from app.core.events import EventBroker


class FakePubSubRedis:
    """One Redis server shared by several brokers, as the uvicorn workers of one backend are."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._subscriptions: list[FakePubSub] = []
        self.values: dict[str, str] = {}

    def pubsub(self, **_kwargs) -> "FakePubSub":
        return FakePubSub(self)

    def publish(self, channel: str, message: str) -> int:
        with self._lock:
            targets = [ps for ps in self._subscriptions if ps.matches(channel)]
        for ps in targets:
            ps.deliver(channel, message)
        return len(targets)

    def setex(self, key: str, _ttl: int, value: str) -> None:
        self.values[key] = value

    def get(self, key: str) -> str | None:
        return self.values.get(key)


class FakePubSub:
    def __init__(self, server: FakePubSubRedis) -> None:
        self._server = server
        self._patterns: list[str] = []
        self._inbox: list[dict] = []
        self._ready = threading.Condition()

    def matches(self, channel: str) -> bool:
        return any(fnmatch.fnmatchcase(channel, p) for p in self._patterns)

    def psubscribe(self, *patterns: str) -> None:
        self._patterns.extend(patterns)
        with self._server._lock:
            self._server._subscriptions.append(self)

    def deliver(self, channel: str, data: str) -> None:
        with self._ready:
            self._inbox.append({"type": "pmessage", "channel": channel, "data": data})
            self._ready.notify()

    def get_message(self, timeout: float = 0.0, **_kwargs) -> dict | None:
        with self._ready:
            if not self._inbox:
                self._ready.wait(timeout)
            return self._inbox.pop(0) if self._inbox else None

    def close(self) -> None:
        with self._server._lock:
            if self in self._server._subscriptions:
                self._server._subscriptions.remove(self)


async def _first_update(broker: EventBroker, channel: str, publish) -> list[str]:
    frames: list[str] = []
    stream = broker.stream(channel, {"status": "PENDING"}, timeout_seconds=5)
    frames.append(await anext(stream))  # snapshot; the subscriber is registered now
    # The admin's request runs in a threadpool, never on the stream's event loop.
    await asyncio.to_thread(publish)
    frames.append(await asyncio.wait_for(anext(stream), timeout=3))
    await stream.aclose()
    return frames


def test_update_published_on_one_worker_reaches_a_stream_on_another():
    redis = FakePubSubRedis()
    worker_a = EventBroker(redis)  # type: ignore[arg-type]
    worker_b = EventBroker(redis)  # type: ignore[arg-type]
    try:
        frames = asyncio.run(
            _first_update(
                worker_b, "order:7", lambda: worker_a.publish("order:7", {"status": "CONFIRMED"})
            )
        )
    finally:
        worker_a.close()
        worker_b.close()

    assert frames[0].startswith("event: snapshot")
    assert frames[1] == 'event: update\ndata: {"status": "CONFIRMED"}\n\n'


def test_local_subscriber_gets_each_update_once_with_redis():
    redis = FakePubSubRedis()
    broker = EventBroker(redis)  # type: ignore[arg-type]

    async def scenario() -> list[str]:
        frames = await _first_update(
            broker, "order:9", lambda: broker.publish("order:9", {"status": "CONFIRMED"})
        )
        return frames

    try:
        frames = asyncio.run(scenario())
    finally:
        broker.close()

    assert frames[1].startswith("event: update")
    assert broker.latest("order:9") == {"status": "CONFIRMED"}


def test_without_redis_updates_published_from_a_thread_reach_the_stream():
    broker = EventBroker()
    frames = asyncio.run(
        _first_update(broker, "order:3", lambda: broker.publish("order:3", {"status": "DONE"}))
    )
    assert frames[1] == 'event: update\ndata: {"status": "DONE"}\n\n'
