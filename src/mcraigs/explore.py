"""On-demand exploration: answer owner questions from the local store only.

Pure query-and-format functions (ADR-003): every answer is a SQLite read,
never a Craigslist fetch. Questions the data cannot answer yet get a
plain-language "not enough data yet" reply instead of an error (US-003 AC6).
"""

from __future__ import annotations

import re
import sqlite3
import statistics
from datetime import datetime, timedelta, timezone

from mcraigs import filter as filt

EMPTY_REPLY = "not enough data yet - ask again once a few polls have run."
MAX_ROWS = 10  # chat-length cap for every ranked list

_TOKEN_RE = re.compile(r"[a-z0-9]+")
_YEAR_LIKE = re.compile(r"^(19[5-9]\d|20[0-3]\d)$")


def _model_of(title: str, year: int | None) -> str | None:
    """Best-effort model token from a title, read after the parsed year.

    '2015 Honda Civic LX' -> 'civic'; 'Honda Civic 2015' -> 'civic';
    '2015 Civic' -> 'civic'. Titles vary wildly - the clustering below
    exists exactly because they do (ADR-003).
    """
    tokens = _TOKEN_RE.findall(title.lower())
    if not tokens:
        return None
    if year is None or str(year) not in tokens:
        first = tokens[0]
        if _YEAR_LIKE.match(first):
            return tokens[1] if len(tokens) > 1 else None
        return first
    index = tokens.index(str(year))
    after = tokens[index + 1 :]
    before = tokens[:index]
    if len(after) >= 2:
        return after[1]
    if after:
        return after[0]
    return before[-1] if before else None


def _within_one(a: str, b: str) -> bool:
    """True when a and b differ by at most one edit (ADR-003 cap)."""
    if a == b:
        return True
    if abs(len(a) - len(b)) > 1:
        return False
    if len(a) == len(b):
        return sum(x != y for x, y in zip(a, b)) <= 1
    if len(a) > len(b):
        a, b = b, a
    skips = 0
    i = j = 0
    while i < len(a) and j < len(b):
        if a[i] == b[j]:
            i += 1
            j += 1
            continue
        skips += 1
        if skips > 1:
            return False
        j += 1  # drop one character from the longer string
    return True


def group_models(names: list[str]) -> dict[str, str]:
    """Map each raw model spelling to its cluster label.

    Clusters merge at edit distance <= 1; the most common spelling in the
    pool becomes the label, so answers read the way the listings do.
    """
    counts: dict[str, int] = {}
    for name in names:
        counts[name] = counts.get(name, 0) + 1
    canonical: list[str] = []
    mapping: dict[str, str] = {}
    for name in sorted(counts, key=lambda n: (-counts[n], n)):
        for label in canonical:
            if _within_one(name, label):
                mapping[name] = label
                break
        else:
            canonical.append(name)
            mapping[name] = name
    return mapping


def _rows(
    conn: sqlite3.Connection, search_name: str | None = None
) -> list[sqlite3.Row]:
    query = (
        "SELECT listing_id, first_seen, title, price, miles, location, url, year"
        " FROM listings"
    )
    if search_name is not None:
        return conn.execute(query + " WHERE search_name = ?", (search_name,)).fetchall()
    return conn.execute(query).fetchall()


def stats_view(
    conn: sqlite3.Connection,
    max_price: int,
    max_miles: int,
    search_name: str | None = None,
) -> str:
    """Market snapshot: volume, typical prices per model, cheapest passing."""
    listings = _rows(conn, search_name)
    if not listings:
        return EMPTY_REPLY
    priced = [row["price"] for row in listings if row["price"] is not None]
    passing = [
        row
        for row in listings
        if filt.passes_price(row["price"], max_price)
        and filt.passes_miles(row["miles"], max_miles)
    ]
    mapping = group_models(
        [m for m in (_model_of(row["title"], row["year"]) for row in listings) if m]
    )
    by_model: dict[str, list[int]] = {}
    for row in listings:
        model = mapping.get(_model_of(row["title"], row["year"]))
        if model is not None and row["price"] is not None:
            by_model.setdefault(model, []).append(row["price"])

    lines = [
        f"\U0001f4ca {len(listings)} listings collected,"
        f" {len(passing)} pass your thresholds"
    ]
    if priced:
        lines.append(f"median price overall: ${statistics.median(priced):,.0f}")
    top_models = sorted(by_model.items(), key=lambda kv: (-len(kv[1]), kv[0]))[:5]
    for model, prices in top_models:
        lines.append(
            f"{model}: {len(prices)} listed, median ${statistics.median(prices):,.0f}"
        )
    cheapest = sorted(passing, key=lambda row: row["price"] or 0)[:3]
    for row in cheapest:
        miles = row["miles"]
        miles_str = f", {miles:,} mi" if miles is not None else ""
        lines.append(f"\U0001f4b0 ${row['price']:,}{miles_str} - {row['title'][:60]}")
    return "\n".join(lines)


