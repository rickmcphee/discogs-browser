import json
from pathlib import Path

import httpx
import pytest
import respx

import shopify_throttle
from crawlers.moviemars import Crawler, _SUGGEST_URL

_FIX = Path(__file__).parent / "fixtures" / "crawlers" / "moviemars"


def _load(name):
    return json.loads((_FIX / f"{name}.json").read_text())


@pytest.fixture(autouse=True)
def _no_throttle(monkeypatch):
    shopify_throttle.reset()

    async def _noop():
        return None
    monkeypatch.setattr(shopify_throttle, "wait_turn", _noop)
    yield
    shopify_throttle.reset()


def _p(**kw):
    base = {"type": "Vinyl", "available": True, "title": "Spiderland", "price": "27.95",
            "url": "/products/spiderland?_pos=1", "image": "https://cdn/x.jpg",
            "tags": ["Slint", "Spiderland", "Vinyl"]}
    base.update(kw)
    return base


def _payload(*products):
    return {"resources": {"results": {"products": list(products)}}}


def test_parse_real_fixture_finds_only_the_exact_lp():
    rel = {"artist": "Radiohead", "title": "OK Computer"}
    res = Crawler._parse(rel, _load("ok_computer"))
    assert len(res) == 1
    r = res[0]
    assert r["title"] == "OK Computer [LP]"
    assert r["price"] == 40.95
    assert r["currency"] == "USD"
    assert r["condition"] == "New"
    assert r["url"] == "https://www.moviemars.com/products/ok-computer-lp"
    assert r["cover_image_url"].startswith("https://cdn.shopify.com/")


def test_parse_real_fixture_miss_is_empty():
    rel = {"artist": "Zzxq", "title": "Nonexistent Record"}
    assert Crawler._parse(rel, _load("miss")) == []


def test_requires_vinyl_type_and_availability():
    rel = {"artist": "Slint", "title": "Spiderland"}
    pl = _payload(_p(type="CD"), _p(available=False), _p())
    assert len(Crawler._parse(rel, pl)) == 1


def test_bundle_with_other_medium_is_rejected():
    rel = {"artist": "Led Zeppelin", "title": "Presence"}
    p = _p(title="Presence [Deluxe Edition] [LP/CD]", tags=["Led Zeppelin"])
    assert Crawler._parse(rel, _payload(p)) == []


def test_different_artist_same_title_is_rejected():
    rel = {"artist": "Someone Else", "title": "Spiderland"}
    assert Crawler._parse(rel, _payload(_p())) == []


def test_discogs_disambiguator_and_leading_the_ignored():
    rel = {"artist": "The Slint (2)", "title": "Spiderland"}
    assert len(Crawler._parse(rel, _payload(_p()))) == 1


def test_truncated_artist_tag_matches():
    rel = {"artist": "King Gizzard & The Lizard Wizard", "title": "Spiderland"}
    p = _p(tags=["King Gizzard  The Lizard Wiza", "Vinyl"])
    assert len(Crawler._parse(rel, _payload(p))) == 1


def test_various_artists_skips_artist_check():
    rel = {"artist": "Various", "title": "Spiderland"}
    assert len(Crawler._parse(rel, _payload(_p(tags=["Vinyl"])))) == 1


def test_unreadable_payload_raises():
    with pytest.raises(RuntimeError):
        Crawler._parse({"artist": "a", "title": "b"}, {"nope": 1})


@respx.mock
async def test_search_returns_hits():
    respx.get(_SUGGEST_URL).mock(return_value=httpx.Response(200, json=_load("ok_computer")))
    res = await Crawler().search({"artist": "Radiohead", "title": "OK Computer"}, page=None)
    assert [r["price"] for r in res] == [40.95]
    assert "vinyl" in respx.calls.last.request.url.params["q"]


@respx.mock
async def test_search_429_starts_cooldown_and_raises():
    respx.get(_SUGGEST_URL).mock(return_value=httpx.Response(429))
    with pytest.raises(RuntimeError, match="429"):
        await Crawler().search({"artist": "a", "title": "b"}, page=None)
    assert shopify_throttle.cooldown_remaining() > 0


@respx.mock
async def test_search_non_json_raises():
    respx.get(_SUGGEST_URL).mock(return_value=httpx.Response(200, text="<html>"))
    with pytest.raises(RuntimeError):
        await Crawler().search({"artist": "a", "title": "b"}, page=None)


