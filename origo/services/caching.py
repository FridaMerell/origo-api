"""Caching for answers from external services."""

import time
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Callable, Iterator

from django.core.cache import caches

_MISSING = object()
_bypass = ContextVar("cache_singleflight_bypass", default=False)


@contextmanager
def bypass_cache() -> Iterator[None]:
    """Fetch live inside this block without reading or writing the cache.

    For callers that store the answer durably themselves (geodata block
    files): caching the same response in the database too would only keep a
    second, never-read copy.
    """
    token = _bypass.set(True)
    try:
        yield
    finally:
        _bypass.reset(token)


def cache_singleflight(
    cache_key: str,
    timeout: int,
    fetch: Callable[[], Any],
    cache_alias: str = "geodata",
    *,
    lock_seconds: int = 30,
    wait_seconds: float = 10,
) -> Any:
    """Fetch-and-cache, but coalesce concurrent identical requests into ONE
    live call instead of each independently missing the cache and hitting
    the external service at once.

    Confirmed live: several requests for the exact same, already-cached-once
    Locale arrived within the same second and were 429'd by Lantmäteriet — a
    classic thundering herd, not a cache-key mismatch (the underlying cache
    design was already correct; nothing here was expiring or being recomputed
    wastefully once populated). Each of those concurrent requests started
    before the first one finished and wrote its result to the cache, so all
    of them independently queried Lantmäteriet, and Lantmäteriet's own rate
    limit rejected several of them.

    `cache.add` is atomic (set-if-not-present) and used as a lock: the first
    caller to add the lock key wins the right to actually fetch; everyone
    else polls the real cache key briefly for that winner's result instead
    of fetching themselves. If the winner never finishes in time (crashed,
    slow, or errored — cache.add's own timeout expires the lock either way),
    a waiter fetches for itself rather than hanging forever. A fetch that
    takes long (several pages from a slow service) needs ``lock_seconds``
    and ``wait_seconds`` above its usual duration, or waiters fetch too.

    The default ``geodata`` cache is persistent (see CACHES in settings):
    external data must survive deploys and must not be evicted.
    """
    if _bypass.get():
        return fetch()
    cache = caches[cache_alias]
    cached = cache.get(cache_key, _MISSING)
    if cached is not _MISSING:
        return cached

    lock_key = f"{cache_key}:lock"
    if cache.add(lock_key, 1, timeout=lock_seconds):
        try:
            result = fetch()
        except Exception:
            cache.delete(lock_key)
            raise
        cache.set(cache_key, result, timeout=timeout)
        cache.delete(lock_key)
        return result

    deadline = time.monotonic() + wait_seconds
    while time.monotonic() < deadline:
        cached = cache.get(cache_key, _MISSING)
        if cached is not _MISSING:
            return cached
        time.sleep(0.2)
    # The winner didn't finish (or its result already expired) within our
    # wait budget — fetch it ourselves rather than blocking indefinitely.
    # Still cache it: a slow winner does not mean every future request
    # should also pay for its own live fetch.
    result = fetch()
    cache.set(cache_key, result, timeout=timeout)
    return result
