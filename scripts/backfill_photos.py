#!/usr/bin/env python3
"""Fill `photo_url` from detail pages already stored in the database.

No network: every row with a `detail_gz` carries the page it was built from, so
the photo can be re-derived offline. This exists because photo capture landed
after most of the pool did - on the live database 430 rows had a stored page
and only 18 had a photo, while re-extracting those same pages found one on
405 of them. Nothing was wrong with the extractor; those rows were simply
written by a version that did not look for a photo.

Idempotent by construction: only rows with no photo are considered, and
`store.set_photo_url` is first-write-wins, so a re-run is a no-op.

Run from the project root (the image ships `src/`, not `scripts/`, so the
script travels over stdin):

    docker exec -i mcraigs python - --dry-run < scripts/backfill_photos.py
    docker exec -i mcraigs python - < scripts/backfill_photos.py

Or with a local virtualenv:

    .venv/bin/python scripts/backfill_photos.py [--db data/cars.db] [--limit N]
"""

from __future__ import annotations

import argparse
import gzip
import sqlite3
import sys
from pathlib import Path

from mcraigs.v2 import scraper, store


def backfill(db_path: str, limit: int | None, dry_run: bool) -> tuple[int, int]:
    """Return (rows scanned, photos derived) for rows that had none."""
    conn = store.connect(db_path)
    rows = conn.execute(
        "SELECT listing_id, detail_gz FROM listings"
        " WHERE photo_url IS NULL AND detail_gz IS NOT NULL"
        " ORDER BY last_seen DESC"
        + (f" LIMIT {int(limit)}" if limit else "")
    ).fetchall()

    found = 0
    for listing_id, blob in rows:
        try:
            html = gzip.decompress(blob).decode("utf-8", "replace")
        except (OSError, EOFError, TypeError):
            continue  # a corrupt blob is not a reason to stop the sweep
        photo = scraper.extract_photo_url(html)
        if photo is None:
            continue
        found += 1
        if not dry_run:
            store.set_photo_url(conn, listing_id, photo)
    return len(rows), found


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--db", default="data/cars.db", help="path to cars.db")
    parser.add_argument("--limit", type=int, default=None, help="stop after N rows")
    parser.add_argument("--dry-run", action="store_true", help="count only")
    args = parser.parse_args(argv)

    if not Path(args.db).exists():
        print(f"no database at {args.db}", file=sys.stderr)
        return 1
    scanned, found = backfill(args.db, args.limit, args.dry_run)
    verb = "would derive" if args.dry_run else "derived"
    print(f"scanned {scanned} rows without a photo -> {verb} {found}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
