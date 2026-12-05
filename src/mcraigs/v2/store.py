"""v2 store: canonical listings, watch hits, triage state, drop math (ADR-008).

Sync sqlite3 — the proven v1 pattern — called from async code through
`asyncio.to_thread` at the boundary. One process, WAL, short transactions.

The v1->v2 migration is idempotent (the US-004 pattern, scaled up): every new
table is CREATE IF NOT EXISTS and every listing column is an ensured ALTER,
so connect() can run on fresh installs and on the live pre-v2 database alike.
"""

from __future__ import annotations

import gzip
import json
import sqlite3
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

from mcraigs.parser import DetailInfo, ListingRow

SCHEMA_V2 = """
-- One row per listing ever seen, whichever search found it. `status` is the
-- owner's triage and survives removal; `detail_gz` keeps the first detail page
-- ever read for this listing (first write wins) so a better parser can be re-run
-- over history; `attrs` and `raw_json` are the page's own fields, untouched.
CREATE TABLE IF NOT EXISTS listings (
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
    photo_url   TEXT,
    status      TEXT NOT NULL DEFAULT 'new',
    title_status TEXT,
    attrs       TEXT,
    detail_gz   BLOB,
    category    TEXT,
    raw_json    TEXT NOT NULL
);

-- Price history: a row is written only when the price actually changed, so the
-- table reads as a list of drops rather than a poll log. Append-only.
CREATE TABLE IF NOT EXISTS listing_snapshots (
    listing_id TEXT NOT NULL,
    seen_at    TEXT NOT NULL,
    price      INTEGER
);
CREATE INDEX IF NOT EXISTS idx_snapshots_listing
    ON listing_snapshots (listing_id, seen_at);

CREATE TABLE IF NOT EXISTS watches (
    name          TEXT PRIMARY KEY,
    url           TEXT NOT NULL,
    max_price     INTEGER,
    max_miles     INTEGER,
    paused        INTEGER NOT NULL DEFAULT 0,
    created_at    TEXT NOT NULL,
    last_polled_at TEXT
);

-- Which search returned which listing, and when it first/last did. Never pruned:
-- an edit to a search's keywords must not erase the pool it used to return.
-- `market.search_since` is what cuts the pool at the last such edit.
CREATE TABLE IF NOT EXISTS watch_hits (
    listing_id  TEXT NOT NULL,
    watch_name  TEXT NOT NULL,
    first_hit_at TEXT NOT NULL,
    last_hit_at  TEXT NOT NULL,
    PRIMARY KEY (listing_id, watch_name)
);
CREATE INDEX IF NOT EXISTS idx_hits_watch ON watch_hits (watch_name);

-- Append-only trail of what each watch asked for, and when. `watches` holds
-- the current version only; editing keywords would otherwise destroy the old
-- query forever, so every change writes a new row instead of overwriting.
CREATE TABLE IF NOT EXISTS watch_history (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    watch_name  TEXT NOT NULL,
    url         TEXT NOT NULL,
    keywords    TEXT,
    max_price   INTEGER,
    max_miles   INTEGER,
    reason      TEXT NOT NULL,
    changed_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_history_watch
    ON watch_history (watch_name, changed_at);

CREATE TABLE IF NOT EXISTS poll_health (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    watch_name   TEXT NOT NULL,
    ts           TEXT NOT NULL,
    ok           INTEGER NOT NULL,
    result_count INTEGER NOT NULL DEFAULT 0,
    note         TEXT
);

CREATE TABLE IF NOT EXISTS alerts (
    listing_id TEXT NOT NULL,
    channel    TEXT NOT NULL,
    status     TEXT NOT NULL DEFAULT 'pending',
    attempts   INTEGER NOT NULL DEFAULT 0,
    payload    TEXT NOT NULL,
    sent_at    TEXT,
    PRIMARY KEY (listing_id, channel)
);

CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT
);
"""

