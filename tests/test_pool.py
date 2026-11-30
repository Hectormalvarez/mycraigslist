"""T9 acceptance: pool stats from stored listings; reliability gates."""

import sqlite3

from mcraigs.parser import ListingRow
from mcraigs.pool import era_label, pool_stats_from_store
from mcraigs.store import connect, upsert_listings


def row(year: int | None, price: int | None, miles: int | None = None, lid: str = "x") -> ListingRow:
    return ListingRow(
        listing_id=lid,
        title=f"{year or ''} car".strip(),
        url=f"https://x.test/view/d/a/{lid}",
        price=price,
        miles=miles,
        year=year,
    )


def connect_tmp(tmp_path) -> sqlite3.Connection:
    return connect(tmp_path / "db")


def test_era_label_bands() -> None:
    assert era_label(2009) == "2005-2011"
    assert era_label(2015) == "2012-2017"
    assert era_label(1955) == "1948-1989"
    assert era_label(2030) is None


def test_pool_stats_medians_and_reliability(tmp_path) -> None:
    conn = connect_tmp(tmp_path)
    upsert_listings(conn, [row(2013, 5000 + i * 100, lid=f"p{i}") for i in range(40)])

    stats = pool_stats_from_store(conn)
    assert stats.priced == 40
    assert stats.reliable is True
    prices = stats.era_prices["2012-2017"]
    assert prices == sorted(prices)
    assert stats.era_medians["2012-2017"] == 6950  # median of 40 evenly spaced


def test_small_pool_is_not_reliable(tmp_path) -> None:
    conn = connect_tmp(tmp_path)
    upsert_listings(conn, [row(2013, 5000, lid="only")])
    stats = pool_stats_from_store(conn)
    assert stats.reliable is False
    assert stats.miles_usable is False


def test_miles_component_needs_a_sample(tmp_path) -> None:
    conn = connect_tmp(tmp_path)
    rows = [row(2013, 5000 + i * 100, miles=100000 + i * 1000, lid=f"m{i}") for i in range(20)]
    upsert_listings(conn, rows)
    stats = pool_stats_from_store(conn)
    assert len(stats.price_per_kmile) == 20
    assert stats.miles_usable is True
    assert stats.price_per_kmile_median is not None

    small = [row(2013, 5000 + i, miles=100000 + i, lid=f"s{i}") for i in range(5)]
    upsert_listings(conn, small)
    stats = pool_stats_from_store(conn)
    assert stats.miles_usable is True  # 25 samples >= 8


def test_miles_component_unusable_with_tiny_pool(tmp_path) -> None:
    conn = connect_tmp(tmp_path)
    upsert_listings(conn, [row(2013, 5000 + i, miles=100000 + i, lid=f"t{i}") for i in range(5)])
    stats = pool_stats_from_store(conn)
    assert stats.miles_usable is False


def test_unpriced_and_yearless_rows_are_handled(tmp_path) -> None:
    conn = connect_tmp(tmp_path)
    rows = [row(2013, 5000 + i, lid=f"p{i}") for i in range(30)]
    rows.append(row(None, 3000, lid="noyear"))
    rows.append(row(2013, None, lid="noprice"))
    upsert_listings(conn, rows)
    stats = pool_stats_from_store(conn)
    assert stats.priced == 31  # unpriced excluded; yearless-but-priced counted
    assert "2012-2017" in stats.era_prices
    assert len(stats.era_prices["2012-2017"]) == 30  # yearless row skipped for era


def test_price_percentile_ranks_within_era(tmp_path) -> None:
    conn = connect_tmp(tmp_path)
    upsert_listings(conn, [row(2013, 1000 * (i + 1), lid=f"p{i}") for i in range(40)])
    stats = pool_stats_from_store(conn)
    assert stats.price_percentile("2012-2017", 1000) == 39 / 40  # cheapest
    assert stats.price_percentile("2012-2017", 40000) == 0.0  # priciest
    assert stats.price_percentile("1990-2004", 1000) is None  # empty era
