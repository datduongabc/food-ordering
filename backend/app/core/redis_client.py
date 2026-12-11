"""Process-wide Redis clients for code that runs per request."""

from functools import lru_cache

from redis import Redis


@lru_cache(maxsize=8)
def shared_redis(url: str, timeout: float = 2) -> Redis:
    """One client per URL and timeout, reused by every request in this process.

    A redis-py client is thread-safe and keeps a connection pool, so building one per request
    only opens a new TCP connection each time and throws it away afterwards.
    """
    return Redis.from_url(
        url,
        decode_responses=True,
        socket_connect_timeout=timeout,
        socket_timeout=timeout,
    )
