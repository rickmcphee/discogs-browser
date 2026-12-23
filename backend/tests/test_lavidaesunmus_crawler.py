import httpx
import pytest
import respx

from config import save_config
from crawl_progress import reset_page_reporter, set_page_reporter
from crawlers.lavidaesunmus import Crawler

_STORE_URL = "https://www.lavidaesunmus.com/wp-json/wc/store/v1/products"
_WP_URL = "https://www.lavidaesunmus.com/wp-json/wp/v2/product"


@pytest.fixture(autouse=True)
def _unpaced(tmp_config_dir):
    save_config({"crawl_delay_seconds": 0})


def _product(
    pid=1,
    name="STINGRAY &#8211; Enemy",
    price="2000",
    in_stock=True,
    kind="simple",
    permalink="https://www.lavidaesunmus.com/product/enemy/",
    image="https://www.lavidaesunmus.com/wp-content/uploads/enemy.jpg",
):
    return {
        "id": pid,
        "name": name,
        "type": kind,
        "permalink": permalink,
        "prices": {"price": price, "currency_code": "GBP", "currency_minor_unit": 2},
        "images": [{"src": image}] if image else [],
        "is_in_stock": in_stock,
    }


def _variation(vid=10, parent=1, value="White Vinyl", attribute="Format", **kwargs):
    product = _product(
        pid=vid,
        kind="variation",
        permalink=f"https://www.lavidaesunmus.com/product/enemy/?attribute_pa_format={vid}",
        **kwargs,
    )
    product["parent"] = parent
    product["variation"] = f"{attribute}: {value}" if value else ""
    return product


def _tags(pid=1, *formats):
    return {"id": pid, "class_list": ["product", "instock"] + [f"format-{f}" for f in formats]}


def _page(rows, total_pages=1):
    return httpx.Response(200, json=rows, headers={"X-WP-TotalPages": str(total_pages)})


def _listing_variations(product, variations):
    """A variable product as the store sends it, naming its own variations."""
    if product["type"] != "variable" or "variations" in product:
        return product
    ids = [{"id": v["id"]} for v in variations if v["parent"] == product["id"]]
    return {**product, "variations": ids}


async def _crawl(products, tags, variations=()):
    products = [_listing_variations(p, variations) for p in products]

    def store(request):
        if request.url.params.get("type") == "variation":
            return _page(list(variations))
        return _page(list(products))

    with respx.mock:
        respx.get(_STORE_URL).mock(side_effect=store)
        respx.get(_WP_URL).mock(return_value=_page(list(tags)))
        return [item async for item in Crawler().crawl_catalog()]


async def test_simple_record_yields_every_field():
    items = await _crawl([_product()], [_tags(1, "lp")])

    assert items == [{
        "artist": "STINGRAY",
        "title": "Enemy",
        "format": "Vinyl",
        "price": 20.0,
        "currency": "GBP",
        "url": "https://www.lavidaesunmus.com/product/enemy/",
        "cover_image_url": "https://www.lavidaesunmus.com/wp-content/uploads/enemy.jpg",
    }]


@pytest.mark.parametrize("slug", [
    "lp", "2lp", "mlp", "12ep", "4362", "4364", "4365", "flexi", "one-sided-12",
    "one-sided-lp", "double-a-sided-mlp", "lp-fanzine", "blue-vinyl",
])
async def test_vinyl_format_tags_are_records(slug):
    items = await _crawl([_product()], [_tags(1, slug)])

    assert len(items) == 1


@pytest.mark.parametrize("slugs", [
    ("cassette",), ("cd",), ("book",), ("fanzine",), ("t-shirt",), ("tote-bag",),
    ("patch",), ("32-page-booklet",), (),
])
async def test_simple_product_without_a_vinyl_tag_is_dropped(slugs):
    items = await _crawl(
        [_product(), _product(pid=2, name="Crass &#8211; A Pictural History Book")],
        [_tags(1, "lp"), _tags(2, *slugs)],
    )

    assert [item["title"] for item in items] == ["Enemy"]


