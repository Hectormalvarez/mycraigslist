"""T4 acceptance: schema, dedupe, price-history snapshots, alert retry state."""

import sqlite3


from mcraigs.parser import ListingRow
from mcraigs.store import (
    alert_gave_up,
    bump_alert_attempt,
    connect,
    get_listing,
    get_state,
    mark_alert_sent,
    mark_digest_sent,
    pending_alerts,
    pending_digest,
    queue_alert,
    queue_digest,
    record_poll,
    set_state,
    store_detail_html,
    update_listing,
    upsert_listings,
)


def row(listing_id: str = "TOK1", price: int | None = 5000) -> ListingRow:
    return ListingRow(
        listing_id=listing_id,
        title="2015 car",
        url=f"https://x.test/view/d/a/{listing_id}",
        price=price,
        location="city",
        year=2015,
    )


def test_connect_is_wal_and_idempotent(tmp_path) -> None:
    db = tmp_path / "cars.db"
    conn = connect(db)
    assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    conn2 = connect(db)  # re-opening must not choke on existing schema
    assert conn2.execute("SELECT COUNT(*) FROM listings").fetchone()[0] == 0


def test_upsert_returns_only_new_listings(tmp_path) -> None:
    conn = connect(tmp_path / "cars.db")
    first = upsert_listings(conn, [row("A"), row("B")])
    assert {r.listing_id for r in first} == {"A", "B"}
    again = upsert_listings(conn, [row("A"), row("B")])
    assert again == []
    third = upsert_listings(conn, [row("C")])
    assert {r.listing_id for r in third} == {"C"}


def test_snapshot_records_only_price_changes(tmp_path) -> None:
    conn = connect(tmp_path / "cars.db")
    upsert_listings(conn, [row("A", price=5000)])
    upsert_listings(conn, [row("A", price=5000)])  # unchanged: no snapshot
    upsert_listings(conn, [row("A", price=4500)])  # changed: one snapshot
    snapshots = conn.execute(
        "SELECT price FROM listing_snapshots WHERE listing_id = 'A'"
        " ORDER BY seen_at"
    ).fetchall()
    assert [p for (p,) in snapshots] == [5000, 4500]


def test_update_listing_patches_miles(tmp_path) -> None:
    conn = connect(tmp_path / "cars.db")
    upsert_listings(conn, [row("A")])
    update_listing(conn, "A", miles=88000)
    assert get_listing(conn, "A")["miles"] == 88000


def test_update_listing_rejects_unknown_columns(tmp_path) -> None:
    conn = connect(tmp_path / "cars.db")
    upsert_listings(conn, [row("A")])
    try:
        update_listing(conn, "A", nope=1)
    except ValueError:
        pass
    else:  # pragma: no cover
        raise AssertionError("expected ValueError")


def test_record_poll_roundtrip(tmp_path) -> None:
    conn = connect(tmp_path / "cars.db")
    record_poll(
        conn,
        "https://x.test/s",
        http_status=200,
        result_count=120,
        parsed_count=120,
        content_hash="abc",
        changed=True,
    )
    (row_data,) = conn.execute(
        "SELECT search_url, http_status, changed FROM polls"
    ).fetchall()
    assert tuple(row_data) == ("https://x.test/s", 200, 1)


def test_alert_queue_dedupes_and_retries(tmp_path) -> None:
    conn = connect(tmp_path / "cars.db")
    assert queue_alert(conn, "A", "telegram", "payload") is True
    assert queue_alert(conn, "A", "telegram", "payload") is False
    pending = pending_alerts(conn)
    assert len(pending) == 1

    bump_alert_attempt(conn, "A", "telegram")
    assert alert_gave_up(conn, "A", "telegram") is False

    mark_alert_sent(conn, "A", "telegram")
    assert pending_alerts(conn) == []
    assert conn.execute("SELECT status FROM alerts").fetchone()[0] == "sent"


def test_digest_queue_dedupes_per_day_and_ranks(tmp_path) -> None:
    # Dates are literals: the store stamps days in UTC, and any test computing
    # "tomorrow" from a clock goes stale at midnight (found 2026-12-01).
    conn = connect(tmp_path / "cars.db")
    day_one, day_two = "2026-01-10", "2026-01-11"
    assert queue_digest(conn, "A", 40, "payload-a", day=day_one) is True
    assert queue_digest(conn, "A", 40, "payload-a", day=day_one) is False  # same day: filed
    queue_digest(conn, "B", 60, "payload-b", day=day_one)
    queue_digest(conn, "C", 20, "payload-c", day=day_one)

    pending = pending_digest(conn, day=day_one)
    assert [r["listing_id"] for r in pending] == ["B", "A", "C"]  # score DESC

    mark_digest_sent(conn, "B", day_one)
    remaining = pending_digest(conn, day=day_one)
    assert [r["listing_id"] for r in remaining] == ["A", "C"]

    queue_digest(conn, "A", 55, "payload-a2", day=day_two)  # next day: new slot
    assert len(pending_digest(conn, day=day_two)) == 1


