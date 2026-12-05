"""The operator sweep that fills the facts a poll never read."""

import asyncio
import importlib.util
from pathlib import Path

from mcraigs.parser import ListingRow
from mcraigs.v2 import scraper, store

ROOT = Path(__file__).resolve().parents[1]
DETAIL_HTML = (ROOT / "tests" / "fixtures" / "detail_page.html").read_text()


def load_script():
    """Import scripts/backfill_details.py by path - it is not a package."""
    spec = importlib.util.spec_from_file_location(
        "backfill_details", ROOT / "scripts" / "backfill_details.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


backfill_details = load_script()


def bare(conn, listing_id: str, price: int = 5000) -> None:
    """A row as the search page left it: a title, a price, nothing else."""
    store.upsert_listings(
        conn,
        [
            ListingRow(
                listing_id=listing_id,
                title=f"2012 Honda Civic {listing_id}",
                url=f"https://x.test/view/d/a/{listing_id}",
                price=price,
                location="austin",
                year=2012,
            )
        ],
    )


def detail_result(listing_id: str) -> scraper.DetailResult:
    return scraper.DetailResult(
        listing_id=listing_id,
        info=scraper.parse_detail_page(DETAIL_HTML),
        photo_url=None,
        html=DETAIL_HTML,
    )


def test_the_sweep_fills_what_the_poll_never_read(tmp_path):
    db = tmp_path / "cars.db"
    conn = store.connect(db)
    bare(conn, "bare")
    bare(conn, "stored")
    store.update_detail(conn, "stored", scraper.DetailInfo(), html=DETAIL_HTML)
    bare(conn, "done")
    store.update_detail(conn, "done", scraper.parse_detail_page(DETAIL_HTML))

    calls: list[str] = []

    async def fake_fetch(client, listing_id, url):
        calls.append(listing_id)
        return detail_result(listing_id)

    scanned, filled, requests, offline = asyncio.run(
        backfill_details.backfill(str(db), rate=10000, fetch=fake_fetch)
    )

    assert scanned == 2  # the complete row is not even considered
    assert calls == ["bare"]  # the stored page cost no request
    assert (filled, requests, offline) == (2, 1, 1)

    listing = store.get_listing(conn, "bare")
    assert listing["miles"] == 179628 and listing["posted_at"]  # now a real card
    assert store.get_listing(conn, "stored")["miles"] == 179628  # re-parsed offline
    assert store.get_listing(conn, "done")["miles"] == 179628  # untouched


def test_a_dead_page_is_skipped_and_never_marked_gone(tmp_path):
    db = tmp_path / "cars.db"
    conn = store.connect(db)
    bare(conn, "dead")
    bare(conn, "alive")

    async def fake_fetch(client, listing_id, url):
        if listing_id == "dead":
            raise scraper.FetchError("404", status=404)
        return detail_result(listing_id)

    scanned, filled, _requests, _offline = asyncio.run(
        backfill_details.backfill(str(db), rate=10000, fetch=fake_fetch)
    )

    assert scanned == 2 and filled == 1  # one bad page never ends the sweep
    dead = store.get_listing(conn, "dead")
    assert dead["miles"] is None  # still unknown, not invented
    assert dead["removed_at"] is None  # marking a car gone is the shortlist's call


def test_a_dry_run_reads_and_writes_nothing(tmp_path):
    db = tmp_path / "cars.db"
    conn = store.connect(db)
    bare(conn, "bare")

    async def fake_fetch(client, listing_id, url):
        return detail_result(listing_id)

    _scanned, filled, _requests, _offline = asyncio.run(
        backfill_details.backfill(str(db), dry_run=True, rate=10000, fetch=fake_fetch)
    )

    assert filled == 1  # it found the facts it would write
    assert store.get_listing(conn, "bare")["miles"] is None  # and wrote none of them


def test_a_limit_stops_the_sweep_early(tmp_path):
    db = tmp_path / "cars.db"
    conn = store.connect(db)
    for index in range(3):
        bare(conn, f"c{index}")

    async def fake_fetch(client, listing_id, url):
        return detail_result(listing_id)

    scanned, filled, _requests, _offline = asyncio.run(
        backfill_details.backfill(str(db), limit=2, rate=10000, fetch=fake_fetch)
    )

    assert scanned == 2 and filled == 2
