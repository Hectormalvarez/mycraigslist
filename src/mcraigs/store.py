"""SQLite store: WAL mode, raw JSON kept forever (ADR-001), dedupe via first_seen."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path

from mcraigs.parser import ListingRow

SCHEMA = """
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
    raw_json    TEXT NOT NULL,
    search_name TEXT
);

CREATE TABLE IF NOT EXISTS listing_snapshots (
    listing_id TEXT NOT NULL,
    seen_at    TEXT NOT NULL,
    price      INTEGER
);
CREATE INDEX IF NOT EXISTS idx_snapshots_listing
    ON listing_snapshots (listing_id, seen_at);

CREATE TABLE IF NOT EXISTS polls (
    poll_id      INTEGER PRIMARY KEY AUTOINCREMENT,
    ts           TEXT NOT NULL,
    search_url   TEXT NOT NULL,
    http_status  INTEGER,
    result_count INTEGER NOT NULL,
    parsed_count INTEGER NOT NULL DEFAULT 0,
    content_hash TEXT,
    changed      INTEGER NOT NULL DEFAULT 0,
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

CREATE TABLE IF NOT EXISTS digest_items (
    listing_id TEXT NOT NULL,
    day        TEXT NOT NULL,
    score      INTEGER,
    payload    TEXT NOT NULL,
    sent_at    TEXT,
    PRIMARY KEY (listing_id, day)
);

CREATE TABLE IF NOT EXISTS tg_state (
    key   TEXT PRIMARY KEY,
    value TEXT
);
"""

_ALERT_MAX_ATTEMPTS = 10


def utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _ensure_column(
    conn: sqlite3.Connection, table: str, column: str, decl: str
) -> None:
    """Add one column to an existing table if it is missing (US-004 migration).

    CREATE TABLE IF NOT EXISTS cannot widen a table that already exists, so
    re-opening a pre-US-004 database needs explicit, idempotent ALTERs.
    """
    existing = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
    if column not in existing:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")


def connect(db_path: str | Path) -> sqlite3.Connection:
    """Open (creating if needed) the store in WAL mode."""
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    conn.executescript(SCHEMA)
    _ensure_column(conn, "listings", "posted_at", "TEXT")
    _ensure_column(conn, "listings", "updated_at", "TEXT")
    _ensure_column(conn, "listings", "detail_html", "TEXT")
    _ensure_column(conn, "listings", "search_name", "TEXT")
    return conn


def upsert_listings(
    conn: sqlite3.Connection,
    rows: list[ListingRow],
    now: str | None = None,
    search_name: str | None = None,
) -> list[ListingRow]:
    """Insert or refresh rows; return the ones seen for the first time.

    `search_name` is first-claim (US-006): the first search that sees a
    posting owns it forever; later searches only refresh `last_seen`.
    """
    now = now or utcnow_iso()
    existing = {lid for (lid,) in conn.execute("SELECT listing_id FROM listings")}
    fresh = [row for row in rows if row.listing_id not in existing]

    for row in rows:
        conn.execute(
            """
            INSERT INTO listings
                (listing_id, first_seen, last_seen, title, price, miles,
                 location, url, year, raw_json, search_name)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(listing_id) DO UPDATE SET
                last_seen = excluded.last_seen,
                title = excluded.title,
                price = excluded.price,
                miles = COALESCE(excluded.miles, listings.miles),
                location = excluded.location,
                raw_json = excluded.raw_json,
                search_name = COALESCE(listings.search_name, excluded.search_name)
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
                json.dumps(asdict(row), sort_keys=True),
                search_name,
            ),
        )
        _snapshot_if_price_changed(conn, row, now)
    conn.commit()
    return fresh


def _snapshot_if_price_changed(
    conn: sqlite3.Connection, row: ListingRow, now: str
) -> None:
    """Price history only records actual changes, never noise."""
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


def store_detail_html(conn: sqlite3.Connection, listing_id: str, html: str) -> bool:
    """Persist the detail page payload once; first write wins (ADR-001).

    Each listing's detail page is fetched exactly once, and this payload is
    the only durable record of it - future parser improvements (structured
    makemodel, body text) re-extract from here instead of re-fetching.
    """
    cursor = conn.execute(
        "UPDATE listings SET detail_html = ?"
        " WHERE listing_id = ? AND detail_html IS NULL",
        (html, listing_id),
    )
    conn.commit()
    return cursor.rowcount == 1


def update_listing(
    conn: sqlite3.Connection, listing_id: str, **fields: object
) -> None:
    """Patch allowed columns on one listing (e.g. miles from a detail page)."""
    allowed = {"miles", "price", "title", "seller_type", "removed_at",
               "posted_at", "updated_at"}
    unknown = set(fields) - allowed
    if unknown:
        raise ValueError(f"cannot update columns: {sorted(unknown)}")
    assignments = ", ".join(f"{name} = ?" for name in fields)
    conn.execute(
        f"UPDATE listings SET {assignments} WHERE listing_id = ?",
        (*fields.values(), listing_id),
    )
    conn.commit()


