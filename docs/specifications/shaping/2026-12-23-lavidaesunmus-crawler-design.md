# La Vida Es Un Mus store crawler — design

**Date:** 2026-12-23
**Plugin:** `backend/crawlers/lavidaesunmus.py`

## Source

`www.lavidaesunmus.com` is a London punk/hardcore label and mailorder running
WooCommerce. Its `robots.txt` is a leftover from an earlier PrestaShop site and
names neither the JSON API nor a crawl delay. Findings from 2026-12-23, which
fix the design:

- The public Store API (`/wp-json/wc/store/v1/products`) lists every product
  with price, currency, stock and image. `type=variation` lists each pressing
  with its own price, stock flag and permalink.
- A variable product's own price is its cheapest variation's, which is often
  the digital download, or zero. Prices must come from the variations.
- The Store API carries a `Format` attribute only where a product offers a
  choice. The format of the rest is a taxonomy that shows up only in
  `class_list` (`format-lp`, `format-cassette`, …) on
  `/wp-json/wp/v2/product`. Inch sizes are slugged by term id (`format-4364` is
  7", `4362` is 12", `4365` is 8").
- Product categories are empty on most products, and weight is only a hint.
  Neither is used.

## Shape

A catalog crawler covering the whole shop, the store's own releases and its
distro alike. It walks three feeds (all products, the format tags, all
variations), ordered by id, paced by `crawl_delay_seconds`, and joins them by
product id. Each fetched page is reported as it arrives. Nothing is filtered by
stock at the source: a sale mid-crawl would shrink a filtered listing and shift a
later row onto a page already read.

**What is a record**

- A one-format product: it carries a vinyl `format-*` tag. Untagged, cassette,
  CD, book, zine and merchandise products are dropped.
- A variation: its attribute is `Format` (`Size` is clothing) and its value
  names vinyl or flexi. A value naming another medium is dropped. A value naming
  no medium ("Cream", "Japanese Press with Obi") is kept unless the parent is
  tagged only as something else.
- Out of stock or priced at zero: dropped.

**Row**

- `artist` / `title`: the product name split on its first spaced dash. `V/A`
  becomes `Various`; a title of `S/T` becomes the artist's name. A name with no
  artist is dropped. Zero-width spaces are removed.
- A variation's title carries its pressing in brackets, `Enemy (White Vinyl)`,
  whether or not it has siblings, so a sibling selling out cannot re-key it.
- `url` is the product permalink, or the variation's own, which preselects the
  pressing. `cover_image_url` is the variation's image, else the parent's.
- `price` / `currency` as the store reports them (GBP).

## Failure semantics

A catalog snapshot replaces the previous one, so the crawl raises rather than
complete on: a response that is not a product listing, no format tag anywhere,
an in-stock variable product missing any variation it lists, or no rows at all.
