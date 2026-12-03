"""US-007R M3: async scraper — retries, photos, guard caps, cadence math, canary."""

import asyncio
from datetime import datetime
from pathlib import Path
import random

import httpx
import pytest

from mcraigs.parser import ListingRow
from mcraigs.v2 import scraper, store, watches


def listing(listing_id, price, url=None):
    return ListingRow(
        listing_id=listing_id,
        title=f"2015 car {listing_id}",
        url=url or f"https://x.test/view/d/a/{listing_id}",
        price=price,
        location="oakland",
        year=2015,
    )


def client_with(handler):
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


DETAIL_HTML = (
    "<html><head><title>2015 car for sale by owner - Oakland</title>"
    '<meta property="og:image" content="https://img.test/og.jpg"></head>'
    "<body>odometer: 96,000 title status: clean"
    '<span class="price">$5,000</span></body></html>'
)


async def no_sleep(_seconds):
    return None


def test_fetch_success_and_permanent_404():
    async def run():
        client = client_with(lambda request: httpx.Response(200, text="<html>ok</html>"))
        result = await scraper.fetch(client, "https://x.test/ok", sleep=no_sleep)
        assert result.status_code == 200
        assert result.sha256 == scraper.content_hash("<html>ok</html>")

        gone = client_with(lambda request: httpx.Response(404, text="nope"))
        with pytest.raises(scraper.FetchError) as excinfo:
            await scraper.fetch(gone, "https://x.test/gone", sleep=no_sleep)
        assert excinfo.value.status == 404

    asyncio.run(run())


def test_fetch_retries_transient_then_succeeds():
    calls = {"n": 0}

    def handler(request):
        calls["n"] += 1
        return httpx.Response(429 if calls["n"] < 3 else 200, text="ok")

    async def run():
        result = await scraper.fetch(
            client_with(handler), "https://x.test/r", sleep=no_sleep
        )
        assert result.status_code == 200
        assert calls["n"] == 3

    asyncio.run(run())


def test_photo_extraction_og_then_gallery_then_none():
    assert scraper.extract_photo_url(DETAIL_HTML) == "https://img.test/og.jpg"
    gallery = (
        '<html><body><div class="gallery">'
        '<img src="https://img.test/g.jpg"></div></body></html>'
    )
    assert scraper.extract_photo_url(gallery) == "https://img.test/g.jpg"
    assert scraper.extract_photo_url("<html><body>plain</body></html>") is None


def test_guard_filters_bait_and_over_budget_before_fetching():
    rows = [listing("BAIT", 900), listing("OK", 5000), listing("RICH", 20000)]
    candidates, skipped = scraper.detail_candidates(
        rows, min_price=1500, max_price=9500
    )
    assert [r.listing_id for r in candidates] == ["OK"]
    assert skipped == 0


def test_guard_caps_detail_fetches():
    rows = [listing(f"L{i}", 5000) for i in range(15)]
    candidates, skipped = scraper.detail_candidates(
        rows, min_price=1500, max_price=9500
    )
    assert len(candidates) == scraper.MAX_DETAIL_FETCHES
    assert skipped == 5


def test_ensure_details_parses_and_captures_photo():
    fetched = []

    async def fake_fetch(client, url, **kwargs):
        fetched.append(url)
        return scraper.FetchResult(
            url=url, status_code=200, html=DETAIL_HTML, sha256="x", elapsed_ms=0
        )

    async def run():
        results = await scraper.ensure_details(
            None,
            [listing("A", 5000), listing("BAIT", 900)],
            min_price=1500,
            max_price=9500,
            fetch_fn=fake_fetch,
        )
        assert [r.listing_id for r in results] == ["A"]
        assert results[0].info.miles == 96000
        assert results[0].info.seller_type == "owner"
        assert results[0].photo_url == "https://img.test/og.jpg"
        assert fetched == ["https://x.test/view/d/a/A"]  # bait never fetched

    asyncio.run(run())


def test_ensure_details_skips_fetch_failures():
    async def failing_fetch(client, url, **kwargs):
        raise scraper.FetchError("boom")

    async def run():
        results = await scraper.ensure_details(
            None,
            [listing("A", 5000)],
            min_price=1500,
            max_price=9500,
            fetch_fn=failing_fetch,
        )
        assert results == []

    asyncio.run(run())


def test_cadence_is_fifteen_minutes_in_the_hot_window():
    rng = random.Random(1)
    waits = [scraper.next_wait_seconds(rng, hour=11) for _ in range(200)]
    assert all(780 <= w <= 1020 for w in waits)  # 15m ± 2m


def test_cadence_is_an_hour_overnight():
    rng = random.Random(1)
    for hour in (21, 23, 2, 6):
        waits = [scraper.next_wait_seconds(rng, hour=hour) for _ in range(50)]
        assert all(3480 <= w <= 3720 for w in waits), hour  # 60m ± 2m
    for hour in (7, 12, 20):
        assert scraper.poll_interval_minutes(hour) == 15, hour
    assert scraper.poll_interval_minutes(21) == 60  # the window ends at 21:00


