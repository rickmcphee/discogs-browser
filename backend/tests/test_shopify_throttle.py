import httpx
import pytest
import respx

import shopify_throttle
from config import save_config
from shopify_catalog import iter_products
from shopify_throttle import ShopifyCooldownError

_URL_A = "https://a.myshopify.test/collections/vinyl/products.json"
_URL_B = "https://b.myshopify.test/collections/vinyl/products.json"


def _ok(products):
    return httpx.Response(200, json={"products": products})


@respx.mock
async def test_a_429_from_one_store_skips_the_next_without_a_request(tmp_config_dir):
    save_config({"crawl_delay_seconds": 0})
    respx.get(_URL_A).mock(return_value=httpx.Response(429, headers={"Retry-After": "60"}))
    route_b = respx.get(_URL_B).mock(return_value=_ok([]))

    with pytest.raises(httpx.HTTPStatusError):
        [p async for p in iter_products("https://a.myshopify.test", "vinyl")]
    with pytest.raises(ShopifyCooldownError):
        [p async for p in iter_products("https://b.myshopify.test", "vinyl")]

    assert route_b.call_count == 0


@respx.mock
async def test_cooldown_ends(tmp_config_dir, monkeypatch):
    save_config({"crawl_delay_seconds": 0})
    respx.get(_URL_A).mock(return_value=httpx.Response(429))
    respx.get(_URL_B, params={"limit": "250", "page": "1"}).mock(return_value=_ok([{"id": 1}]))
    clock = [1000.0]
    monkeypatch.setattr(shopify_throttle.time, "monotonic", lambda: clock[0])

    with pytest.raises(httpx.HTTPStatusError):
        [p async for p in iter_products("https://a.myshopify.test", "vinyl")]
    clock[0] += shopify_throttle.COOLDOWN_SECONDS - 1
    with pytest.raises(ShopifyCooldownError):
        [p async for p in iter_products("https://b.myshopify.test", "vinyl")]
    clock[0] += 2

    respx.get(_URL_B, params={"limit": "250", "page": "2"}).mock(return_value=_ok([]))
    products = [p async for p in iter_products("https://b.myshopify.test", "vinyl")]
    assert [p["id"] for p in products] == [1]


@respx.mock
async def test_a_429_landing_while_waiting_for_a_turn_cancels_the_request(tmp_config_dir, monkeypatch):
    save_config({"crawl_delay_seconds": 0})
    route = respx.get(_URL_B).mock(return_value=_ok([]))
    slept = []

    async def fake_sleep(seconds):
        slept.append(seconds)
        shopify_throttle.record_429("https://elsewhere/")

    monkeypatch.setattr(shopify_throttle.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(shopify_throttle, "MIN_GAP_SECONDS", 15.0)
    await shopify_throttle.wait_turn()

    with pytest.raises(ShopifyCooldownError):
        await shopify_throttle.wait_turn()
    assert slept
    assert route.call_count == 0


async def test_wait_turn_enforces_the_gap_between_any_two_requests(monkeypatch):
    clock = [1000.0]
    slept = []

    async def fake_sleep(seconds):
        slept.append(seconds)
        clock[0] += seconds

    monkeypatch.setattr(shopify_throttle.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(shopify_throttle.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(shopify_throttle, "MIN_GAP_SECONDS", 15.0)

    await shopify_throttle.wait_turn()
    assert slept == []
    clock[0] += 5
    await shopify_throttle.wait_turn()
    assert slept == [pytest.approx(10.0)]


def test_record_429_logs_the_traffic_that_preceded_it(caplog):
    caplog.set_level("INFO")
    shopify_throttle._requests_since_429 = 7
    shopify_throttle.record_429("https://a.myshopify.test/x")
    assert any("after 7 requests" in r.message for r in caplog.records)
    assert shopify_throttle._requests_since_429 == 0


@respx.mock
async def test_a_cooldown_started_mid_walk_stops_it_before_the_pacing_sleep(tmp_config_dir, monkeypatch):
    save_config({"crawl_delay_seconds": 40})
    sleeps = []

    async def fake_sleep(seconds):
        sleeps.append(seconds)

    monkeypatch.setattr("catalog_http.sleep", fake_sleep)
    respx.get(_URL_A, params={"limit": "250", "page": "1"}).mock(return_value=_ok([{"id": 1}]))
    walk = iter_products("https://a.myshopify.test", "vinyl")
    assert (await walk.__anext__())["id"] == 1
    sleeps.clear()

    shopify_throttle.record_429("https://b.myshopify.test/x")
    with pytest.raises(ShopifyCooldownError):
        await walk.__anext__()
    assert sleeps == []
