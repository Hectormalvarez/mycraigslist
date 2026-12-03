"""Capture contract: a detail fetch persists everything it revealed.

The bug this pins: detail pages were fetched at 10 per cycle and only the
odometer survived. These tests assert the odometer, seller type, title status,
both dates, every structured attribute, the category and a gzipped copy of the
page all land in the row - and that a thinner page never erases a fuller one.
"""

import asyncio
import gzip
import json
import sqlite3
from pathlib import Path

from bs4 import BeautifulSoup

from mcraigs.parser import DetailInfo, ListingRow, parse_attrs, parse_detail_page
from mcraigs.v2 import manager as manager_mod
from mcraigs.v2 import scraper, store, urlseed, watches
from mcraigs.v2.settings import Settings

FIXTURES = Path(__file__).parent / "fixtures"

TAGGED_DETAIL = (
    "<html><head><title>2015 car for sale by owner - Oakland</title></head><body>"
    '<p id="display-date"><time class="date"'
    ' datetime="2026-11-29T15:53:37-0600">x</time></p>'
    '<div class="attrgroup">'
    '<div class="attr condition"><span class="labl">condition:</span>'
    '<span class="valu">good</span></div>'
    '<div class="attr auto_miles"><span class="labl">odometer:</span>'
    '<span class="valu">96,000</span></div>'
    '<div class="attr auto_title_status"><span class="labl">title status:</span>'
    '<span class="valu">clean</span></div>'
    "</div></body></html>"
)


def seeded(tmp_path, listing_id="A"):
    conn = store.connect(tmp_path / "cars.db")
    store.upsert_listings(
        conn,
        [
            ListingRow(
                listing_id=listing_id,
                title="2015 car",
                url=f"https://x.test/view/d/a/{listing_id}",
                price=5000,
            )
        ],
    )
    return conn


def row(conn, listing_id="A"):
    conn.row_factory = sqlite3.Row
    return conn.execute(
        "SELECT * FROM listings WHERE listing_id = ?", (listing_id,)
    ).fetchone()


# ---- parsing -------------------------------------------------------------


def test_real_fixture_exposes_every_structured_attribute():
    soup = BeautifulSoup((FIXTURES / "detail_page.html").read_text(), "html.parser")
    attrs = parse_attrs(soup)
    assert attrs["auto_miles"] == "179,628"
    assert attrs["condition"] == "fair"
    assert attrs["auto_title_status"] == "clean"
    assert attrs["auto_transmission"] == "automatic"
    assert attrs["auto_fuel_type"] == "gas"
    assert attrs["makemodel"] == "honda pilot lx"  # canonical, from `important`


def test_attrs_come_through_detail_info():
    info = parse_detail_page((FIXTURES / "detail_page.html").read_text())
    assert info.attrs["auto_bodytype"]  # category-neutral: whatever keys exist
    assert info.miles == 179628 and info.title_status == "clean"


def test_miles_fall_back_to_the_attribute_group_when_prose_is_missing():
    html = (
        "<html><head><title>car</title></head><body>"
        '<div class="attrgroup"><div class="attr auto_miles">'
        '<span class="valu">88,500</span></div></div></body></html>'
    )
    assert parse_detail_page(html).miles == 88500  # no "odometer:" prose to match


def test_page_without_attrs_yields_an_empty_mapping():
    assert parse_detail_page("<html><body>plain</body></html>").attrs == {}

# ---- store ---------------------------------------------------------------


def test_update_detail_persists_every_field_and_the_gzipped_page(tmp_path):
    conn = seeded(tmp_path)
    info = parse_detail_page(TAGGED_DETAIL)
    store.update_detail(
        conn, "A", info, photo_url="https://img.test/a.jpg", html=TAGGED_DETAIL
    )

    got = row(conn)
    assert got["miles"] == 96000
    assert got["seller_type"] == "owner"
    assert got["title_status"] == "clean"
    assert got["posted_at"] == "2026-11-29T15:53:37-0600"
    assert json.loads(got["attrs"])["auto_miles"] == "96,000"
    assert got["photo_url"] == "https://img.test/a.jpg"
    assert gzip.decompress(got["detail_gz"]).decode() == TAGGED_DETAIL


def test_a_thinner_page_never_erases_a_fuller_one(tmp_path):
    conn = seeded(tmp_path)
    store.update_detail(conn, "A", parse_detail_page(TAGGED_DETAIL), html=TAGGED_DETAIL)
    first_page = row(conn)["detail_gz"]

    store.update_detail(conn, "A", DetailInfo(), html="<html>stub</html>")

    got = row(conn)
    assert got["miles"] == 96000  # COALESCE keeps the known fact
    assert got["seller_type"] == "owner"
    assert got["detail_gz"] == first_page  # first write wins for the raw page


