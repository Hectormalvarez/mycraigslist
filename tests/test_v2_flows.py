"""v2 flows: the registry agrees with the constants it replaces."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from mcraigs.v2 import cards, flows, market  # noqa: E402


def test_cars_flow_reproduces_every_legacy_constant():
    """Phase 1 must change nothing about a car watch."""
    cars = flows.CARS
    assert cars.price_floor == market.PRICE_FLOOR
    assert cars.band_width == 2000  # what price_bands() has always cut with
    assert cars.pages == cards.MARKET_PAGES
    assert cars.budget_fields == ("price", "miles")
    assert cars.money_only is False
    assert cars.attr_labels == market.CAR_ATTR_FIELDS
    assert cars.price_ladder == cards.PRICE_PRESETS
    assert cars.keywords_required is False


def test_every_flow_names_only_real_pages():
    known = set(cards.MARKET_TITLES) | {"items"}
    for flow in (*flows.FLOWS, flows.GENERIC):
        assert flow.pages, flow.key
        assert set(flow.pages) <= known, flow.key
        assert len(set(flow.pages)) == len(flow.pages), flow.key  # no dupes


def test_money_only_flows_never_ask_for_mileage():
    for flow in (flows.FURNITURE, flows.ANYTHING, flows.GENERIC):
        assert flow.money_only is True
        assert "miles" not in flow.budget_fields


def test_furniture_has_no_bait_floor_and_no_car_pages():
    furniture = flows.FURNITURE
    assert furniture.price_floor == 0
    assert "years" not in furniture.pages
    assert "makes" not in furniture.pages
    assert "value" not in furniture.pages
    assert furniture.band_width is None  # derived from its own spread


def test_only_the_general_category_demands_keywords():
    required = [flow.key for flow in flows.FLOWS if flow.keywords_required]
    assert required == ["anything"]


def test_an_unbuilt_category_degrades_instead_of_raising():
    bikes = flows.for_code("bia")  # real code, no flow yet
    assert bikes is flows.GENERIC
    assert bikes.money_only is True
    assert flows.for_code("") is flows.GENERIC
    assert flows.for_code(None) is flows.GENERIC
    assert flows.for_code("NOT-A-CATEGORY") is flows.GENERIC


def test_codes_map_to_their_flow_both_ways():
    assert flows.for_code("cta") is flows.CARS
    assert flows.for_code("CTD") is flows.CARS  # case-insensitive
    assert flows.for_code("fua") is flows.FURNITURE
    assert flows.for_code("sss") is flows.ANYTHING
    for flow in flows.FLOWS:
        for code in flow.codes:
            assert flows.by_key(flow.key) is flow


def test_by_key_rejects_the_unknown():
    assert flows.by_key("cars") is flows.CARS
    assert flows.by_key("  Cars ") is flows.CARS
    assert flows.by_key("hovercraft") is None
    assert flows.by_key(None) is None


def test_for_url_reads_the_category_out_of_a_watch_url():
    """The two watches on the live box are both car searches."""
    odyssey = (
        "https://www.craigslist.org/search/city/austin-tx?cat=cta&postal=78759"
        "&purveyor=owner&radius=50&query=honda+odyssey"
    )
    toyota = (
        "https://www.craigslist.org/search/city/austin-tx?auto_make_model=toyota"
        "&cat=cta&postal=78759&radius=50&query=toyota"
    )
    assert flows.for_url(odyssey) is flows.CARS
    assert flows.for_url(toyota) is flows.CARS
    assert flows.for_url("https://austin.craigslist.org/search/city/austin-tx?cat=fua") is flows.FURNITURE
    assert flows.for_url("https://www.craigslist.org/search/cta?query=lamp") is flows.CARS
    assert flows.for_url("") is flows.GENERIC


@pytest.mark.parametrize("flow", flows.FLOWS)
def test_no_flow_ships_an_empty_identity(flow):
    assert flow.noun and flow.plural and flow.label and flow.emoji
    assert flow.noun != flow.plural