def test_cadence_follows_the_clock_when_no_hour_is_given():
    """The loop calls it with no hour: whatever the window is now, that it gets."""
    rng = random.Random(1)
    wait = scraper.next_wait_seconds(rng)
    expected = scraper.poll_interval_minutes(datetime.now().hour) * 60
    assert abs(wait - expected) <= scraper.JITTER_MINUTES * 60


def test_a_day_of_polling_costs_what_the_schedule_says():
    per_watch = sum(
        60 / scraper.poll_interval_minutes(hour) for hour in range(24)
    )
    assert 60 <= per_watch <= 70  # 14h at 15m + 10h at 60m ≈ 66/day, not 144


def test_stagger_offsets_spread_the_watches():
    offsets = scraper.stagger_offsets(5, random.Random(1))
    assert len(offsets) == 5
    assert offsets == sorted(offsets)
    assert len(set(offsets)) == 5
    assert all(b - a >= 100 for a, b in zip(offsets, offsets[1:]))


def test_zero_result_canary_fires_once(tmp_path):
    conn = store.connect(tmp_path / "cars.db")
    assert watches.should_fire_zero_canary(conn, "civic", 0) is False  # no history
    watches.record_health(conn, "civic", ok=True, result_count=12)
    assert watches.should_fire_zero_canary(conn, "civic", 0) is True  # sudden zero
    watches.record_health(
        conn, "civic", ok=True, result_count=0, note="zero-result canary"
    )
    assert watches.should_fire_zero_canary(conn, "civic", 0) is False  # deduped
    assert watches.should_fire_zero_canary(conn, "civic", 5) is False  # nonzero: nothing


# ---- on-demand detail reads: one car, at the moment it is opened -----------

DETAIL_FIXTURE = (Path(__file__).parent / "fixtures" / "detail_page.html").read_text()


def test_enrich_one_returns_the_facts_and_the_page():
    async def handler(request):
        return httpx.Response(200, text=DETAIL_FIXTURE)

    async def run():
        async with client_with(handler) as client:
            calls = []

            async def counting_fetch(client, url, **kwargs):
                calls.append(url)
                return await scraper.fetch(client, url, **kwargs)

            result = await scraper.enrich_one(
                client, "lid", "https://x.test/view/d/a/lid", fetch_fn=counting_fetch
            )
            return result, calls

    result, calls = asyncio.run(run())
    assert result is not None and result.listing_id == "lid"
    assert result.info.miles == 179628 and result.info.posted_at
    assert result.html and calls == ["https://x.test/view/d/a/lid"]


def test_enrich_one_returns_none_instead_of_raising():
    async def handler(request):
        return httpx.Response(403)

    async def run():
        async def no_sleep(_delay):
            return None

        async def fetch_now(client, url, **kwargs):
            return await scraper.fetch(client, url, sleep=no_sleep, **kwargs)

        async with client_with(handler) as client:
            return await scraper.enrich_one(
                client, "lid", "https://x.test/view/d/a/lid", fetch_fn=fetch_now
            )

    # A car page must still render when Craigslist refuses the read.
    assert asyncio.run(run()) is None


# ---- the cadence stretches as searches are added (ADR-016) -----------------


def test_two_watches_keep_the_cadence_they_have_always_had():
    assert scraper.poll_interval_minutes(12, 1) == scraper.POLL_MINUTES
    assert scraper.poll_interval_minutes(12, 2) == scraper.POLL_MINUTES
    assert scraper.poll_interval_minutes(12) == scraper.POLL_MINUTES


def test_more_searches_share_one_request_budget():
    """Two at 15 minutes and four at 30 cost Craigslist the same."""
    expected = {3: 22, 4: 30, 5: 38, 6: 45, 8: 60, 12: 90}
    for watches, minutes in expected.items():
        assert scraper.poll_interval_minutes(12, watches) == minutes, watches


def test_the_night_cadence_stretches_but_stops_at_three_hours():
    assert scraper.poll_interval_minutes(2, 2) == 60
    assert scraper.poll_interval_minutes(2, 4) == 120
    assert scraper.poll_interval_minutes(2, 12) == scraper.NIGHT_MAX_MINUTES


def test_crowding_starts_the_notice_at_five_searches():
    assert scraper.is_crowded(4) is False  # 30 minutes is still acceptable
    assert scraper.is_crowded(5) is True


def test_the_jitter_rides_on_top_of_the_stretched_cadence():
    rng = random.Random(0)
    waits = [scraper.next_wait_seconds(rng, 12, 6) for _ in range(50)]
    assert all(43 * 60 <= wait <= 47 * 60 for wait in waits), (min(waits), max(waits))
