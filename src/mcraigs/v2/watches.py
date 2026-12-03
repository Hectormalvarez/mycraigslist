"""v2 watches: runtime truth for what is being watched (ADR-008).

The watches table decides what polls; the TOML file is infrastructure
secrets only. Bootstrap seeding (from v1's settings) happens once, on an
empty table, and never resurrects a dropped watch.
"""

from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass

from mcraigs.v2 import store, urlseed

# The cap is about honesty, not politeness: past a handful of searches the
# cadence stretches (scraper.poll_interval_minutes) and every search gets
# slower, which the dashboard says out loud. Twelve at 07:00-21:00 is one
# list page every ~7 minutes in total.
MAX_WATCHES = 12
# Every button encodes the name (st:/wk:/mk:); 32 chars keeps the longest
# payload - st:<name>:<price>:<miles>:p:c - inside Telegram's 64-byte cap.
MAX_NAME_CHARS = 32
WATCH_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")


@dataclass(frozen=True)
class Watch:
    name: str
    url: str
    max_price: int | None
    max_miles: int | None
    paused: bool = False
    created_at: str = ""
    last_polled_at: str | None = None


def _row_to_watch(row: sqlite3.Row) -> Watch:
    return Watch(
        name=row["name"],
        url=row["url"],
        max_price=row["max_price"],
        max_miles=row["max_miles"],
        paused=bool(row["paused"]),
        created_at=row["created_at"],
        last_polled_at=row["last_polled_at"],
    )


def validate_name(name: str) -> str:
    """Normalize + validate a slug; raise ValueError with the reason."""
    name = name.strip().lower().replace(" ", "-")
    if not WATCH_NAME_RE.match(name):
        raise ValueError(f"name {name!r} must be lowercase letters, digits, dashes")
    if len(name) > MAX_NAME_CHARS:
        raise ValueError(
            f"name {name!r} is too long (max {MAX_NAME_CHARS} chars)"
        )
    return name


def list_watches(conn: sqlite3.Connection) -> list[Watch]:
    rows = conn.execute("SELECT * FROM watches ORDER BY created_at, name").fetchall()
    return [_row_to_watch(row) for row in rows]


def get_watch(conn: sqlite3.Connection, name: str) -> Watch | None:
    row = conn.execute("SELECT * FROM watches WHERE name = ?", (name,)).fetchone()
    return _row_to_watch(row) if row else None


def count_watches(conn: sqlite3.Connection) -> int:
    return conn.execute("SELECT COUNT(*) FROM watches").fetchone()[0]


def _record_version(
    conn: sqlite3.Connection,
    name: str,
    url: str,
    max_price: int | None,
    max_miles: int | None,
    reason: str,
) -> None:
    """Append the version now live for `name` to the watch's history trail."""
    store.record_watch_version(
        conn,
        name,
        url,
        urlseed.keywords_from_url(url),
        max_price,
        max_miles,
        reason,
    )


def upsert_watch(
    conn: sqlite3.Connection,
    name: str,
    url: str,
    max_price: int | None,
    max_miles: int | None,
) -> bool:
    """Create or re-point a watch. True when it was created fresh."""
    name = validate_name(name)
    previous = get_watch(conn, name)
    created = previous is None
    if created and count_watches(conn) >= MAX_WATCHES:
        raise ValueError(
            f"watch cap reached ({MAX_WATCHES}) - drop one first"
        )
    now = store.utcnow_iso()
    conn.execute(
        "INSERT INTO watches (name, url, max_price, max_miles, created_at)"
        " VALUES (?, ?, ?, ?, ?)"
        " ON CONFLICT(name) DO UPDATE SET"
        "  url = excluded.url, max_price = excluded.max_price,"
        "  max_miles = excluded.max_miles",
        (name, url, max_price, max_miles, now),
    )
    conn.commit()
    if created:
        _record_version(conn, name, url, max_price, max_miles, "created")
    elif (previous.url, previous.max_price, previous.max_miles) != (
        url,
        max_price,
        max_miles,
    ):
        # Re-tapping the same limits must not spam the trail: only a real
        # change is recorded, and a changed query is what makes it "keywords".
        changed_query = urlseed.keywords_from_url(previous.url) != urlseed.keywords_from_url(url)
        changed_listing_by = urlseed.purveyor_from_url(
            previous.url
        ) != urlseed.purveyor_from_url(url)
        reason = (
            "keywords"
            if changed_query
            else "purveyor" if changed_listing_by else "limits"
        )
        _record_version(conn, name, url, max_price, max_miles, reason)
    return created


def set_budgets(
    conn: sqlite3.Connection, name: str, max_price: int | None, max_miles: int | None
) -> None:
    """Store new limits; a real change joins the watch's history trail."""
    watch = get_watch(conn, name)
    conn.execute(
        "UPDATE watches SET max_price = ?, max_miles = ? WHERE name = ?",
        (max_price, max_miles, name),
    )
    conn.commit()
    if watch is not None and (watch.max_price, watch.max_miles) != (max_price, max_miles):
        _record_version(conn, name, watch.url, max_price, max_miles, "limits")