def pricecuts_view(conn: sqlite3.Connection, search_name: str | None = None) -> str:
    """Listings whose asking price dropped since first seen, biggest cut first."""
    query = (
        "SELECT l.title, l.price AS current_price,"
        " (SELECT s.price FROM listing_snapshots s"
        "  WHERE s.listing_id = l.listing_id"
        "  ORDER BY s.seen_at ASC, s.rowid ASC LIMIT 1) AS first_price"
        " FROM listings l WHERE l.price IS NOT NULL"
    )
    params: tuple = ()
    if search_name is not None:
        query += " AND l.search_name = ?"
        params = (search_name,)
    rows = conn.execute(query, params).fetchall()
    if not rows:
        return EMPTY_REPLY
    cuts = []
    for row in rows:
        if row["first_price"] is None:
            continue
        cut = row["first_price"] - row["current_price"]
        if cut > 0:
            cuts.append((cut, row))
    if not cuts:
        return "no price cuts recorded yet - I'll keep watching."
    cuts.sort(key=lambda pair: -pair[0])
    lines = [f"\U0001f4c9 {len(cuts)} price cut(s), biggest first:"]
    for cut, row in cuts[:MAX_ROWS]:
        lines.append(
            f"-${cut:,}: ${row['first_price']:,} -> ${row['current_price']:,}"
            f" - {row['title'][:60]}"
        )
    return "\n".join(lines)


LIVENESS_WINDOW = timedelta(hours=24)  # seen within this = still listed (ADR-004)


def _parse_ts(value: str | None) -> datetime | None:
    """Parse a stored ISO timestamp; malformed data degrades to None."""
    if not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def stale_view(
    conn: sqlite3.Connection,
    now: datetime | None = None,
    search_name: str | None = None,
) -> str:
    """True days-on-market when known, watched days otherwise, liveness split.

    Age counts from the Craigslist posting date when we captured one
    ("on market"); listings from before US-004 fall back to first_seen
    ("watched") and say so. Listings not seen within LIVENESS_WINDOW move
    to their own section - worded "not seen", never "sold" (ADR-004).
    """
    query = (
        "SELECT first_seen, last_seen, title, price, posted_at, updated_at"
        " FROM listings WHERE removed_at IS NULL"
    )
    params: tuple = ()
    if search_name is not None:
        query += " AND search_name = ?"
        params = (search_name,)
    rows = conn.execute(query, params).fetchall()
    if not rows:
        return EMPTY_REPLY
    now = now or datetime.now(timezone.utc)

    def age_of(row: sqlite3.Row) -> tuple[int, str]:
        posted = _parse_ts(row["posted_at"])
        if posted is not None:
            return max(0, (now - posted).days), "on market"
        first = _parse_ts(row["first_seen"])
        days = max(0, (now - first).days) if first is not None else 0
        return days, "watched"

    live: list[sqlite3.Row] = []
    gone: list[sqlite3.Row] = []
    for row in rows:
        last = _parse_ts(row["last_seen"])
        (live if last is not None and now - last <= LIVENESS_WINDOW else gone).append(
            row
        )

    lines = []
    if live:
        live.sort(key=lambda r: age_of(r)[0], reverse=True)
        lines.append("\U0001f553 still listed, oldest first:")
        for row in live[:MAX_ROWS]:
            days, label = age_of(row)
            price_str = f" ${row['price']:,}" if row["price"] is not None else ""
            updated = _parse_ts(row["updated_at"])
            flag = f" (seller updated {updated:%Y-%m-%d})" if updated else ""
            lines.append(f"{days}d {label}{price_str} - {row['title'][:60]}{flag}")
    if gone:
        gone.sort(key=lambda r: _parse_ts(r["last_seen"]) or now, reverse=True)
        lines.append(f"\U0001f6d1 not seen recently ({len(gone)}):")
        for row in gone[:MAX_ROWS]:
            last = _parse_ts(row["last_seen"])
            days = max(0, (now - last).days) if last is not None else 0
            price_str = f" ${row['price']:,}" if row["price"] is not None else ""
            lines.append(f"not seen {days}d{price_str} - {row['title'][:60]}")
    return "\n".join(lines)