STATUS_NEW = "new"
STATUS_SHORTLISTED = "shortlisted"
STATUS_HIDDEN = "hidden"
TRIAGE_STATUSES = (STATUS_NEW, STATUS_SHORTLISTED, STATUS_HIDDEN)


def utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _ensure_column(
    conn: sqlite3.Connection, table: str, column: str, decl: str
) -> None:
    """Add one column to an existing table if missing (v1->v2 migration)."""
    existing = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
    if column not in existing:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")


def connect(db_path: str | Path) -> sqlite3.Connection:
    """Open (creating if needed) the store in WAL mode with the v2 schema.

    On a pre-v2 database the idempotent ALTERs and CREATEs upgrade it in
    place; v1's tables and data (listings, snapshots, poster dates,
    retained detail HTML) survive untouched.
    """
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    conn.executescript(SCHEMA_V2)
    for column, decl in (
        ("posted_at", "TEXT"),
        ("updated_at", "TEXT"),
        ("detail_html", "TEXT"),
        ("photo_url", "TEXT"),
        ("status", "TEXT NOT NULL DEFAULT 'new'"),
        # capture contract: everything a detail page yields is persisted, so a
        # parser improvement can be re-applied to stored pages, not just new ones
        ("title_status", "TEXT"),
        ("attrs", "TEXT"),
        ("detail_gz", "BLOB"),
        ("category", "TEXT"),
    ):
        _ensure_column(conn, "listings", column, decl)
    return conn


def upsert_listings(
    conn: sqlite3.Connection,
    rows: list[ListingRow],
    now: str | None = None,
    category: str | None = None,
) -> list[str]:
    """Insert or refresh rows; return the listing_ids seen for the first time.

    `category` (the watch's Craigslist `cat`) is stamped on every row it sees, so
    one database can hold cars, bikes and furniture without ambiguity. A later
    watch of another category never blanks an existing value.
    """
    now = now or utcnow_iso()
    existing = {lid for (lid,) in conn.execute("SELECT listing_id FROM listings")}
    fresh = [row.listing_id for row in rows if row.listing_id not in existing]

    for row in rows:
        conn.execute(
            """
            INSERT INTO listings
                (listing_id, first_seen, last_seen, title, price, miles,
                 location, url, year, category, raw_json)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(listing_id) DO UPDATE SET
                last_seen = excluded.last_seen,
                title = excluded.title,
                price = excluded.price,
                miles = COALESCE(excluded.miles, listings.miles),
                location = excluded.location,
                category = COALESCE(excluded.category, listings.category),
                raw_json = excluded.raw_json,
                removed_at = NULL
            """,
            (
                row.listing_id,
                now,
                now,
                row.title,
                row.price,
                row.miles,
                row.location,
                row.url,
                row.year,
                category,
                json.dumps(asdict(row), sort_keys=True),
            ),
        )
        _snapshot_if_price_changed(conn, row, now)
    conn.commit()
    return fresh


def set_meta(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO meta (key, value) VALUES (?, ?)"
        " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, value),
    )
    conn.commit()


def get_meta(conn: sqlite3.Connection, key: str) -> str | None:
    (value,) = conn.execute(
        "SELECT value FROM meta WHERE key = ?", (key,)
    ).fetchone() or (None,)
    return value


def _snapshot_if_price_changed(
    conn: sqlite3.Connection, row: ListingRow, now: str
) -> None:
    """Price history records actual changes only, never noise."""
    (last_price,) = conn.execute(
        "SELECT price FROM listing_snapshots WHERE listing_id = ?"
        " ORDER BY seen_at DESC, rowid DESC LIMIT 1",
        (row.listing_id,),
    ).fetchone() or (None,)
    if last_price != row.price:
        conn.execute(
            "INSERT INTO listing_snapshots (listing_id, seen_at, price)"
            " VALUES (?, ?, ?)",
            (row.listing_id, now, row.price),
        )