def adopt_existing_history(conn: sqlite3.Connection) -> int:
    """Give watches that predate the trail a starting row, once each.

    A watch created before `watch_history` existed has no record of what it
    first asked for, which would read later as if its query never changed.
    `created_at` is the honest timestamp: that is when this search began.
    """
    written = 0
    for watch in list_watches(conn):
        if store.watch_versions(conn, watch.name):
            continue
        store.record_watch_version(
            conn,
            watch.name,
            watch.url,
            urlseed.keywords_from_url(watch.url),
            watch.max_price,
            watch.max_miles,
            "adopted",
            watch.created_at or None,
        )
        written += 1
    return written


def set_paused(conn: sqlite3.Connection, name: str, paused: bool) -> None:
    conn.execute(
        "UPDATE watches SET paused = ? WHERE name = ?", (int(paused), name)
    )
    conn.commit()


def rename_watch(conn: sqlite3.Connection, old: str, new: str) -> bool:
    """Rename in place; watch_hits follow the new name. False if target exists."""
    new = validate_name(new)
    if old == new:
        return True
    if get_watch(conn, new) is not None:
        return False
    conn.execute("UPDATE watches SET name = ? WHERE name = ?", (new, old))
    conn.execute(
        "UPDATE watch_hits SET watch_name = ? WHERE watch_name = ?", (new, old)
    )
    conn.execute(
        "UPDATE watch_history SET watch_name = ? WHERE watch_name = ?", (new, old)
    )
    conn.commit()
    current = get_watch(conn, new)
    if current is not None:
        _record_version(
            conn, new, current.url, current.max_price, current.max_miles, "renamed"
        )
    return True


def delete_watch(conn: sqlite3.Connection, name: str) -> bool:
    """Drop the watch; its hits, listings and history all stay.

    Deleting the hits would destroy the only record of what that search found -
    the owner's rule is that scraped data is never thrown away. Orphaned hits
    are inert: nothing queries a name with no `watches` row, and re-creating
    the name starts a fresh pool because `created` bounds it.
    """
    cursor = conn.execute("DELETE FROM watches WHERE name = ?", (name,))
    conn.commit()
    return cursor.rowcount == 1


def touch_polled(conn: sqlite3.Connection, name: str) -> None:
    conn.execute(
        "UPDATE watches SET last_polled_at = ? WHERE name = ?",
        (store.utcnow_iso(), name),
    )
    conn.commit()


def bootstrap_watches(conn: sqlite3.Connection, seed: Watch) -> bool:
    """Seed the first watch exactly once, ever, and backfill its hits.

    The v1->v2 migration entry point: the seeded watch claims the existing
    pool via watch_hits so `/watches` counts start honest. Gated by the
    `bootstrap_done` meta flag, not just the table being empty - deleting
    every watch must not make the next reboot resurrect the seed.
    """
    if store.get_meta(conn, "bootstrap_done") == "1":
        return False
    if count_watches(conn) > 0:
        store.set_meta(conn, "bootstrap_done", "1")  # managed elsewhere: never seed
        return False
    fresh = upsert_watch(conn, seed.name, seed.url, seed.max_price, seed.max_miles)
    sub = store.utcnow_iso()
    listing_ids = [
        row[0] for row in conn.execute("SELECT listing_id FROM listings")
    ]
    store.record_watch_hits(conn, listing_ids, seed.name, now=sub)
    store.set_meta(conn, "bootstrap_done", "1")
    return fresh


def record_health(
    conn: sqlite3.Connection,
    watch_name: str,
    ok: bool,
    result_count: int,
    note: str | None = None,
) -> None:
    conn.execute(
        "INSERT INTO poll_health (watch_name, ts, ok, result_count, note)"
        " VALUES (?, ?, ?, ?, ?)",
        (watch_name, store.utcnow_iso(), int(ok), result_count, note),
    )
    conn.commit()


def prune_health(conn: sqlite3.Connection, keep_days: int = 14) -> int:
    cursor = conn.execute(
        "DELETE FROM poll_health WHERE ts < datetime('now', ?)",
        (f'-{keep_days} days',),
    )
    conn.commit()
    return cursor.rowcount


CANARY_WINDOW_HOURS = 24
CANARY_ROWS = 30


def should_fire_zero_canary(
    conn: sqlite3.Connection, watch_name: str, result_count: int
) -> bool:
    """A watch that normally returns results suddenly hitting 0 fires once.

    True when this poll returned 0, recent polls (same watch, last 24h) saw
    results, and no canary has fired inside that window. The caller records
    the firing via `record_health(..., note="zero-result canary")` so the
    history self-documents and the once-only rule needs no extra state.
    """
    if result_count != 0:
        return False
    recent = conn.execute(
        "SELECT result_count, note FROM poll_health WHERE watch_name = ?"
        " AND ts >= datetime('now', ?) ORDER BY id DESC LIMIT ?",
        (watch_name, f'-{CANARY_WINDOW_HOURS} hours', CANARY_ROWS),
    ).fetchall()
    if any(row["note"] == "zero-result canary" for row in recent):
        return False
    return any(row["result_count"] > 0 for row in recent)

