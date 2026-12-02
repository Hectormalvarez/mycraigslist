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


def test_views_filter_by_search_name(tmp_path) -> None:
    conn = store.connect(tmp_path / "cars.db")
    store.upsert_listings(
        conn, [row("A", "2015 Honda Civic LX", 8000, miles=90000)], search_name="civic"
    )
    store.upsert_listings(
        conn, [row("T", "2020 Toyota Tacoma", 14000)], search_name="tacoma"
    )

    civic = explore.stats_view(conn, 9500, 120000, search_name="civic")
    assert "1 listings collected" in civic
    assert "tacoma" not in civic

    everything = explore.stats_view(conn, 9500, 120000)
    assert "2 listings collected" in everything

    unknown = explore.stats_view(conn, 9500, 120000, search_name="nosuch")
    assert unknown == explore.EMPTY_REPLY

    stale_civic = explore.stale_view(conn, search_name="civic")
    assert "still listed" in stale_civic
    assert "Civic" in stale_civic
    assert "Tacoma" not in stale_civic

    assert (
        explore.pricecuts_view(conn, search_name="tacoma")
        == "no price cuts recorded yet - I'll keep watching."
    )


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


def test_stale_labels_market_vs_watched_ages(tmp_path) -> None:
    conn = store.connect(tmp_path / "cars.db")
    store.upsert_listings(conn, [row("A", "2015 Honda Civic", 8000)])
    store.upsert_listings(conn, [row("B", "2012 Toyota Corolla", 6000)])
    now = datetime.now(timezone.utc)
    conn.execute(
        "UPDATE listings SET posted_at = ?, first_seen = ? WHERE listing_id = 'A'",
        ((now - timedelta(days=12)).isoformat(), (now - timedelta(days=1)).isoformat()),
    )
    conn.execute(
        "UPDATE listings SET first_seen = ? WHERE listing_id = 'B'",
        ((now - timedelta(days=3)).isoformat(),),
    )
    conn.commit()
    text = explore.stale_view(conn, now=now)
    assert "12d on market" in text and "Civic" in text
    assert "3d watched" in text and "Corolla" in text
    assert text.index("12d") < text.index("3d")  # oldest first


def test_stale_flags_seller_updated_posts(tmp_path) -> None:
    conn = store.connect(tmp_path / "cars.db")
    store.upsert_listings(conn, [row("A", "2015 Honda Civic", 8000)])
    now = datetime.now(timezone.utc)
    conn.execute(
        "UPDATE listings SET posted_at = ?, updated_at = ? WHERE listing_id = 'A'",
        ((now - timedelta(days=12)).isoformat(), (now - timedelta(days=2)).isoformat()),
    )
    conn.commit()
    text = explore.stale_view(conn, now=now)
    assert "(seller updated" in text
    assert "12d on market" in text  # age clock stays on the posting date


def test_stale_separates_not_recently_seen(tmp_path) -> None:
    conn = store.connect(tmp_path / "cars.db")
    store.upsert_listings(conn, [row("A", "2015 Honda Civic", 8000)])
    store.upsert_listings(conn, [row("B", "2012 Toyota Corolla", 6000)])
    now = datetime.now(timezone.utc)
    conn.execute(
        "UPDATE listings SET last_seen = ? WHERE listing_id = 'B'",
        ((now - timedelta(days=5)).isoformat(),),
    )
    conn.commit()
    text = explore.stale_view(conn, now=now)
    assert any("still listed" in line for line in text.splitlines())
    assert any("not seen recently" in line for line in text.splitlines())
    assert any("not seen 5d" in line for line in text.splitlines())
    still = text.split("not seen recently")[0]
    assert "Corolla" not in still  # the gone car never poses as inventory


def test_posted_offset_formats_parse() -> None:
    assert explore._parse_ts("2026-11-20T10:00:00-0800") is not None
    assert explore._parse_ts("garbage") is None
    assert explore._parse_ts(None) is None