async def test_each_vinyl_variation_is_its_own_row_at_its_own_price():
    items = await _crawl(
        [_product(kind="variable", price="0")],
        [_tags(1, "lp")],
        [
            _variation(10, value="Black Vinyl", price="1800"),
            _variation(11, value="Japanese Press with Obi", price="2500"),
            _variation(12, value="Digital", price="700"),
            _variation(13, value="CD", price="900"),
            _variation(14, value="Cassette", price="700"),
        ],
    )

    assert [(i["title"], i["price"]) for i in items] == [
        ("Enemy (Black Vinyl)", 18.0),
        ("Enemy (Japanese Press with Obi)", 25.0),
    ]
    assert items[0]["url"].endswith("?attribute_pa_format=10")


async def test_a_variation_naming_vinyl_counts_whatever_the_parent_is_tagged():
    items = await _crawl(
        [_product(kind="variable")],
        [_tags(1, "cassette")],
        [_variation(10, value="Black Vinyl"), _variation(11, value="Obi Edition")],
    )

    assert [i["title"] for i in items] == ["Enemy (Black Vinyl)"]


async def test_variations_of_an_untagged_parent_are_read_from_their_own_value():
    items = await _crawl(
        [_product(kind="variable"), _product(pid=2)],
        [_tags(1), _tags(2, "lp")],
        [_variation(10, value="Cream"), _variation(11, value="Digital")],
    )

    assert sorted(i["title"] for i in items) == ["Enemy", "Enemy (Cream)"]


async def test_size_variations_are_merchandise():
    items = await _crawl(
        [_product(kind="variable"), _product(pid=2)],
        [_tags(1), _tags(2, "lp")],
        [_variation(10, attribute="Size", value="XL")],
    )

    assert [i["url"] for i in items] == ["https://www.lavidaesunmus.com/product/enemy/"]


async def test_variation_naming_no_value_needs_a_vinyl_parent():
    items = await _crawl(
        [_product(kind="variable"), _product(pid=2, kind="variable")],
        [_tags(1, "lp"), _tags(2)],
        [_variation(10, parent=1, value=""), _variation(11, parent=2, value="")],
    )

    assert [i["title"] for i in items] == ["Enemy"]


async def test_variation_without_its_own_image_borrows_the_parents():
    items = await _crawl(
        [_product(kind="variable", image="https://img/parent.jpg")],
        [_tags(1, "lp")],
        [_variation(10, image=None)],
    )

    assert items[0]["cover_image_url"] == "https://img/parent.jpg"


async def test_sold_out_and_unpriced_rows_are_dropped():
    items = await _crawl(
        [
            _product(),
            _product(pid=2, in_stock=False),
            _product(pid=3, price="0"),
            _product(pid=4, in_stock="false"),
        ],
        [_tags(1, "lp"), _tags(2, "lp"), _tags(3, "lp"), _tags(4, "lp")],
    )

    assert len(items) == 1


@pytest.mark.parametrize("name, artist, title", [
    ("RIP OFF &#8211; 1982 &#8211; Don&#8217;t Want Police", "RIP OFF", "1982 – Don’t Want Police"),
    ("Nekra &#8211;  Is It Really Living?", "Nekra", "Is It Really Living?"),
    ("STIFF RICHARDS &#8211; S/T", "STIFF RICHARDS", "STIFF RICHARDS"),
    ("V/A &#8211; Invasión 88", "Various", "Invasión 88"),
    ("Disattack &#8211; A Bomb Drops\u200b.\u200b.", "Disattack", "A Bomb Drops.."),
    ("Band - Album", "Band", "Album"),
])
async def test_artist_and_title_come_from_the_product_name(name, artist, title):
    items = await _crawl([_product(name=name)], [_tags(1, "lp")])

    assert (items[0]["artist"], items[0]["title"]) == (artist, title)


