from redis.exceptions import RedisError

from app import worker


class FakeQueue:
    def __init__(self, *, fail: bool = False):
        self.fail = fail

    def consume_one(self, timeout: int) -> bool:
        if self.fail:
            raise RedisError("redis down")
        return False


def run_once(monkeypatch, tmp_path, queue: FakeQueue):
    heartbeat = tmp_path / "alive"
    monkeypatch.setattr(worker, "HEARTBEAT_FILE", heartbeat)
    monkeypatch.setattr(worker, "build_worker_queue", lambda settings: queue)
    monkeypatch.setattr(worker, "ensure_thumbnails", lambda path: None)
    monkeypatch.setattr(worker.time, "sleep", lambda seconds: None)
    worker.run_worker(max_cycles=1)
    return heartbeat


def test_heartbeat_after_a_poll_that_reached_redis(monkeypatch, tmp_path):
    assert run_once(monkeypatch, tmp_path, FakeQueue()).exists()


def test_no_heartbeat_while_redis_is_unreachable(monkeypatch, tmp_path):
    # The healthcheck then reports the worker unhealthy instead of silently idle.
    assert not run_once(monkeypatch, tmp_path, FakeQueue(fail=True)).exists()