@respx.mock
async def test_search_cooldown_makes_no_request():
    shopify_throttle.record_429("x")
    route = respx.get(_SUGGEST_URL)
    with pytest.raises(shopify_throttle.ShopifyCooldownError):
        await Crawler().search({"artist": "a", "title": "b"}, page=None)
    assert not route.called


def test_parenthetical_subtitle_distinguishes_recordings():
    rel = {"artist": "Taylor Swift", "title": "1989 (Taylor's Version)"}
    original = _p(title="1989 [LP]", tags=["Taylor Swift"])
    reissue = _p(title="1989 (Taylor's Version) [LP]", tags=["Taylor Swift"], url="/products/tv")
    res = Crawler._parse(rel, _payload(original, reissue))
    assert [r["url"] for r in res] == ["https://www.moviemars.com/products/tv"]
    # and the plain release does not match the re-recording
    plain = Crawler._parse({"artist": "Taylor Swift", "title": "1989"}, _payload(original, reissue))
    assert [r["title"] for r in plain] == ["1989 [LP]"]


def test_format_parenthetical_is_still_ignored():
    rel = {"artist": "Slint", "title": "Spiderland"}
    assert len(Crawler._parse(rel, _payload(_p(title="Spiderland (180g)")))) == 1


def test_non_latin_title_and_artist_match():
    rel = {"artist": "坂本龍一", "title": "音楽図鑑"}
    ok = _p(title="音楽図鑑", tags=["坂本龍一", "Vinyl"])
    other = _p(title="音楽図鑑", tags=["Someone Else"])
    assert len(Crawler._parse(rel, _payload(ok))) == 1
    assert Crawler._parse(rel, _payload(other)) == []


def test_parenthesised_bundle_is_rejected():
    rel = {"artist": "Led Zeppelin", "title": "Presence"}
    p = _p(title="Presence (LP/CD)", tags=["Led Zeppelin"])
    assert Crawler._parse(rel, _payload(p)) == []


def test_results_sorted_cheapest_priced_first():
    rel = {"artist": "Slint", "title": "Spiderland"}
    pl = _payload(_p(price="40.95", url="/products/a"), _p(price=None, url="/products/b"),
                  _p(price="25.95", url="/products/c"))
    res = Crawler._parse(rel, pl)
    assert [r["price"] for r in res] == [25.95, 40.95, None]


@pytest.mark.parametrize("subtitle", ["(Live on Vinyl)", "(Remixes on Vinyl)", "(Live)"])
def test_live_and_remix_subtitles_do_not_match_the_studio_album(subtitle):
    rel = {"artist": "Slint", "title": "Spiderland"}
    assert Crawler._parse(rel, _payload(_p(title=f"Spiderland {subtitle}"))) == []


@pytest.mark.parametrize("bundle", ["Presence [LP/2CD]", "Presence [2CD]", "Presence (LP/2DVD)", "Presence [LP + 3 CD]"])
def test_disc_count_prefixes_count_as_other_media(bundle):
    rel = {"artist": "Led Zeppelin", "title": "Presence"}
    assert Crawler._parse(rel, _payload(_p(title=bundle, tags=["Led Zeppelin"]))) == []


def test_combining_marks_keep_distinct_titles_distinct():
    rel = {"artist": "कलाकार", "title": "किताब"}
    right = _p(title="किताब", tags=["कलाकार"])
    wrong = _p(title="कुतुब", tags=["कलाकार"])
    res = Crawler._parse(rel, _payload(wrong, right))
    assert [r["title"] for r in res] == ["किताब"]


def test_symbol_only_artist_is_still_checked():
    rel = {"artist": "!!!", "title": "Shake the Shudder"}
    ok = _p(title="Shake the Shudder", tags=["!!!"], url="/products/ok")
    other = _p(title="Shake the Shudder", tags=["Someone Else"], url="/products/other")
    assert [r["url"] for r in Crawler._parse(rel, _payload(other, ok))] == ["https://www.moviemars.com/products/ok"]


def test_release_with_no_artist_matches_nothing():
    assert Crawler._parse({"artist": "", "title": "Spiderland"}, _payload(_p())) == []