def record_watch_hits(
    conn: sqlite3.Connection, listing_ids: list[str], watch_name: str, now: str | None = None
) -> list[str]:
    """Attribute listings to a watch, many-to-many. Returns first-time hits."""
    now = now or utcnow_iso()
    new_hits: list[str] = []
    for listing_id in listing_ids:
        known = conn.execute(
            "SELECT 1 FROM watch_hits WHERE listing_id = ? AND watch_name = ?",
            (listing_id, watch_name),
        ).fetchone()
        if known:
            conn.execute(
                "UPDATE watch_hits SET last_hit_at = ?"
                " WHERE listing_id = ? AND watch_name = ?",
                (now, listing_id, watch_name),
            )
        else:
            conn.execute(
                "INSERT INTO watch_hits (listing_id, watch_name, first_hit_at, last_hit_at)"
                " VALUES (?, ?, ?, ?)",
                (listing_id, watch_name, now, now),
            )
            new_hits.append(listing_id)
    conn.commit()
    return new_hits


def clear_removed(conn: sqlite3.Connection, listing_ids: list[str]) -> int:
    """A search returned these cars, so they are listed: drop any gone mark.

    Posts get bumped and relisted, and a car we once saw 404 can come back. The
    recovered mark is cleared here rather than at the next detail capture, so it
    tracks what Craigslist says *now*.
    """
    if not listing_ids:
        return 0
    marks = ",".join("?" * len(listing_ids))
    cursor = conn.execute(
        f"UPDATE listings SET removed_at = NULL"  # noqa: S608 - placeholders only
        f" WHERE removed_at IS NOT NULL AND listing_id IN ({marks})",
        listing_ids,
    )
    conn.commit()
    return cursor.rowcount



def count_for_watch(conn: sqlite3.Connection, watch_name: str) -> int:
    return conn.execute(
        "SELECT COUNT(*) FROM watch_hits WHERE watch_name = ?", (watch_name,)
    ).fetchone()[0]


def record_watch_version(
    conn: sqlite3.Connection,
    watch_name: str,
    url: str,
    keywords: str | None,
    max_price: int | None,
    max_miles: int | None,
    reason: str,
    now: str | None = None,
) -> None:
    """Append one row to `watch_history`: what this watch asked for, and when.

    Nothing in the store ever updates or deletes history rows - a keyword edit
    overwrites `watches.url`, so without this the previous query is gone for
    good and old hits can no longer be attributed to the search that found
    them. `reason` is created / limits / keywords / renamed.
    """
    conn.execute(
        "INSERT INTO watch_history"
        " (watch_name, url, keywords, max_price, max_miles, reason, changed_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?)",
        (watch_name, url, keywords, max_price, max_miles, reason, now or utcnow_iso()),
    )
    conn.commit()


def watch_versions(conn: sqlite3.Connection, watch_name: str) -> list[dict]:
    """This watch's changes, oldest first - the analysis trail for one search."""
    return [
        dict(row)
        for row in conn.execute(
            "SELECT watch_name, url, keywords, max_price, max_miles, reason, changed_at"
            " FROM watch_history WHERE watch_name = ? ORDER BY id",
            (watch_name,),
        )
    ]


def set_listing_status(conn: sqlite3.Connection, listing_id: str, status: str) -> None:
    if status not in TRIAGE_STATUSES:
        raise ValueError(f"unknown triage status: {status!r}")
    conn.execute(
        "UPDATE listings SET status = ? WHERE listing_id = ?", (status, listing_id)
    )
    conn.commit()


def set_photo_url(conn: sqlite3.Connection, listing_id: str, photo_url: str) -> None:
    """First write wins, like detail_html: re-extraction never overwrites."""
    conn.execute(
        "UPDATE listings SET photo_url = ? WHERE listing_id = ? AND photo_url IS NULL",
        (photo_url, listing_id),
    )
    conn.commit()


