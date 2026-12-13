import re
import unicodedata
import urllib.parse

import httpx

import shopify_throttle
from crawler import clean_search_text
from logging_config import get_logger

log = get_logger("moviemars")

_SUGGEST_URL = "https://www.moviemars.com/search/suggest.json"

# The storefront's own product kind. The shop sells DVDs and CDs far beyond
# its vinyl shelf, and the search is fuzzy, so this is the first gate.
_VINYL_TYPE = "vinyl"

# Square brackets are the store's own convention for edition and format
# notes, and are dropped whole. A parenthesis can name the recording itself
# ("1989 (Taylor's Version)"), so it is dropped only when it reads as a
# format or pressing note.
_SQUARE_RE = re.compile(r"\[[^\]]*\]")
_FORMAT_PAREN_RE = re.compile(
    r"\(\s*(?:\d+\s*x?\s*)?(?:lps?|vinyl|\d+\s*g(?:ram)?|\d+\s*[\"”]|\d+\s*inch|"
    r"colou?red(?:\s+vinyl)?|lp\s*/\s*cd|cd\s*/\s*lp)\s*\)", re.I)
_BRACKET_TEXT_RE = re.compile(r"\[([^\]]*)\]|\(([^)]*)\)")
# A bracket naming another medium means the product is a bundle ("[LP/CD]",
# "[Bonus CD]"), whose price is not a record's price.
_OTHER_MEDIUM_RE = re.compile(
    r"(?<![a-z])(?:\d+\s*x?\s*)?(?:cd|dvd|blu-?ray|cassette|tape)s?\b", re.I)
_DISAMBIGUATOR_RE = re.compile(r"\s*\(\d+\)\s*$")
_LEADING_THE_RE = re.compile(r"^the ")


def _norm(s: str) -> str:
    # Letters, digits and combining marks survive: a vowel sign is what tells
    # two Indic titles apart, so \w alone (which drops marks) would merge them.
    s = unicodedata.normalize("NFKC", s or "").casefold()
    s = "".join(c if (c.isalnum() or unicodedata.category(c).startswith("M")) else " " for c in s)
    # The store strips "&" from its tags outright, so "and" is dropped on both
    # sides rather than "&" being folded into it.
    s = re.sub(r"\band\b", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return _LEADING_THE_RE.sub("", s).strip()


def _raw(s: str) -> str:
    # For an artist made only of symbols ("!!!"), which _norm empties.
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", s or "").casefold())


def _title_core(title: str) -> str:
    title = _FORMAT_PAREN_RE.sub(" ", _SQUARE_RE.sub(" ", title or ""))
    return _norm(title)


class Crawler:
    site_name: str = "MovieMars"
    base_url: str = "https://www.moviemars.com"
    genre_summary: str = "Large US online retailer of DVDs, CDs and new vinyl."

    # [] is only ever a confirmed answer: the search answered with parseable
    # JSON and no hit passed the vinyl/availability/identity gates. A throttle,
    # a bad status or an unreadable body raises, so the breaker still hears
    # about breakage. The search is fuzzy and never comes back empty on its
    # own -- the identity gate is what produces the miss.
    empty_result_is_expected: bool = True

    @classmethod
    def search_url(cls, release: dict) -> str:
        return f"{cls.base_url}/search?q={urllib.parse.quote_plus(cls._query(release))}&type=product"

    @staticmethod
    def _query(release: dict) -> str:
        artist = clean_search_text(release.get("artist") or "")
        title = clean_search_text(release.get("title") or "")
        return f"{artist} {title} vinyl".strip()

    @staticmethod
    def _matches(release: dict, product: dict) -> bool:
        want_title = _title_core(release.get("title") or "")
        if not want_title or _title_core(product.get("title", "")) != want_title:
            return False
        artist = _DISAMBIGUATOR_RE.sub("", release.get("artist") or "")
        want_artist = _norm(artist)
        if want_artist in ("various", "various artists"):
            return True
        if not want_artist:
            # Symbol-only name ("!!!"): compare it raw rather than waving the
            # check through, and refuse a release with no artist at all.
            raw = _raw(artist)
            return bool(raw) and any(_raw(t) == raw for t in product.get("tags") or [])
        for tag in product.get("tags") or []:
            t = _norm(tag)
            if t == want_artist:
                return True
            # The store truncates long artist names in tags ("King Gizzard
            # The Lizard Wiza"), so a long tag the artist starts with counts.
            if len(t) >= 20 and want_artist.startswith(t):
                return True
        return False

    @classmethod
    def _parse(cls, release: dict, payload: dict) -> list:
        try:
            products = payload["resources"]["results"]["products"]
        except (KeyError, TypeError) as e:
            raise RuntimeError(f"MovieMars suggest response has no products list: {e!r}")
        if not isinstance(products, list):
            raise RuntimeError("MovieMars suggest products is not a list")

        results = []
        for p in products:
            if (p.get("type") or "").lower() != _VINYL_TYPE or not p.get("available"):
                continue
            title = p.get("title") or ""
            if any(_OTHER_MEDIUM_RE.search(a or b) for a, b in _BRACKET_TEXT_RE.findall(title)):
                continue
            if not cls._matches(release, p):
                continue
            try:
                price = float(p["price"])
            except (KeyError, TypeError, ValueError):
                price = None
            url = urllib.parse.urljoin(cls.base_url, p.get("url") or "")
            url = urllib.parse.urlsplit(url)._replace(query="", fragment="").geturl()
            results.append({
                "url": url,
                "price": price,
                "shipping": None,
                "currency": "USD",
                "condition": "New",
                "title": title,
                "cover_image_url": p.get("image") or (p.get("featured_image") or {}).get("url"),
            })
        # The worker stores only the first match, so the cheapest priced one
        # has to lead and an unpriced one must not hide a priced one.
        results.sort(key=lambda r: (r["price"] is None, r["price"] or 0.0))
        return results

    async def search(self, release: dict, page) -> list:
        if not (release.get("title") or "").strip():
            return []
        params = {
            "q": self._query(release),
            "resources[type]": "product",
            "resources[limit]": 10,
            "resources[options][fields]": "title,product_type,tag",
        }
        shopify_throttle.check_cooldown()
        await shopify_throttle.wait_turn()
        async with httpx.AsyncClient(timeout=30, follow_redirects=True) as client:
            r = await client.get(_SUGGEST_URL, params=params, headers={"Accept": "application/json"})
        if r.status_code == 429:
            shopify_throttle.record_429(_SUGGEST_URL)
            raise RuntimeError("HTTP 429 (rate limited) from MovieMars -- not retried")
        r.raise_for_status()
        try:
            payload = r.json()
        except ValueError as e:
            raise RuntimeError(f"MovieMars suggest response is not JSON: {e}")
        return self._parse(release, payload)
