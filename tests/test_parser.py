"""T3 acceptance: parse real fixture markup offline; edge cases never lie."""

from pathlib import Path

import pytest

from mcraigs.parser import (
    ListingRow,
    listing_id_from_url,
    parse_detail_page,
    parse_price,
    parse_search_page,
    parse_year,
)

FIXTURE = Path(__file__).parent / "fixtures" / "search_page.html"


def test_real_fixture_parses_rows() -> None:
    rows = parse_search_page(FIXTURE.read_text())
    assert len(rows) >= 100  # a live sfbay cta page carries hundreds of rows
    first = rows[0]
    assert first.listing_id and first.title and first.url.startswith("http")
    assert first.price is None or first.price > 0


def test_row_fields_match_fixture_markup() -> None:
    rows = parse_search_page(FIXTURE.read_text())
    pilot = next(r for r in rows if "Honda Pilot" in r.title)
    assert pilot.price == 1495
    assert pilot.year == 2009
    assert "hayward" in pilot.location


def test_duplicates_within_a_page_dedupe() -> None:
    row = (
        '<li class="cl-static-search-result"><a href="https://x.test/view/d/a/TOKEN1">'
        '<div class="title">2015 car</div><div class="details">'
        '<div class="price">$5,000</div><div class="location">city</div></div></a></li>'
    )
    html = f"<ul>{row}{row}</ul>"
    rows = parse_search_page(html)
    assert len(rows) == 1


def test_missing_price_is_none_not_zero() -> None:
    html = (
        '<li class="cl-static-search-result"><a href="https://x.test/view/d/a/TOKEN2">'
        '<div class="title">2001 car</div></a></li>'
    )
    row = parse_search_page(html)[0]
    assert row.price is None
    assert row.location == ""
    assert row.year == 2001


@pytest.mark.parametrize(
    "text, expected",
    [
        ("$1,495", 1495),
        ("$9500", 9500),
        ("", None),
        ("$abc", None),
        ("free", None),
    ],
)
def test_parse_price(text: str, expected: int | None) -> None:
    assert parse_price(text) == expected


@pytest.mark.parametrize(
    "title, expected",
    [
        ("2009 Honda Pilot LX", 2009),
        ("mustang fastback 1968", 1968),
        ("no year here", None),
        ("truck $1,995 runs great", None),  # a price is not a year
    ],
)
def test_parse_year(title: str, expected: int | None) -> None:
    assert parse_year(title) == expected


def test_listing_id_from_url_variants() -> None:
    view_url = "https://www.craigslist.org/view/d/hayward-2009-honda/fsBj9Fg2vsAWMWAEt3eWeB"
    assert listing_id_from_url(view_url) == "fsBj9Fg2vsAWMWAEt3eWeB"
    assert listing_id_from_url("https://x.test/view/d/a/TOKEN1.html") == "TOKEN1"
    assert listing_id_from_url("https://x.test/view/d/a/TOKEN1") == "TOKEN1"
    # nothing extractable -> keep the whole URL so dedupe never collides
    assert listing_id_from_url("https://x.test/") == "https://x.test/"
    assert listing_id_from_url("https://x.test") == "https://x.test"


def test_real_detail_fixture_parses_attrs() -> None:
    info = parse_detail_page(
        (Path(__file__).parent / "fixtures" / "detail_page.html").read_text()
    )
    assert info.miles == 179628
    assert info.seller_type == "owner"
    assert info.title_status == "clean"
    assert info.price == 1495


def test_detail_page_without_attrs_yields_nones() -> None:
    info = parse_detail_page("<html><head><title>some car</title></head><body>text</body></html>")
    assert info.miles is None
    assert info.seller_type is None
    assert info.title_status is None
    assert info.price is None


def test_rows_are_frozen_dataclasses() -> None:
    rows = parse_search_page(FIXTURE.read_text())
    assert isinstance(rows[0], ListingRow)
    with pytest.raises(Exception):  # noqa: B017 - frozen dataclass immutability
        rows[0].price = 1  # type: ignore[misc]


def test_detail_fixture_with_updated_line_parses_both_dates() -> None:
    info = parse_detail_page(
        (Path(__file__).parent / "fixtures" / "detail_page_updated.html").read_text()
    )
    assert info.posted_at == "2026-11-29T15:53:37-0800"
    assert info.updated_at == "2026-11-30T10:00:00-0800"


def test_detail_without_updated_line_has_none() -> None:
    info = parse_detail_page(
        (Path(__file__).parent / "fixtures" / "detail_page.html").read_text()
    )
    assert info.posted_at == "2026-11-29T15:53:37-0800"
    assert info.updated_at is None


def test_malformed_updated_line_never_raises() -> None:
    html = (
        "<html><head><title>car</title></head><body>"
        '<p id="display-date"><time class="date" datetime="2026-11-29T15:53:37-0800">x</time></p>'
        '<div class="postinginfos"><p class="postinginfo">updated: </p></div>'
        "</body></html>"
    )
    info = parse_detail_page(html)
    assert info.posted_at == "2026-11-29T15:53:37-0800"
    assert info.updated_at is None