def listings_missing_details(
    conn: sqlite3.Connection, limit: int | None = None
) -> list[dict]:
    """Rows a detail read would still teach something, newest first.

    The poll only enriches the rows it is about to alert on, so the rest of the
    pool entered the store with no odometer, no posted date and no attributes -
    which is why a card can only say `mi n/a`. Newest first because that is the
    order the owner browses in. The stored page is not selected: a caller asks
    for it per row with `get_detail_html`, so a sweep never loads the whole
    archive of pages into memory to re-parse one of them.
    """
    rows = conn.execute(
        "SELECT listing_id, url, posted_at, miles, attrs FROM listings"
        " WHERE removed_at IS NULL"
        " AND (posted_at IS NULL OR miles IS NULL OR attrs IS NULL)"
        " ORDER BY last_seen DESC"
        + (f" LIMIT {int(limit)}" if limit else "")
    ).fetchall()
    return [dict(row) for row in rows]


def update_detail(
    conn: sqlite3.Connection,
    listing_id: str,
    info: DetailInfo,
    *,
    photo_url: str | None = None,
    html: str | None = None,
) -> None:
    """Persist everything one detail fetch revealed - the capture contract.

    Before this, a detail page cost a request and yielded only miles. Now the
    odometer, seller type, title status, both dates, every structured attribute
    and a gzipped copy of the page land in the row, so analysis and future
    parser improvements have material to work with.

    Nullable facts are COALESCEd, so a thinner page never erases a fuller one.
    The gzipped page is first-write-wins (the v1 `detail_html` rule): a later
    price edit must not destroy the evidence a re-parse would need.
    """
    attrs_json = json.dumps(info.attrs, sort_keys=True) if info.attrs else None
    detail_gz = gzip.compress(html.encode("utf-8"), compresslevel=6) if html else None
    conn.execute(
        """
        UPDATE listings SET
            miles        = COALESCE(?, miles),
            seller_type  = COALESCE(?, seller_type),
            title_status = COALESCE(?, title_status),
            posted_at    = COALESCE(?, posted_at),
            updated_at   = COALESCE(?, updated_at),
            attrs        = COALESCE(?, attrs),
            detail_gz    = COALESCE(detail_gz, ?),
            photo_url    = COALESCE(photo_url, ?)
        WHERE listing_id = ?
        """,
        (
            info.miles,
            info.seller_type,
            info.title_status,
            info.posted_at,
            info.updated_at,
            attrs_json,
            detail_gz,
            photo_url,
            listing_id,
        ),
    )
    conn.commit()


def get_detail_html(conn: sqlite3.Connection, listing_id: str) -> str | None:
    """The stored detail page for one listing, if we ever captured it.

    Lets a better parser (or an on-demand page render) re-read evidence we
    already paid for instead of asking Craigslist for it twice.
    """
    row = conn.execute(
        "SELECT detail_gz, detail_html FROM listings WHERE listing_id = ?",
        (listing_id,),
    ).fetchone()
    if row is None:
        return None
    if row["detail_gz"]:
        try:
            return gzip.decompress(row["detail_gz"]).decode("utf-8", "replace")
        except (OSError, EOFError):
            return None
    return row["detail_html"]


def get_listing(conn: sqlite3.Connection, listing_id: str) -> dict | None:
    row = conn.execute(
        "SELECT listing_id, title, price, miles, location, url, year, seller_type,"
        " posted_at, updated_at, status, photo_url, first_seen, title_status, attrs,"
        " removed_at"
        " FROM listings WHERE listing_id = ?",
        (listing_id,),
    ).fetchone()
    if row is None:
        return None
    return dict(row)


