# MovieMars marketplace crawler — design

**Date:** 2026-12-13
**Plugin:** `backend/crawlers/moviemars.py`

## Source

`www.moviemars.com` is a Shopify store whose catalog is overwhelmingly DVDs
and CDs, with a sizeable vinyl shelf. `robots.txt` allows crawling. Findings
from 2026-12-13, which fix the design:

- **It cannot be a catalog crawler.** `products.json` stops at page 100
  (25,000 products) against a catalog many times that size, and nothing
  scopes the walk to vinyl: `filter.p.product_type` is ignored by the JSON
  feed, `/collections/types/products.json` answers empty, tag paths
  (`/collections/all/<tag>`) answer 404/500, and the only collections are
  `all` and a few near-empty ones. A 25,000-product prefix of the whole shop
  would be an arbitrary slice.
- **Catalog metadata is poor anyway.** `vendor` is always the store's own
  name, titles carry no artist, and the artist is an unlabelled tag among the
  UPC, a normalised title, and housekeeping tags.
- **Predictive search works per release.** `GET /search/suggest.json` with
  `resources[type]=product` returns, per hit, `type` (`Vinyl`/`CD`/`Movie`),
  `price`, `available`, `url`, `image` and `tags`. It is a *release* crawler
  (the default `crawler_type`), so it sidesteps the page ceiling.

## Search and identity

The query is `"<artist> <title> vinyl"` through `clean_search_text`; appending
"vinyl" moves vinyl hits ahead of CD/DVD ones in the ten-result window.

The search is fuzzy and never answers empty on its own — a nonexistent title
still returns ten unrelated vinyl items — so the crawler decides what a miss
is. A hit is kept only if all of these hold:

1. `type` is `Vinyl` (case-insensitive) and `available` is true.
2. No square-bracketed or parenthesised segment of the title names another
   medium (`[LP/CD]`, `(LP/CD)`, `[Bonus CD]`, `[LP/2CD]`, with an optional
   disc-count prefix): a bundle's price is not a record's price.
3. The product title with edition notes removed equals the release title with
   the same removal, both normalised (case-folded, punctuation and the word
   "and" dropped, leading "the" dropped; NFKC-normalised, and letters,
   digits and combining marks are kept, so non-Latin titles and artists
   compare and Indic vowel signs still tell titles apart). Square-bracketed segments are
   dropped whole; a parenthesis is dropped only when it reads as a format or
   pressing note from an explicit list (`(180g)`, `(LP)`, `(Coloured Vinyl)`),
   because it can name the recording itself (`1989 (Taylor's Version)`,
   `(Live on Vinyl)`). Equality, not prefix:
   `OK Computer: OKNOTOK 1997 2017` must not stand in for `OK Computer`.
4. The artist matches a tag. The store strips `&` from tags and truncates
   long names, so a tag of 20+ characters that the artist starts with also
   counts. "Various" releases skip this check. An artist made only of symbols
   (`!!!`) is compared raw against the tags, and a release with no artist
   matches nothing: an empty normalised name must never wave a hit through.

Each kept hit yields `url` (query string stripped), `price`, `currency` USD,
`condition` "New", the store's own `title`, and `cover_image_url`.
`shipping` is `None`: the store's shipping is computed at checkout. Hits are
returned priced-first, cheapest first, because the worker persists only the
first match.

## Failure semantics

`empty_result_is_expected = True`, earned the `discogs_marketplace` way: `[]`
is returned only when the response parsed and nothing passed the gates. A
non-JSON body, a missing products list, a non-2xx status, or a 429 raises.

A `ShopifyCooldownError` (a 429 elsewhere put every Shopify store behind the
shared cooldown, so no request was made) is not a failure of this site. The
release worker cools the crawler for the cooldown's remainder and defers the
row narrowed to it, rather than counting a failure and resolving the row as
done, which would skip the lookup for good.

Requests go through `shopify_throttle`: `check_cooldown()` and `wait_turn()`
before sending, and a 429 calls `record_429()` and raises without retry, the
same policy as `shopify_catalog.iter_products()`. The Shopify throttle is
per source IP across stores, so a release lookup here shares the cooldown with
every Shopify catalog walk.

## Out of scope

Variant-colour matching beyond what the store's title carries, and bundle
products that name no other medium in brackets.
