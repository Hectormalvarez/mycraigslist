#!/usr/bin/env python3
"""One-time polite backfill of market-age facts (ADR-005 operator script).

Re-fetches detail pages for listings that lack a posting date, at a rate
researched from public Craigslist-scraping write-ups (Thunderbit 2026:
0.3-0.5 req/s with random 2-5s delays, under 1000 pages/day per IP;
ScrapingBee: 1-2 req/s "generally safe"). This script sits at the
conservative end of that band. The database is the state: reruns pick up
exactly the rows still missing a posting date, so it is fully resumable.

Run from the project root:
    .venv/bin/python scripts/backfill_market_age.py             # full run
    .venv/bin/python scripts/backfill_market_age.py --max 5     # smoke test
    .venv/bin/python scripts/backfill_market_age.py --dry-run   # count only
"""

from __future__ import annotations

import argparse
import random
import sys
import time

from mcraigs import poller, store
from mcraigs.parser import parse_detail_page

DEFAULT_DELAY = 2.5  # seconds between fetches (research band: 2-5s)
JITTER = 1.5  # + uniform jitter -> ~0.29-0.4 req/s sustained
STOP_ON_STATUSES = (403, 429)  # rate limiter tripped: back off immediately


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--delay",
        type=float,
        default=DEFAULT_DELAY,
        help="base seconds between fetches (default 2.5)",
    )
    parser.add_argument(
        "--max",
        type=int,
        default=None,
        help="stop after this many fetches (default: drain the backlog)",
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="count the backlog and exit"
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    conn = store.connect("data/cars.db")
    (remaining,) = conn.execute(
        "SELECT COUNT(*) FROM listings WHERE removed_at IS NULL"
        " AND (posted_at IS NULL OR (miles IS NULL AND seller_type IS NULL)"
        "      OR detail_html IS NULL)"
    ).fetchone()
    print(f"backlog: {remaining} listings without a posting date")
    if args.dry_run or remaining == 0:
        return 0

    rng = random.Random()
    filled = removed = fetched = 0
    started = time.monotonic()
    try:
        with poller.make_client() as client:
            while remaining and (args.max is None or fetched < args.max):
                rows = conn.execute(
                    "SELECT listing_id, url FROM listings"
                    " WHERE removed_at IS NULL"
                    " AND (posted_at IS NULL OR (miles IS NULL AND seller_type IS NULL)"
                    "      OR detail_html IS NULL)"
                    " ORDER BY first_seen LIMIT 25"
                ).fetchall()
                if not rows:
                    break
                for row in rows:
                    if args.max is not None and fetched >= args.max:
                        break
                    try:
                        result = poller.fetch(client, row["url"])
                        store.store_detail_html(conn, row["listing_id"], result.html)
                    except poller.FetchError as exc:
                        if exc.status in STOP_ON_STATUSES:
                            print(
                                f"STOP: {exc} - rate limiter tripped; rerun"
                                f" later. {remaining} remain."
                            )
                            return 1
                        if exc.status in poller.PERMANENT_ERRORS:
                            store.update_listing(
                                conn,
                                row["listing_id"],
                                removed_at=store.utcnow_iso(),
                            )
                            removed += 1
                            remaining -= 1
                            print(f"gone: {row['listing_id']} marked removed")
                            continue
                        print(f"skip: {row['listing_id']} ({exc})")
                        continue
                    info = parse_detail_page(result.html)
                    patch: dict[str, object] = {}
                    if info.posted_at is not None:
                        patch["posted_at"] = info.posted_at
                    if info.updated_at is not None:
                        patch["updated_at"] = info.updated_at
                    if info.miles is not None:
                        patch["miles"] = info.miles
                    if info.seller_type is not None:
                        patch["seller_type"] = info.seller_type
                    if patch:
                        store.update_listing(conn, row["listing_id"], **patch)
                        filled += 1
                    fetched += 1
                    remaining -= 1
                    if fetched % 25 == 0 or remaining == 0:
                        elapsed = (time.monotonic() - started) / 60
                        print(
                            f"progress: {fetched} fetched, {filled} dated,"
                            f" {removed} gone, {remaining} remain"
                            f" ({elapsed:.1f} min elapsed)"
                        )
                    time.sleep(args.delay + rng.uniform(0, JITTER))
    except KeyboardInterrupt:
        print(f"interrupted: {remaining} remain - rerun to resume")
        return 130
    minutes = (time.monotonic() - started) / 60
    print(f"done: {filled} dated, {removed} gone, {remaining} still missing"
          f" in {minutes:.1f} min")
    return 0


if __name__ == "__main__":
    sys.exit(main())
