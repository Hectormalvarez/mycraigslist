#!/usr/bin/env python3
"""Fill the facts the poll never read: odometer, dates, attributes, per listing.

The poll only fetches detail pages for the cars it is about to alert on
(`MAX_DETAIL_FETCHES` per cycle), so most of the pool entered the store bare -
265 of 452 in-budget rows on the live box - and every card for them can only
say `mi n/a`. This sweep closes that gap: one request per bare row at 0.3/s
(3.3 s apart, gentler than any poll cycle), newest first because that is the
order the owner browses in.

Two rules make it cheap and safe to interrupt and re-run:

* a row that already has a stored page (`detail_gz`) is re-parsed offline, so
  the archive the bot already paid for costs nothing the second time;
* `store.update_detail` COALESCEs every nullable fact and keeps the first page
  ever seen, so a thinner page never erases a fuller one and a re-run is a
  no-op on rows that are now complete.

A car whose page answers 404/410 is skipped and nothing is written: absence is
not evidence, and marking a listing gone is the shortlist's decision, not a
backfill's.

Run from the project root (the image ships `src/`, not `scripts/`, so the
script travels over stdin):

    docker exec -i mcraigs python - --dry-run < scripts/backfill_details.py
    docker exec -i mcraigs python - --limit 50 < scripts/backfill_details.py

Or with a local virtualenv:

    .venv/bin/python scripts/backfill_details.py [--db data/cars.db] [--limit N]
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

from mcraigs.v2 import scraper, store

RATE = 0.3  # requests per second; one row every ~3.3 s
PROGRESS_EVERY = 25  # rows between progress lines, so a long sweep shows life


async def stored_or_fetched(row: dict, conn, client, fetch) -> scraper.DetailResult | None:
    """One row's facts: re-parse the page we hold, else read the page we don't."""
    html = store.get_detail_html(conn, row["listing_id"])
    if html:
        return scraper.DetailResult(
            listing_id=row["listing_id"],
            info=scraper.parse_detail_page(html),
            photo_url=scraper.extract_photo_url(html),
            html="",  # already stored: never re-compress the same page
        )
    return await fetch(client, row["listing_id"], row["url"])


async def backfill(
    db_path: str,
    *,
    limit: int | None = None,
    dry_run: bool = False,
    rate: float = RATE,
    fetch=None,  # injectable: (client, listing_id, url) -> DetailResult | None
) -> tuple[int, int, int, int]:
    """Return (scanned, filled, requests, offline) for one sweep.

    `filled` counts rows this run gave new facts. A row that needed a request
    sleeps first, so the pause lands between two reads rather than after the
    last one; a row served from the stored page never touches the network.
    """
    conn = store.connect(db_path)
    rows = store.listings_missing_details(conn, limit)
    fetch = fetch or scraper.enrich_one
    scan_total, filled, requests, offline = len(rows), 0, 0, 0

    async with scraper.make_client(timeout=20.0) as client:
        for number, row in enumerate(rows, start=1):
            had_page = store.get_detail_html(conn, row["listing_id"]) is not None
            if not had_page and requests:
                await asyncio.sleep(1.0 / rate)  # politeness: between reads only
            if not had_page:
                requests += 1
            else:
                offline += 1
            try:
                result = await stored_or_fetched(row, conn, client, fetch)
            except scraper.FetchError:
                continue  # one unreadable page never ends the sweep
            if result is None:
                continue  # 404 / timeout: the row keeps its unknowns
            filled += 1
            if not dry_run:
                store.update_detail(
                    conn,
                    row["listing_id"],
                    result.info,
                    photo_url=result.photo_url,
                    html=result.html or None,
                )
            if number % PROGRESS_EVERY == 0:
                print(f"  {number}/{scan_total} rows scanned, {filled} filled")
    return scan_total, filled, requests, offline


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--db", default="data/cars.db", help="path to cars.db")
    parser.add_argument("--limit", type=int, default=None, help="stop after N rows")
    parser.add_argument("--rate", type=float, default=RATE, help="requests per second")
    parser.add_argument("--dry-run", action="store_true", help="read, count, write nothing")
    args = parser.parse_args(argv)

    if not Path(args.db).exists():
        print(f"no database at {args.db}", file=sys.stderr)
        return 1
    scanned, filled, requests, offline = asyncio.run(
        backfill(args.db, limit=args.limit, dry_run=args.dry_run, rate=args.rate)
    )
    verb = "would fill" if args.dry_run else "filled"
    print(
        f"scanned {scanned} incomplete rows -> {verb} {filled}"
        f" ({requests} requests, {offline} from stored pages)"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
