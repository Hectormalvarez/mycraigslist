"""US-007R M2: v2 store foundation — schema, v1->v2 migration, watches, hits, triage, outbox."""

import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from mcraigs.parser import ListingRow
from mcraigs.v2 import outbox, store, watches


def row(listing_id: str, price: int | None = 5000) -> ListingRow:
    return ListingRow(
        listing_id=listing_id,
        title=f"2015 car {listing_id}",
        url=f"https://x.test/view/d/a/{listing_id}",
        price=price,
        location="oakland",
        year=2015,
    )


V1_LISTINGS = """
CREATE TABLE listings (
    listing_id  TEXT PRIMARY KEY,
    first_seen  TEXT NOT NULL,
    last_seen   TEXT NOT NULL,
    removed_at  TEXT,
    posted_at   TEXT,
    updated_at  TEXT,
    detail_html TEXT,
    title       TEXT NOT NULL,
    price       INTEGER,
    miles       INTEGER,
    location    TEXT NOT NULL DEFAULT '',
    seller_type TEXT,
    url         TEXT NOT NULL,
    year        INTEGER,
    raw_json    TEXT NOT NULL
);
CREATE TABLE listing_snapshots (
    listing_id TEXT NOT NULL,
    seen_at    TEXT NOT NULL,
    price      INTEGER
);
"""


def make_v1_db(tmp_path) -> str:
    """A faithful pre-v2 database: US-004-era schema, two cars, one price cut."""
    db = tmp_path / "legacy.db"
    legacy = sqlite3.connect(db)
    legacy.executescript(V1_LISTINGS)
    ts = "2026-11-20T10:00:00+00:00"
    for lid, price in (("OLD1", 13200), ("OLD2", 7000)):
        legacy.execute(
            "INSERT INTO listings (listing_id, first_seen, last_seen, title,"
            " price, location, url, year, raw_json)"
            " VALUES (?, ?, ?, '2010 legacy car', ?, 'oakland',"
            f" 'https://x.test/view/d/a/{lid}', 2010, '{{}}')",
            (lid, ts, ts, price),
        )
    legacy.execute(
        "INSERT INTO listing_snapshots VALUES"
        " ('OLD1', '2026-11-20T10:00:00+00:00', 13200)"
    )
    legacy.execute(
        "INSERT INTO listing_snapshots VALUES"
        " ('OLD1', '2026-11-25T10:00:00+00:00', 12500)"
    )
    legacy.commit()
    legacy.close()
    return str(db)