async def test_a_name_with_no_artist_is_dropped():
    items = await _crawl(
        [_product(), _product(pid=2, name="&#8211; Midwest Flyers"), _product(pid=3, name="Untitled")],
        [_tags(1, "lp"), _tags(2, "lp"), _tags(3, "lp")],
    )

    assert len(items) == 1


async def test_walks_every_page_each_feed_reports():
    def store(request):
        if request.url.params.get("type") == "variation":
            return _page([])
        page = int(request.url.params["page"])
        return _page([_product(pid=page)], total_pages=2)

    with respx.mock:
        respx.get(_STORE_URL).mock(side_effect=store)
        respx.get(_WP_URL).mock(
            side_effect=lambda request: _page(
                [_tags(int(request.url.params["page"]), "lp")], total_pages=2
            )
        )
        items = [item async for item in Crawler().crawl_catalog()]

    assert len(items) == 2


@pytest.mark.parametrize("response", [
    httpx.Response(200, text="<html>checking your browser</html>"),
    httpx.Response(200, json={"code": "rest_no_route"}, headers={"X-WP-TotalPages": "1"}),
    httpx.Response(200, json=[]),
    httpx.Response(500),
])
async def test_an_unreadable_feed_raises(response):
    save_config({"crawl_delay_seconds": 0, "consecutive_failure_limit": 1})
    with respx.mock:
        respx.get(_STORE_URL).mock(return_value=response)
        respx.get(_WP_URL).mock(return_value=_page([_tags(1, "lp")]))
        with pytest.raises((RuntimeError, ValueError, httpx.HTTPError)):
            [item async for item in Crawler().crawl_catalog()]


async def test_format_tags_vanishing_from_the_theme_raises():
    with pytest.raises(RuntimeError, match="format tag"):
        await _crawl([_product()], [_tags(1)])


async def test_variable_products_with_no_variations_raises():
    with pytest.raises(RuntimeError, match="variation"):
        await _crawl([_product(), _product(pid=2, kind="variable")], [_tags(1, "lp")])


async def test_one_missing_variation_raises():
    parents = [
        {**_product(pid=1, kind="variable"), "variations": [{"id": 10}]},
        {**_product(pid=2, kind="variable"), "variations": [{"id": 20}, {"id": 21}]},
    ]
    with pytest.raises(RuntimeError, match="variation"):
        await _crawl(
            parents, [_tags(1, "lp")],
            [_variation(10, parent=1), _variation(20, parent=2)],
        )


async def test_neither_feed_is_filtered_by_stock_so_a_sale_cannot_shift_its_pages():
    seen = []

    def store(request):
        seen.append(dict(request.url.params))
        if request.url.params.get("type") == "variation":
            return _page([_variation(10, in_stock=False), _variation(11)])
        return _page([{**_product(kind="variable"), "variations": [{"id": 10}, {"id": 11}]}])

    with respx.mock:
        respx.get(_STORE_URL).mock(side_effect=store)
        respx.get(_WP_URL).mock(return_value=_page([_tags(1, "lp")]))
        items = [item async for item in Crawler().crawl_catalog()]

    assert len(items) == 1
    assert not [params for params in seen if "stock_status[]" in params]


async def test_every_fetched_page_is_reported_as_it_arrives():
    reported = []

    async def reporter(page, count):
        reported.append((page, count))

    token = set_page_reporter(reporter)
    try:
        await _crawl(
            [_product(), _product(pid=2, kind="variable")],
            [_tags(1, "lp"), _tags(2, "lp"), _tags(3)],
            [_variation(10, parent=2)],
        )
    finally:
        reset_page_reporter(token)

    assert reported == [(1, 2), (2, 3), (3, 1)]


async def test_a_walk_yielding_nothing_raises():
    with pytest.raises(RuntimeError, match="0 vinyl"):
        await _crawl([_product(in_stock=False)], [_tags(1, "lp")])