def mark_removed(
    conn: sqlite3.Connection, listing_id: str, when: str | None = None
) -> bool:
    """Flag a car as no longer listed; True only the first time.

    Only ever written from a 404/410 on the listing's own URL: a car missing
    from a results page proves nothing (it can leave the search window without
    leaving Craigslist), so absence alone never sets this.
    """
    cursor = conn.execute(
        "UPDATE listings SET removed_at = ?"
        " WHERE listing_id = ? AND removed_at IS NULL",
        (when or utcnow_iso(), listing_id),
    )
    conn.commit()
    return cursor.rowcount == 1


def shortlist_stale(
    conn: sqlite3.Connection,
    now: datetime | None = None,
    older_than_hours: float = 3.0,
    recheck_hours: float = 6.0,
) -> list[dict]:
    """Shortlisted cars that stopped appearing, due one verification fetch.

    Scoped to the shortlist on purpose: those are the cars the owner triaged,
    so a dead post among them is worth a message. The other 800 rows are noise
    and cost requests for nothing.

    `recheck_hours` throttles the confirmation itself - a car that is still
    live but outside every search window would otherwise be fetched on every
    single poll.
    """
    now = now or datetime.now(timezone.utc)
    cutoff = (now - timedelta(hours=older_than_hours)).isoformat(timespec="seconds")
    checked_cutoff = (now - timedelta(hours=recheck_hours)).isoformat(timespec="seconds")
    rows = conn.execute(
        "SELECT listing_id, title, price, url, last_seen FROM listings"
        " WHERE status = ? AND removed_at IS NULL AND last_seen < ?"
        " ORDER BY last_seen",
        (STATUS_SHORTLISTED, cutoff),
    ).fetchall()
    due = []
    for row in rows:
        checked = get_meta(conn, f"gone:checked:{row['listing_id']}")
        if checked is not None and checked > checked_cutoff:
            continue
        due.append(dict(row))
    return due


def note_gone_checked(
    conn: sqlite3.Connection, listing_id: str, when: str | None = None
) -> None:
    """Remember when the shortlist last asked Craigslist about this car."""
    set_meta(conn, f"gone:checked:{listing_id}", when or utcnow_iso())


def prev_prices(conn: sqlite3.Connection, listing_ids: list[str]) -> dict[str, int]:
    """`prev_price` for a whole screen of cars, in one query.

    A car list draws eight cards at once; asking `prev_price` eight times is
    eight round trips for a badge. Same rule as the single-row helper - the
    most recent snapshot that differs from the current price - and no entry
    at all when the price never moved, so a caller can read a missing key as
    "no drop" rather than as "not looked up".
    """
    if not listing_ids:
        return {}
    marks = ",".join("?" * len(listing_ids))
    rows = conn.execute(
        f"SELECT s.listing_id, s.price, l.price AS cur_price"  # noqa: S608
        f" FROM listing_snapshots s JOIN listings l ON l.listing_id = s.listing_id"
        f" WHERE s.listing_id IN ({marks})"
        f" ORDER BY s.seen_at DESC, s.rowid DESC",
        listing_ids,
    ).fetchall()
    previous: dict[str, int] = {}
    for row in rows:
        if row["listing_id"] in previous:
            continue  # an older snapshot never beats a newer one
        if row["price"] is not None and row["price"] != row["cur_price"]:
            previous[row["listing_id"]] = row["price"]
    return previous


def prev_price(conn: sqlite3.Connection, listing_id: str) -> int | None:
    """The most recent recorded price that differs from the current one.

    Snapshots store every actual change; the latest row equals the current
    price, so the drop badge is this value minus the current price. None
    when the car never changed price (no drop, no badge).
    """
    current = conn.execute(
        "SELECT price FROM listings WHERE listing_id = ?", (listing_id,)
    ).fetchone()
    if current is None or current["price"] is None:
        return None
    rows = conn.execute(
        "SELECT price FROM listing_snapshots WHERE listing_id = ?"
        " ORDER BY seen_at DESC, rowid DESC",
        (listing_id,),
    ).fetchall()
    for row in rows:
        if row["price"] is not None and row["price"] != current["price"]:
            return row["price"]
    return None