def test_fresh_db_has_v2_schema(tmp_path) -> None:
    conn = store.connect(tmp_path / "cars.db")
    tables = {
        r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    assert {"watches", "watch_hits", "poll_health", "alerts"} <= tables
    columns = {r[1] for r in conn.execute("PRAGMA table_info(listings)")}
    assert {"status", "photo_url", "posted_at", "detail_html"} <= columns


def test_migration_from_v1_db_preserves_data(tmp_path) -> None:
    db_path = make_v1_db(tmp_path)
    conn = store.connect(db_path)  # the migration itself
    columns = {r[1] for r in conn.execute("PRAGMA table_info(listings)")}
    assert {"status", "photo_url"} <= columns  # added
    count, = conn.execute("SELECT COUNT(*) FROM listings").fetchone()
    assert count == 2  # both cars survive
    (status,) = conn.execute(
        "SELECT status FROM listings WHERE listing_id = 'OLD1'"
    ).fetchone()
    assert status == "new"  # default backfills
    snapshots, = conn.execute(
        "SELECT COUNT(*) FROM listing_snapshots"
    ).fetchone()
    assert snapshots == 2
    conn2 = store.connect(db_path)  # idempotent: a second open is a no-op
    assert conn2.execute("SELECT COUNT(*) FROM watches").fetchone()[0] == 0


def test_bootstrap_seeds_once_and_backfills_hits(tmp_path) -> None:
    conn = store.connect(tmp_path / "cars.db")
    store.upsert_listings(conn, [row("A"), row("B")])
    seed = watches.Watch(name="main", url="https://x.test/search", max_price=9500, max_miles=120000)
    assert watches.bootstrap_watches(conn, seed) is True
    assert watches.count_watches(conn) == 1
    assert store.count_for_watch(conn, "main") == 2  # the whole pool is claimed

    # a second boot must NOT duplicate or resurrect: dropped watches stay dropped
    watches.delete_watch(conn, "main")
    assert watches.bootstrap_watches(conn, seed) is False
    assert watches.count_watches(conn) == 0


def test_watch_crud_budgets_pause_rename_delete(tmp_path) -> None:
    conn = store.connect(tmp_path / "cars.db")
    assert watches.upsert_watch(conn, "civic", "https://x.test/c", 8000, 120000) is True
    assert watches.upsert_watch(conn, "civic", "https://x.test/c2", 9000, None) is False
    watch = watches.get_watch(conn, "civic")
    assert watch.url == "https://x.test/c2" and watch.max_price == 9000

    watches.set_budgets(conn, "civic", 12000, 140000)
    watches.set_paused(conn, "civic", True)
    assert watches.get_watch(conn, "civic").paused is True
    assert watches.get_watch(conn, "civic").max_miles == 140000

    store.upsert_listings(conn, [row("A")])
    store.record_watch_hits(conn, ["A"], "civic")
    assert watches.rename_watch(conn, "civic", "honda-civic") is True
    assert store.count_for_watch(conn, "honda-civic") == 1  # hits follow the rename
    with pytest.raises(ValueError, match="lowercase"):
        watches.rename_watch(conn, "honda-civic", "civic!")  # bad slug raises with the reason

    assert watches.delete_watch(conn, "honda-civic") is True
    assert watches.delete_watch(conn, "honda-civic") is False


def test_watch_cap_enforced(tmp_path) -> None:
    conn = store.connect(tmp_path / "cars.db")
    for i in range(watches.MAX_WATCHES):
        watches.upsert_watch(conn, f"w{i}", f"https://x.test/{i}", None, None)
    with pytest.raises(ValueError, match="cap"):
        watches.upsert_watch(conn, "extra", "https://x.test/x", None, None)
    # replacing an existing watch at the cap is still allowed
    assert watches.upsert_watch(conn, "w4", "https://x.test/new", None, None) is False


def test_watch_name_length_is_capped_for_callback_data() -> None:
    longest = "a" * watches.MAX_NAME_CHARS
    assert watches.validate_name(longest) == longest
    with pytest.raises(ValueError, match="too long"):
        watches.validate_name("a" * (watches.MAX_NAME_CHARS + 1))


def test_watch_hits_are_many_to_many(tmp_path) -> None:
    conn = store.connect(tmp_path / "cars.db")
    store.upsert_listings(conn, [row("A"), row("B")])
    new = store.record_watch_hits(conn, ["A", "B"], "civic")
    assert new == ["A", "B"]
    assert store.record_watch_hits(conn, ["A"], "civic") == []  # refresh, not re-hit
    assert store.record_watch_hits(conn, ["A"], "tacoma") == ["A"]  # second watch claims it
    assert store.count_for_watch(conn, "civic") == 2
    assert store.count_for_watch(conn, "tacoma") == 1


def test_triage_status_and_photo_url(tmp_path) -> None:
    conn = store.connect(tmp_path / "cars.db")
    store.upsert_listings(conn, [row("A")])
    store.set_listing_status(conn, "A", store.STATUS_SHORTLISTED)
    store.set_photo_url(conn, "A", "https://img.test/1.jpg")
    store.set_photo_url(conn, "A", "https://img.test/2.jpg")  # first write wins
    listing = store.get_listing(conn, "A")
    assert listing["status"] == "shortlisted"
    assert listing["photo_url"] == "https://img.test/1.jpg"
    with pytest.raises(ValueError, match="triage status"):
        store.set_listing_status(conn, "A", "deleted")


def test_prev_price_drop_math(tmp_path) -> None:
    conn = store.connect(tmp_path / "cars.db")
    store.upsert_listings(conn, [row("A", 13200)])
    assert store.prev_price(conn, "A") is None  # never changed: no badge
    store.upsert_listings(conn, [row("A", 12000)])  # the cut
    assert store.prev_price(conn, "A") == 13200  # badge: -$1,200
    store.upsert_listings(conn, [row("A", 12000)])  # no-change poll
    assert store.prev_price(conn, "A") == 13200  # stable


def test_prev_prices_batches_a_whole_screen_in_one_pass(tmp_path) -> None:
    """Eight cards, one query - and the same answer as the single-row helper."""
    conn = store.connect(tmp_path / "cars.db")
    store.upsert_listings(conn, [row("A", 13200), row("B", 8000)])
    store.upsert_listings(conn, [row("A", 12000)])  # A drops, B never moves

    assert store.prev_prices(conn, ["A", "B"]) == {"A": 13200}  # no key = no drop
    assert store.prev_prices(conn, ["A"]) == {"A": store.prev_price(conn, "A")}
    assert store.prev_prices(conn, []) == {}  # an empty screen never queries

    store.upsert_listings(conn, [row("A", 11000)])  # a second cut
    assert store.prev_prices(conn, ["A"]) == {"A": 12000}  # newest, not oldest


def test_outbox_dedupe_retry_and_gave_up(tmp_path) -> None:
    conn = store.connect(tmp_path / "cars.db")
    assert outbox.queue_alert(conn, "A", "telegram", "car A") is True
    assert outbox.queue_alert(conn, "A", "telegram", "car A") is False
    alert = outbox.pending_alerts(conn)[0]
    assert alert["listing_id"] == "A" and alert["attempts"] == 0
    for _ in range(outbox.ALERT_MAX_ATTEMPTS):
        outbox.bump_attempt(conn, "A", "telegram")
    assert outbox.gave_up(conn, "A", "telegram") is True
    outbox.queue_gave_up_notice(conn, alert)
    meta = outbox.pending_alerts(conn)[-1]
    assert meta["listing_id"] == "meta:gave-up:A"
    assert "stopped retrying" in meta["payload"]


def test_health_record_and_prune(tmp_path) -> None:
    conn = store.connect(tmp_path / "cars.db")
    watches.record_health(conn, "civic", ok=True, result_count=12)
    stale = (datetime.now(timezone.utc) - timedelta(days=20)).isoformat(timespec="seconds")
    conn.execute(
        "INSERT INTO poll_health (watch_name, ts, ok, result_count)"
        " VALUES ('civic', ?, 1, 3)",
        (stale,),
    )
    conn.commit()
    removed = watches.prune_health(conn)
    assert removed == 1
    remaining = conn.execute("SELECT COUNT(*) FROM poll_health").fetchone()[0]
    assert remaining == 1
