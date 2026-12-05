from http.cookiejar import CookieJar, DefaultCookiePolicy
from typing import AsyncIterator, Optional
import httpx
import shopify_throttle
from catalog_http import get_with_retry
from config import load_config
from crawl_progress import report_page
from logging_config import get_logger

log = get_logger("shopify_catalog")

_PAGE_LIMIT = 250

# Shopify's storefront products.json refuses `page` past 100 with an HTTP 400,
# whatever `limit` says, so this endpoint reaches 25,000 products and no more.
# Confirmed live against waterloorecords.com/collections/vinyl-lps (36,138
# products): pages 1-100 each return a full 250, page 101 returns 400 and every
# page above it does too. There is no cursor alternative to fall back on -- the
# storefront endpoint sends no Link header, unlike the Admin API.
_MAX_PAGE = 100


async def iter_products(
    base_url: str, collection_slug: str, *, min_delay: float = 0.0,
    refuse_cookies: bool = False,
) -> AsyncIterator[dict]:
    """Paginate a Shopify collection's public products.json endpoint until exhausted.

    Each page is fetched through catalog_http.get_with_retry(), which paces the
    request and retries a non-429 failed page up to consecutive_failure_limit
    attempts: unlike crawl_releases(), which just moves on to the next
    release/crawler pair, pagination has no next item to fall through to.

    `min_delay` is a pacing floor a crawler sets for a store whose robots.txt
    names a `Crawl-delay`, and is passed straight through to get_with_retry(),
    which floors both ends of its jitter window with it. `crawl_delay_seconds`
    is admin-editable with no lower bound, so honouring such a store's request
    has to be enforced by the design rather than asserted. Defaulting to 0
    leaves every caller that does not set it byte-for-byte unchanged.

    `refuse_cookies` walks with a cookie jar that stores nothing, for a store
    whose edge throttles a follow-up page carrying the session cookies the
    first page set. products.json is stateless, so the cookies buy the walk
    nothing. Confirmed live against shop.revolvermag.com on 2026-10-01: one
    client keeping page 1's cookies drew a 429 (`retry-after: 60`) on page 2
    every time, at 20s pacing, while the same connection with its jar
    cleared read pages 1-3 cleanly. A refusing jar rather than clearing per
    page, so get_with_retry's own retries cannot carry a cookie either.
    Defaulting to False leaves every caller that does not set it unchanged.

    Pagination has a hard ceiling: Shopify refuses `page` past _MAX_PAGE with an
    HTTP 400, so a collection larger than _MAX_PAGE * _PAGE_LIMIT can only be walked
    in part. The walk stops before page _MAX_PAGE + 1 is ever requested, so the
    pages that did answer survive -- _sync_stock discards a catalog crawl's entire
    result when it raises, and the ceiling is not a failure.

    An empty `products` LIST is exhaustion, and the only thing that is. A
    missing, null or retyped field raises: reading it as exhaustion would stop
    the walk silently, past every drift guard a crawler can write, because
    from the crawler's side the walk simply ended -- leaving _sync_stock to
    replace the whole snapshot with a partial prefix.

    A 400 anywhere below the ceiling is left to the retry budget and
    ultimately raises, deliberately. It is unexplained rather than expected there,
    and raising is the fail-safe outcome: _sync_stock skips replace_stock_items()
    on a raise, leaving the previous snapshot intact, where returning a partial
    walk would DELETE that snapshot and reinsert an arbitrary prefix of it.

    A 429 is never retried, regardless of consecutive_failure_limit or any Retry-After
    header value: confirmed empirically (see stock-sync-429-followup investigation notes)
    that Shopify's shared platform-edge IP throttle does not clear within a
    Retry-After-paced retry window -- retrying just spends consecutive_failure_limit's
    entire budget (up to ~10 minutes) before giving up anyway. Raising immediately lets
    the caller (_sync_stock) move on, or abort the run via its own 2-consecutive-429
    circuit breaker, much sooner.

    The throttle is on the source IP, so a 429 from any store also puts every
    Shopify-backed store into a process-wide cooldown (shopify_throttle): a walk
    that starts, or is waiting for its turn, inside it raises
    ShopifyCooldownError without sending a request. Every request, whichever
    store it is for, also waits for shopify_throttle.MIN_GAP_SECONDS since the
    previous one.
    """
    # Before the client, the config read and the pacing sleep: a store skipped
    # for cooldown must cost nothing, and a walk for every Shopify store behind
    # a 429 would otherwise each sleep a jittered delay to learn that.
    shopify_throttle.check_cooldown()
    cfg = load_config()
    delay = float(cfg.get("crawl_delay_seconds", 30))
    failure_limit = int(cfg.get("consecutive_failure_limit", 10))

    page = 1
    cookies = CookieJar(policy=DefaultCookiePolicy(allowed_domains=[])) if refuse_cookies else None
    async with httpx.AsyncClient(cookies=cookies) as client:
        while True:
            url = f"{base_url}/collections/{collection_slug}/products.json"
            try:
                r = await get_with_retry(
                    client, url,
                    params={"limit": _PAGE_LIMIT, "page": page},
                    delay=delay, failure_limit=failure_limit, min_delay=min_delay,
                    gate=shopify_throttle.wait_turn,
                    precheck=shopify_throttle.check_cooldown,
                )
            except httpx.HTTPStatusError as e:
                if e.response.status_code == 429:
                    shopify_throttle.record_429(url)
                raise
            products = r.json().get("products")
            # An empty LIST is exhaustion, and the only thing that is. A
            # missing, null or retyped field is drift, and reading it as
            # exhaustion stops the walk in silence: _sync_stock replaces a
            # crawler's whole snapshot with whatever the walk yielded, so on
            # a later page that is a partial prefix -- past every drift guard
            # a crawler can write, because from its side the walk simply
            # ended -- and on the first page an empty result indistinguishable
            # from a store that sold out. Raising instead is inert:
            # _sync_stock skips replace_stock_items() on a raise, leaving the
            # previous snapshot intact.
            if not isinstance(products, list):
                raise RuntimeError(
                    f"{base_url} {collection_slug} page {page} carries no readable "
                    "products list -- payload drift")
            if not products:
                break
            # No log line here: _run_catalog_crawler logs every reported page
            # centrally, for every catalog crawler rather than only the
            # Shopify-backed ones, and names the store by its `site_name`
            # instead of by base_url. Keeping this one too put two
            # near-identical rows in app_logs for every Shopify listing page,
            # which is the opposite of what that centralisation was for.
            await report_page(page, len(products))
            for product in products:
                yield product
            if page >= _MAX_PAGE:
                # A short final page means the collection ran out on the ceiling
                # page with room to spare, so nothing was left behind. A full one
                # does not prove the opposite: a collection of exactly
                # _MAX_PAGE * _PAGE_LIMIT products also ends on a full page, and is
                # complete. Hence "any beyond that", not a claim that more exist.
                if len(products) == _PAGE_LIMIT:
                    # INFO rather than WARNING on the same reasoning as _sync_stock's
                    # swept-rows line: routers/logs.py filters by exact level
                    # membership, so at WARNING this would be invisible to anyone
                    # watching the INFO stream that carries the rest of the crawl.
                    log.info(
                        "[%s] %s stopped at %d products: Shopify's products.json "
                        "does not paginate past page %d, so any products beyond "
                        "that are unreachable from this endpoint",
                        base_url, collection_slug, _MAX_PAGE * _PAGE_LIMIT, _MAX_PAGE,
                    )
                break
            page += 1


def has_tag(product: dict, tag: str) -> bool:
    """Case-insensitive membership check against a Shopify product's tags array."""
    needle = tag.strip().lower()
    return any((t or "").strip().lower() == needle for t in product.get("tags") or [])


def strip_vendor_prefix(title: str, vendor: str) -> str:
    """Strip a leading "{vendor} - " from a product title, if present; otherwise return it unchanged."""
    vendor = (vendor or "").strip()
    prefix = f"{vendor} - "
    if vendor and title.startswith(prefix):
        return title[len(prefix):]
    return title


def resolve_cover_image(product: dict, variant: dict) -> Optional[str]:
    """Prefer the variant's own image (e.g. a specific vinyl color), falling back to the product's first image."""
    featured = variant.get("featured_image") or {}
    if featured.get("src"):
        return featured["src"]
    images = product.get("images") or []
    return images[0].get("src") if images else None
