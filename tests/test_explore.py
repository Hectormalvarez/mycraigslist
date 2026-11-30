"""US-003 acceptance: /stats, /pricecuts, /stale answers from the local store."""

from datetime import datetime, timedelta, timezone

from mcraigs import explore, store
from mcraigs.parser import ListingRow, parse_year


def row(
    listing_id: str, title: str, price: int | None, miles: int | None = None
) -> ListingRow:
    return ListingRow(
        listing_id=listing_id,
        title=title,
        url=f"https://x.test/view/d/a/{listing_id}",
        price=price,
        miles=miles,
        location="oakland",
        year=parse_year(title),
    )


def test_model_of_variants() -> None:
    assert explore._model_of("2015 Honda Civic LX", 2015) == "civic"
    assert explore._model_of("Honda Civic 2015", 2015) == "civic"
    assert explore._model_of("2015 Civic", 2015) == "civic"
    assert explore._model_of("2015 Toyota Taho 4WD", 2015) == "taho"
    assert explore._model_of("Civic runs great", None) == "civic"
    assert explore._model_of("2015", 2015) is None
    assert explore._model_of("2015 Honda", 2015) == "honda"


def test_within_one_boundaries() -> None:
    assert explore._within_one("tahoe", "taho")
    assert explore._within_one("civic", "civics")
    assert not explore._within_one("civic", "accord")
    assert not explore._within_one("civic", "civcs")


def test_stats_view_answers_ac1(tmp_path) -> None:
    conn = store.connect(tmp_path / "cars.db")
    store.upsert_listings(
        conn,
        [
            row("A", "2015 Honda Civic LX", 8000, miles=90000),
            row("B", "2012 Toyota Corolla", 6500),
            row("C", "2015 Honda Civic EX", 9500, miles=110000),
            row("D", "2009 Ford F-150", 12000),  # over max_price: never a deal
        ],
    )
    text = explore.stats_view(conn, max_price=9500, max_miles=120000)
    assert "4 listings collected" in text
    assert "3 pass your thresholds" in text
    assert "median price overall: $8,750" in text
    assert "civic: 2 listed" in text
    assert "$6,500" in text  # cheapest passing listing leads the deals
    deals = text.split("\U0001f4b0")[1:]
    assert all("F-150" not in part for part in deals)


def test_stats_groups_misspelled_models_ac4(tmp_path) -> None:
    conn = store.connect(tmp_path / "cars.db")
    store.upsert_listings(
        conn,
        [
            row("A", "2015 Chevrolet Tahoe LT", 20000),
            row("B", "2015 Chevrolet Taho", 19000),
            row("C", "2015 Chevrolet TAHOE", 21000),
        ],
    )
    text = explore.stats_view(conn, 30000, 200000)
    assert "tahoe: 3 listed" in text


def test_pricecuts_ranks_by_cut_ac2(tmp_path) -> None:
    conn = store.connect(tmp_path / "cars.db")
    store.upsert_listings(conn, [row("A", "2015 Honda Civic", 9000)])
    store.upsert_listings(conn, [row("A", "2015 Honda Civic", 7000)])  # -2000
    store.upsert_listings(conn, [row("B", "2012 Toyota Corolla", 6000)])
    store.upsert_listings(conn, [row("B", "2012 Toyota Corolla", 5500)])  # -500
    store.upsert_listings(conn, [row("C", "2009 Ford F-150", 8000)])  # never cut
    text = explore.pricecuts_view(conn)
    assert "2 price cut(s), biggest first" in text
    lines = text.splitlines()
    assert "-$2,000: $9,000 -> $7,000" in lines[1]
    assert "-$500: $6,000 -> $5,500" in lines[2]
    assert all("F-150" not in line for line in lines[1:])


def test_stale_ranks_by_days_ac3(tmp_path) -> None:
    conn = store.connect(tmp_path / "cars.db")
    store.upsert_listings(conn, [row("A", "2015 Honda Civic", 8000)])
    store.upsert_listings(conn, [row("B", "2012 Toyota Corolla", 6000)])
    aged = (datetime.now(timezone.utc) - timedelta(days=12)).isoformat(
        timespec="seconds"
    )
    conn.execute(
        "UPDATE listings SET first_seen = ? WHERE listing_id = 'A'", (aged,)
    )
    conn.commit()
    text = explore.stale_view(conn, now=datetime.now(timezone.utc))
    lines = text.splitlines()
    assert lines[0].startswith("\U0001f553")
    assert lines[1].startswith("12d") and "Civic" in lines[1]
    assert lines[2].startswith("0d") and "Corolla" in lines[2]


def test_empty_store_answers_plainly_ac6(tmp_path) -> None:
    conn = store.connect(tmp_path / "cars.db")
    assert explore.stats_view(conn, 9500, 120000) == explore.EMPTY_REPLY
    assert explore.pricecuts_view(conn) == explore.EMPTY_REPLY
    assert explore.stale_view(conn) == explore.EMPTY_REPLY
