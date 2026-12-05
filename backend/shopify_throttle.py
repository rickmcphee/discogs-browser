import asyncio
import time
from collections import deque
from typing import Deque, Optional

from logging_config import get_logger

log = get_logger("shopify_throttle")

# Shopify's 429 is a throttle on the source IP across its whole edge, not on one
# store (confirmed live 2026-12-05: closedcasketactivities.com answered page 1
# -- the first request of its walk -- with a 429, so the block predated that
# store's first request). A 429 from any store therefore says nothing good about
# the next one, and walking on only spends more requests against a blocked IP.
# Matches STOCK_RESUME_BASE_DELAY in crawl_manager.py from below: the first
# aborted run resumes no earlier than this after the 429 that caused it, so the
# cooldown has expired by the time it does.
COOLDOWN_SECONDS = 30 * 60

# A floor on the gap between any two Shopify requests from this process,
# whichever store they are for. Per-store pacing (crawl_delay_seconds) bounds one
# walk; this bounds the aggregate when walks overlap -- a resume landing on a
# scheduled run, or a manual sync during one.
MIN_GAP_SECONDS = 15.0

_HISTORY_SECONDS = 3600


class ShopifyCooldownError(Exception):
    """A Shopify store was skipped without a request because an earlier 429
    put every Shopify-backed store into cooldown."""

    def __init__(self, remaining: float):
        self.remaining = remaining
        super().__init__(
            f"Shopify cooldown after a 429: skipping without a request "
            f"({int(remaining)}s remaining)"
        )


_cooldown_until = 0.0
_next_slot = 0.0
# Created on first use, not at import: the module is imported before any event
# loop exists, the same constraint CrawlManager's locks work around.
_lock: Optional[asyncio.Lock] = None
_requests: Deque[float] = deque()
_requests_since_429 = 0


def reset() -> None:
    """Forget all state. For tests; nothing in the app calls it."""
    global _cooldown_until, _next_slot, _lock, _requests_since_429
    _cooldown_until = 0.0
    _next_slot = 0.0
    _lock = None
    _requests.clear()
    _requests_since_429 = 0


def cooldown_remaining() -> float:
    return max(0.0, _cooldown_until - time.monotonic())


def check_cooldown() -> None:
    remaining = cooldown_remaining()
    if remaining > 0:
        raise ShopifyCooldownError(remaining)


async def wait_turn() -> None:
    """Block until MIN_GAP_SECONDS has passed since the previous Shopify
    request, then count this one. Raises ShopifyCooldownError if a 429 landed
    while waiting: the request this slot was for must not go out."""
    global _lock, _next_slot, _requests_since_429
    if _lock is None:
        _lock = asyncio.Lock()
    async with _lock:
        check_cooldown()
        wait = _next_slot - time.monotonic()
        if wait > 0:
            await asyncio.sleep(wait)
            check_cooldown()
        now = time.monotonic()
        _next_slot = now + MIN_GAP_SECONDS
        _requests.append(now)
        _requests_since_429 += 1
        while _requests and _requests[0] < now - _HISTORY_SECONDS:
            _requests.popleft()


def record_429(url: str) -> None:
    """Start the cooldown, and log how much traffic preceded the 429 -- the one
    number that says whether volume is what Shopify is reacting to. INFO, not
    WARNING: routers/logs.py filters by exact level."""
    global _cooldown_until, _requests_since_429
    now = time.monotonic()
    last_10m = sum(1 for t in _requests if t >= now - 600)
    already = cooldown_remaining() > 0
    _cooldown_until = max(_cooldown_until, now + COOLDOWN_SECONDS)
    log.info(
        "Shopify 429 on %s after %d requests since the previous 429 "
        "(%d in the last 10 min, %d in the last hour); all Shopify stores cool "
        "down for %d min%s",
        url, _requests_since_429, last_10m, len(_requests),
        COOLDOWN_SECONDS // 60, " (already cooling down)" if already else "",
    )
    _requests_since_429 = 0
