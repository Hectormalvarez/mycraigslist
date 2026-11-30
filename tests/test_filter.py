"""T5 acceptance: threshold edges, including the unknown-miles case."""

from mcraigs.filter import passes_miles, passes_price, passes_thresholds
from mcraigs.parser import ListingRow


def make_row(price: int | None = 5000, miles: int | None = 80000) -> ListingRow:
    return ListingRow(
        listing_id="TOK1",
        title="2015 car",
        url="https://x.test/view/d/a/TOK1",
        price=price,
        miles=miles,
    )


def test_price_edges() -> None:
    assert passes_price(9500, 9500)          # at the ceiling passes
    assert not passes_price(9501, 9500)
    assert not passes_price(0, 9500)
    assert not passes_price(None, 9500)      # unpriced = not a deal


def test_miles_edges() -> None:
    assert passes_miles(120000, 120000)
    assert not passes_miles(120001, 120000)
    assert passes_miles(None, 120000)        # unknown miles: still a candidate


def test_combined_thresholds() -> None:
    assert passes_thresholds(make_row(), max_price=9500, max_miles=120000)
    assert not passes_thresholds(
        make_row(price=9999), max_price=9500, max_miles=120000
    )
    assert not passes_thresholds(
        make_row(miles=999999), max_price=9500, max_miles=120000
    )