def test_attrs_refresh_when_the_page_changes(tmp_path):
    conn = seeded(tmp_path)
    store.update_detail(conn, "A", DetailInfo(attrs={"condition": "fair"}))
    store.update_detail(conn, "A", DetailInfo(attrs={"condition": "excellent"}))
    assert json.loads(row(conn)["attrs"]) == {"condition": "excellent"}


def test_category_is_stamped_and_never_blanked(tmp_path):
    conn = seeded(tmp_path)
    rows = [ListingRow(listing_id="A", title="2015 car", url="https://x.test/A", price=1)]
    store.upsert_listings(conn, rows, category="cta")
    assert row(conn)["category"] == "cta"

    store.upsert_listings(conn, rows)  # a watch with no category of its own
    assert row(conn)["category"] == "cta"  # never reverts to NULL


def test_a_pre_v2_database_gains_the_capture_columns_and_keeps_its_rows(tmp_path):
    db = tmp_path / "legacy.db"
    legacy = sqlite3.connect(db)
    legacy.executescript(
        """
        CREATE TABLE listings (
            listing_id TEXT PRIMARY KEY, first_seen TEXT NOT NULL,
            last_seen TEXT NOT NULL, removed_at TEXT, title TEXT NOT NULL,
            price INTEGER, miles INTEGER, location TEXT NOT NULL DEFAULT '',
            seller_type TEXT, url TEXT NOT NULL, year INTEGER, raw_json TEXT NOT NULL
        );
        INSERT INTO listings (listing_id, first_seen, last_seen, title, url, raw_json)
        VALUES ('OLD', '2026-11-01T00:00:00+00:00', '2026-11-02T00:00:00+00:00',
                '2001 car', 'https://x.test/old', '{}');
        """
    )
    legacy.commit()
    legacy.close()

    conn = store.connect(db)
    columns = {r[1] for r in conn.execute("PRAGMA table_info(listings)")}
    assert {"attrs", "detail_gz", "category", "title_status"} <= columns
    assert row(conn, "OLD")["title"] == "2001 car"  # data survived the ALTERs

# ---- category ------------------------------------------------------------


def test_category_comes_from_the_url_param_then_the_path():
    assert urlseed.category_from_url("https://x.test/search/city/austin-tx?cat=cta") == "cta"
    assert urlseed.category_from_url("https://x.test/search/cta?query=civic") == "cta"
    assert urlseed.category_from_url("https://x.test/search/area/sfbay") == "sfbay"
    assert urlseed.category_from_url("https://x.test/") is None


# ---- one real poll persists everything -----------------------------------


def test_a_poll_stores_the_whole_detail_page(tmp_path):
    conn = store.connect(tmp_path / "cars.db")
    settings = Settings(bot_token="t", chat_id="42", data_dir=tmp_path, min_price=1500)
    pages = {
        "https://x.test/search/cta?cat=cta": (
            '<ul><li class="cl-static-search-result">'
            '<a href="https://x.test/view/d/a/A"><div class="title">2015 car</div>'
            '<div class="details"><div class="price">$5,000</div>'
            '<div class="location">oakland</div></div></a></li></ul>'
        ),
        "https://x.test/view/d/a/A": TAGGED_DETAIL,
    }

    async def fake_fetch(client, url, **kwargs):
        return scraper.FetchResult(
            url=url,
            status_code=200,
            html=pages[url],
            sha256=scraper.content_hash(pages[url]),
            elapsed_ms=0,
        )

    async def no_send(text, markup=None, photo_url=None):
        return None

    mgr = manager_mod.WatchManager(
        settings,
        conn,
        no_send,
        fetch_fn=fake_fetch,
        quiet_check=lambda: False,
        next_wait=lambda rng: 0.005,
    )
    watches.upsert_watch(
        conn, "austin", "https://x.test/search/cta?cat=cta", 9500, 120000
    )
    watch = watches.get_watch(conn, "austin")

    asyncio.run(mgr.poll_once(watch, baseline=True))

    got = row(conn)
    assert got["category"] == "cta"
    assert got["miles"] == 96000
    assert got["seller_type"] == "owner"
    assert got["title_status"] == "clean"
    assert got["posted_at"] == "2026-11-29T15:53:37-0600"
    assert json.loads(got["attrs"])["auto_title_status"] == "clean"
    assert gzip.decompress(got["detail_gz"]).decode() == TAGGED_DETAIL