def get_listing(conn: sqlite3.Connection, listing_id: str) -> dict | None:
    row = conn.execute(
        "SELECT listing_id, title, price, miles, location, url, year, seller_type,"
        " search_name"
        " FROM listings WHERE listing_id = ?",
        (listing_id,),
    ).fetchone()
    if row is None:
        return None
    keys = (
        "listing_id",
        "title",
        "price",
        "miles",
        "location",
        "url",
        "year",
        "seller_type",
        "search_name",
    )
    return dict(zip(keys, row))


def record_poll(
    conn: sqlite3.Connection,
    search_url: str,
    *,
    http_status: int | None,
    result_count: int,
    parsed_count: int,
    content_hash: str | None,
    changed: bool,
    note: str | None = None,
) -> None:
    conn.execute(
        "INSERT INTO polls"
        " (ts, search_url, http_status, result_count, parsed_count,"
        "  content_hash, changed, note)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            utcnow_iso(),
            search_url,
            http_status,
            result_count,
            parsed_count,
            content_hash,
            int(changed),
            note,
        ),
    )
    conn.commit()


def queue_alert(
    conn: sqlite3.Connection, listing_id: str, channel: str, payload: str
) -> bool:
    """Queue one alert; False when this listing already alerted on this channel."""
    cursor = conn.execute(
        "INSERT OR IGNORE INTO alerts (listing_id, channel, status, payload)"
        " VALUES (?, ?, 'pending', ?)",
        (listing_id, channel, payload),
    )
    conn.commit()
    return cursor.rowcount == 1


def pending_alerts(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT listing_id, channel, payload, attempts FROM alerts"
        " WHERE status = 'pending' ORDER BY rowid"
    ).fetchall()


def bump_alert_attempt(conn: sqlite3.Connection, listing_id: str, channel: str) -> None:
    conn.execute(
        "UPDATE alerts SET attempts = attempts + 1 WHERE listing_id = ? AND channel = ?",
        (listing_id, channel),
    )
    conn.commit()


def mark_alert_sent(
    conn: sqlite3.Connection, listing_id: str, channel: str, sent_at: str | None = None
) -> None:
    conn.execute(
        "UPDATE alerts SET status = 'sent', sent_at = ?"
        " WHERE listing_id = ? AND channel = ?",
        (sent_at or utcnow_iso(), listing_id, channel),
    )
    conn.commit()


def alert_gave_up(conn: sqlite3.Connection, listing_id: str, channel: str) -> bool:
    """True when retries are exhausted (pending-forever would spam retries)."""
    (attempts,) = conn.execute(
        "SELECT attempts FROM alerts WHERE listing_id = ? AND channel = ?",
        (listing_id, channel),
    ).fetchone()
    return attempts >= _ALERT_MAX_ATTEMPTS


def queue_digest(
    conn: sqlite3.Connection,
    listing_id: str,
    score_value: int | None,
    payload: str,
    day: str | None = None,
) -> bool:
    """File one listing into today's digest; False when already filed today."""
    day = day or utcnow_iso()[:10]
    cursor = conn.execute(
        "INSERT OR IGNORE INTO digest_items (listing_id, day, score, payload)"
        " VALUES (?, ?, ?, ?)",
        (listing_id, day, score_value, payload),
    )
    conn.commit()
    return cursor.rowcount == 1


def pending_digest(conn: sqlite3.Connection, day: str | None = None) -> list[sqlite3.Row]:
    """Today's undelivered digest items, best score first."""
    day = day or utcnow_iso()[:10]
    return conn.execute(
        "SELECT listing_id, day, score, payload FROM digest_items"
        " WHERE day = ? AND sent_at IS NULL ORDER BY score DESC, rowid",
        (day,),
    ).fetchall()


def mark_digest_sent(
    conn: sqlite3.Connection,
    listing_id: str,
    day: str,
    sent_at: str | None = None,
) -> None:
    conn.execute(
        "UPDATE digest_items SET sent_at = ? WHERE listing_id = ? AND day = ?",
        (sent_at or utcnow_iso(), listing_id, day),
    )
    conn.commit()


def get_state(conn: sqlite3.Connection, key: str) -> str | None:
    """Read one value from tg_state (e.g. the Telegram updates offset)."""
    (value,) = conn.execute(
        "SELECT value FROM tg_state WHERE key = ?", (key,)
    ).fetchone() or (None,)
    return value


def set_state(conn: sqlite3.Connection, key: str, value: str) -> None:
    """Upsert one tg_state value; survives restarts (ADR-003)."""
    conn.execute(
        "INSERT INTO tg_state (key, value) VALUES (?, ?)"
        " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, value),
    )
    conn.commit()