def test_tg_state_roundtrip_and_overwrite(tmp_path) -> None:
    conn = connect(tmp_path / "cars.db")
    assert get_state(conn, "last_update_id") is None
    set_state(conn, "last_update_id", "41")
    assert get_state(conn, "last_update_id") == "41"
    set_state(conn, "last_update_id", "57")
    assert get_state(conn, "last_update_id") == "57"


def test_migration_adds_search_name_to_legacy_database(tmp_path) -> None:
    db = tmp_path / "cars.db"
    legacy = sqlite3.connect(db)
    legacy.execute(
        """
        CREATE TABLE listings (
            listing_id TEXT PRIMARY KEY,
            first_seen TEXT NOT NULL,
            last_seen TEXT NOT NULL,
            title TEXT NOT NULL,
            price INTEGER,
            location TEXT NOT NULL DEFAULT '',
            url TEXT NOT NULL,
            year INTEGER,
            raw_json TEXT NOT NULL
        )
        """
    )
    legacy.commit()
    legacy.close()
    conn = connect(db)
    columns = {r[1] for r in conn.execute("PRAGMA table_info(listings)")}
    assert "search_name" in columns


def test_search_attribution_is_first_claim(tmp_path) -> None:
    conn = connect(tmp_path / "cars.db")
    fresh_one = upsert_listings(conn, [row()], search_name="civic")
    assert len(fresh_one) == 1
    assert get_listing(conn, "TOK1")["search_name"] == "civic"

    fresh_two = upsert_listings(conn, [row()], search_name="tacoma")
    assert fresh_two == []  # already known: not fresh for any search
    assert get_listing(conn, "TOK1")["search_name"] == "civic"  # first-claim holds


def test_migration_adds_market_age_columns_to_old_database(tmp_path) -> None:
    db = tmp_path / "cars.db"
    legacy = sqlite3.connect(db)
    legacy.execute(
        """
        CREATE TABLE listings (
            listing_id TEXT PRIMARY KEY,
            first_seen TEXT NOT NULL,
            last_seen  TEXT NOT NULL,
            removed_at TEXT,
            title      TEXT NOT NULL,
            price      INTEGER,
            miles      INTEGER,
            location   TEXT NOT NULL DEFAULT '',
            seller_type TEXT,
            url        TEXT NOT NULL,
            year       INTEGER,
            raw_json   TEXT NOT NULL
        )
        """
    )
    legacy.execute(
        "INSERT INTO listings (listing_id, first_seen, last_seen, title, url, raw_json)"
        " VALUES ('OLD', '2026-11-01T00:00:00+00:00', '2026-11-01T00:00:00+00:00',"
        " 'old car', 'https://x.test/old', '{}')"
    )
    legacy.commit()
    legacy.close()

    conn = connect(db)  # migration runs on first open
    names = {r[1] for r in conn.execute("PRAGMA table_info(listings)")}
    assert {"posted_at", "updated_at", "detail_html"} <= names
    (posted, updated) = conn.execute(
        "SELECT posted_at, updated_at FROM listings WHERE listing_id = 'OLD'"
    ).fetchone()
    assert posted is None and updated is None
    (html,) = conn.execute(
        "SELECT detail_html FROM listings WHERE listing_id = 'OLD'"
    ).fetchone()
    assert html is None

    conn2 = connect(db)  # reopening stays idempotent
    names2 = {r[1] for r in conn2.execute("PRAGMA table_info(listings)")}
    assert {"posted_at", "updated_at"} <= names2


def test_detail_html_stored_once_first_write_wins(tmp_path) -> None:
    conn = connect(tmp_path / "cars.db")
    upsert_listings(conn, [row("A")])
    assert store_detail_html(conn, "A", "<html>first</html>") is True
    assert store_detail_html(conn, "A", "<html>second</html>") is False
    (html,) = conn.execute(
        "SELECT detail_html FROM listings WHERE listing_id = 'A'"
    ).fetchone()
    assert html == "<html>first</html>"


def test_update_listing_writes_market_age_dates(tmp_path) -> None:
    conn = connect(tmp_path / "cars.db")
    upsert_listings(conn, [row("A")])
    update_listing(
        conn,
        "A",
        posted_at="2026-11-20T10:00:00-0800",
        updated_at="2026-11-25T09:00:00-0800",
    )
    (posted, updated) = conn.execute(
        "SELECT posted_at, updated_at FROM listings WHERE listing_id = 'A'"
    ).fetchone()
    assert posted == "2026-11-20T10:00:00-0800"
    assert updated == "2026-11-25T09:00:00-0800"
