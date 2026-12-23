import html
import re
from typing import AsyncIterator, Optional

import httpx

from catalog_http import get_with_retry
from config import load_config
from crawl_progress import report_page
from logging_config import get_logger

log = get_logger("lavidaesunmus")

_STORE_PATH = "/wp-json/wc/store/v1/products"
# The Store API leaves the format blank on most one-format products. WordPress's
# own product feed carries it, as `format-*` entries in `class_list`.
_WP_PATH = "/wp-json/wp/v2/product"
_PER_PAGE = 100

# `436x` are the store's inch-size terms (7", 12", 8"), which WordPress slugs by
# term id rather than by name.
_VINYL_TAG_RE = re.compile(
    r"^(\d*m?lp(-.*)?|12ep|one-sided-.*|double-a-sided-.*|flexi|436[245]|.*-vinyl)$"
)
_NAMES_VINYL_RE = re.compile(r"vinyl|flexi", re.IGNORECASE)
_OTHER_MEDIUM_RE = re.compile(r"\b(digital|cd|cassette|tape|zine|badge)\b", re.IGNORECASE)
_SEPARATOR_RE = re.compile(r"\s+[–—-]\s+")


class Crawler:
    site_name: str = "La Vida Es Un Mus"
    base_url: str = "https://www.lavidaesunmus.com"
    genre_summary: str = (
        "London punk and hardcore label and one-person mailorder -- its own "
        "releases alongside a deep international DIY distro."
    )
    genre: str = "punk"
    crawler_type: str = "catalog"

    async def crawl_catalog(self) -> AsyncIterator[dict]:
        cfg = load_config()
        delay = float(cfg.get("crawl_delay_seconds", 30))
        failure_limit = int(cfg.get("consecutive_failure_limit", 10))

        pages_fetched = 0

        async with httpx.AsyncClient(base_url=self.base_url, follow_redirects=True) as client:
            async def walk(path: str, params: dict) -> list:
                nonlocal pages_fetched
                rows = {}
                page, total_pages = 1, 1
                while page <= total_pages:
                    batch, total_pages = await self._page(
                        client, path, {**params, "page": page}, delay, failure_limit
                    )
                    rows.update((row["id"], row) for row in batch)
                    pages_fetched += 1
                    await report_page(pages_fetched, len(batch))
                    page += 1
                return list(rows.values())

            products = await walk(_STORE_PATH, {"stock_status[]": "instock"})
            tagged = await walk(_WP_PATH, {"_fields": "id,class_list"})
            # Sold-out ones included: a pressing that sells out between the two
            # walks must still be here, or it reads as a gap in the feed.
            variations = await walk(_STORE_PATH, {"type": "variation"})

        formats = {row["id"]: self._formats(row) for row in tagged}
        if not any(formats.values()):
            raise RuntimeError("no format tag on any product -- the store's theme changed")
        returned = {v["id"] for v in variations}
        for product in products:
            if product.get("type") != "variable" or product.get("is_in_stock") is not True:
                continue
            listed = {v.get("id") for v in product.get("variations") or []}
            if not listed or listed - returned:
                raise RuntimeError(f"variation missing for in-stock product {product['id']}")

        parents = {p["id"]: p for p in products}
        items = []
        for product in products:
            if product.get("type") != "variable" and self._is_vinyl(formats.get(product["id"])):
                items.append(self._item(product, product, None))
        for variation in variations:
            parent = parents.get(variation.get("parent"))
            if parent is None:
                continue
            attribute, _, value = (variation.get("variation") or "").partition(":")
            value = html.unescape(value).strip()
            if self._is_record(attribute.strip(), value, formats.get(parent["id"])):
                items.append(self._item(variation, parent, value))
        items = [item for item in items if item is not None]

        log.info("Read %d vinyl rows from %d products", len(items), len(products))
        for item in items:
            yield item

        # replace_stock_items() deletes the previous snapshot unless the walk
        # raises, so an empty result must not complete quietly.
        if not items:
            raise RuntimeError("parsed 0 vinyl items across the La Vida Es Un Mus catalog")

    @staticmethod
    async def _page(client, path, params, delay, failure_limit) -> tuple:
        r = await get_with_retry(
            client, path,
            params={**params, "per_page": _PER_PAGE, "orderby": "id", "order": "asc"},
            delay=delay, failure_limit=failure_limit,
        )
        batch = r.json()
        total_pages = r.headers.get("X-WP-TotalPages", "")
        if not isinstance(batch, list) or not total_pages.isdigit():
            raise RuntimeError(f"{path} page {params['page']} is not a product listing")
        return batch, int(total_pages)

    @staticmethod
    def _formats(row: dict) -> list:
        classes = row.get("class_list") or []
        # WordPress serialises a class list with gaps in it as an object.
        if isinstance(classes, dict):
            classes = list(classes.values())
        return [c[len("format-"):] for c in classes if c.startswith("format-")]

    @staticmethod
    def _is_vinyl(formats: Optional[list]) -> bool:
        return any(_VINYL_TAG_RE.match(f) for f in formats or [])

    @classmethod
    def _is_record(cls, attribute: str, value: str, formats: Optional[list]) -> bool:
        if not value:
            return cls._is_vinyl(formats)
        if attribute != "Format":
            return False
        if _NAMES_VINYL_RE.search(value):
            return True
        if _OTHER_MEDIUM_RE.search(value):
            return False
        # A pressing named without the medium ("Cream", "Japanese Press with
        # Obi"). Many parents carry no tag at all, so only a tag that says
        # something else rules it out.
        return not formats or cls._is_vinyl(formats)

    @classmethod
    def _item(cls, row: dict, parent: dict, pressing: Optional[str]) -> Optional[dict]:
        if row.get("is_in_stock") is not True:
            return None
        parsed = cls._artist_title(parent.get("name") or "")
        price = cls._price(row.get("prices") or {})
        url = row.get("permalink")
        if parsed is None or price is None or not url:
            return None
        artist, title = parsed
        images = row.get("images") or parent.get("images") or []
        return {
            "artist": artist,
            "title": f"{title} ({pressing})" if pressing else title,
            "format": "Vinyl",
            "price": price,
            "currency": row["prices"].get("currency_code") or "GBP",
            "url": url,
            "cover_image_url": images[0].get("src") if images else None,
        }

    @staticmethod
    def _artist_title(name: str) -> Optional[tuple]:
        # The store pads some names with zero-width spaces.
        name = html.unescape(name).replace("\u200b", "")
        parts = _SEPARATOR_RE.split(f" {name} ", maxsplit=1)
        if len(parts) != 2:
            return None
        artist, title = (part.strip() for part in parts)
        if not artist or not title:
            return None
        if artist.lower() == "v/a":
            artist = "Various"
        if title.lower() == "s/t":
            title = artist
        return artist, title

    @staticmethod
    def _price(prices: dict) -> Optional[float]:
        try:
            amount = int(prices["price"]) / 10 ** int(prices["currency_minor_unit"])
        except (KeyError, TypeError, ValueError):
            return None
        return amount or None
