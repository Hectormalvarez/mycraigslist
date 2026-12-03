"""v2 scraper: async fetching, photo extraction, politeness guards (ADR-008).

Async twin of v1's poller with the same proven retry semantics: 404/410 are
permanent, 403/429/5xx and network errors retry with exponential backoff.
The guard caps detail fetches per watch cycle and drops down-payment bait
(`min_price`) before any detail page is opened.
"""

from __future__ import annotations

import asyncio
import hashlib
import random
import time
from dataclasses import dataclass
from datetime import datetime

import httpx
from bs4 import BeautifulSoup

from mcraigs.parser import DetailInfo, ListingRow, parse_detail_page

BROWSER_UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
PERMANENT_ERRORS = (404, 410)

POLL_MINUTES = 15  # hot-window cadence, 07:00-21:00 local (the owner's spec)
NIGHT_POLL_MINUTES = 60  # the other ten hours: nobody posts, nothing to catch
HOT_START_HOUR = 7
HOT_END_HOUR = 21
JITTER_MINUTES = 2  # ± on either cadence, so watches never line up
STAGGER_GAP_SECONDS = 120  # first-cycle offsets: one watch every 2 minutes
MAX_DETAIL_FETCHES = 10  # detail pages per watch cycle (politeness cap)


class FetchError(Exception):
    """Raised when a page cannot be fetched after retries or is permanently gone."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status  # 404/410 when permanent, else None


@dataclass(frozen=True)
class FetchResult:
    url: str
    status_code: int
    html: str
    sha256: str
    elapsed_ms: int


def content_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def make_client(timeout: float = 30.0) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        headers={"User-Agent": BROWSER_UA},
        timeout=httpx.Timeout(timeout),
        follow_redirects=True,
    )


async def fetch(
    client: httpx.AsyncClient,
    url: str,
    *,
    max_attempts: int = 3,
    base_delay: float = 2.0,
    sleep=asyncio.sleep,
    rng: random.Random | None = None,
) -> FetchResult:
    """Fetch a URL with polite retries; 404/410 raise immediately."""
    rng = rng or random.Random()
    started = time.monotonic()
    last_error: Exception | None = None

    for attempt in range(max_attempts):
        if attempt:
            delay = base_delay * (2 ** (attempt - 1)) + rng.uniform(0, 1)
            await sleep(delay)
        try:
            response = await client.get(url)
        except httpx.HTTPError as exc:  # network errors are transient
            last_error = exc
            continue

        if response.status_code in PERMANENT_ERRORS:
            raise FetchError(
                f"{response.status_code} for {url} - not retrying",
                status=response.status_code,
            )
        if response.status_code in (403, 429) or response.status_code >= 500:
            last_error = FetchError(f"{response.status_code} for {url}")
            continue
        return FetchResult(
            url=url,
            status_code=response.status_code,
            html=response.text,
            sha256=content_hash(response.text),
            elapsed_ms=int((time.monotonic() - started) * 1000),
        )

    raise FetchError(f"giving up on {url} after {max_attempts} attempts: {last_error}")


def extract_photo_url(html: str) -> str | None:
    """Primary car photo: og:image, else the first absolute gallery thumbnail."""
    soup = BeautifulSoup(html, "html.parser")
    og = soup.find("meta", attrs={"property": "og:image"})
    if og is not None and og.get("content"):
        return og["content"].strip()
    for img in soup.select(".gallery img, #thumbs img"):
        src = (img.get("src") or "").strip()
        if src.startswith("http"):
            return src
    return None


@dataclass(frozen=True)
class DetailResult:
    """One detail-page read: the facts, the photo, and the page itself.

    `html` is carried so the caller can persist the raw evidence (gzipped);
    the fetch is already paid for, so discarding it would be the expensive
    choice, not keeping it.
    """

    listing_id: str
    info: DetailInfo
    photo_url: str | None
    html: str = ""


def detail_candidates(
    rows: list[ListingRow],
    *,
    min_price: int,
    max_price: int | None,
    cap: int = MAX_DETAIL_FETCHES,
) -> tuple[list[ListingRow], int]:
    """Rows worth a detail fetch: priced, above the bait floor, in budget.

    Returns (candidates capped at `cap`, count of row-skipped-by-cap).
    """
    eligible = [
        row
        for row in rows
        if row.price is not None
        and row.price >= min_price
        and (max_price is None or row.price <= max_price)
    ]
    return eligible[:cap], max(0, len(eligible) - cap)


async def ensure_details(
    client: httpx.AsyncClient,
    rows: list[ListingRow],
    *,
    min_price: int,
    max_price: int | None,
    cap: int = MAX_DETAIL_FETCHES,
    fetch_fn=fetch,
) -> list[DetailResult]:
    """Fetch details for the guard-approved rows; failures skip, never crash."""
    candidates, _ = detail_candidates(
        rows, min_price=min_price, max_price=max_price, cap=cap
    )
    results: list[DetailResult] = []
    for row in candidates:
        try:
            fetched = await fetch_fn(client, row.url)
        except FetchError:
            continue  # miles stay unknown; the card still goes out (v1 rule)
        results.append(
            DetailResult(
                listing_id=row.listing_id,
                info=parse_detail_page(fetched.html),
                photo_url=extract_photo_url(fetched.html),
                html=fetched.html,
            )
        )
    return results


async def enrich_one(
    client: httpx.AsyncClient | None,
    listing_id: str,
    url: str,
    *,
    fetch_fn=fetch,
) -> DetailResult | None:
    """One detail read, for a car the owner just opened.

    The poll loop only enriches listings it is about to alert on, so rows that
    entered the store any other way stay bare - 286 of them on the live box.
    This reads one of those on demand, at the moment someone actually cares.

    Interactive, so it is deliberately light: a single retry, and None instead
    of an exception when the page cannot be read. A car page must always
    render, with its unknowns intact, rather than fail because Craigslist was
    busy.
    """
    try:
        fetched = await fetch_fn(client, url, max_attempts=2, base_delay=1.0)
    except FetchError:
        return None
    return DetailResult(
        listing_id=listing_id,
        info=parse_detail_page(fetched.html),
        photo_url=extract_photo_url(fetched.html),
        html=fetched.html,
    )


CROWDED_MINUTES = 30  # past this the dashboard says why polls are slow
NIGHT_MAX_MINUTES = 180  # nobody is awake: three hours still catches up
# Measured 2026-12-03: cars 347, furniture 356, free stuff 358, all-for-sale
# 357 rows - and `s=120` returned the identical ids, so there is no page 2.
# A search at this size is a window onto a bigger market, and it says so.
LIST_WINDOW_CAP = 340
SHARED_BUDGET_WATCHES = 2  # two watches at 15 minutes is the traffic baseline


def poll_interval_minutes(hour: int, watches_running: int | None = None) -> int:
    """15 minutes from 07:00 to 20:59 local, 60 minutes for the other ten hours.

    The posting clock is why: of the 434 cars on the live box, 80% were posted
    between 09:00 and 21:00 Central and 02:00-05:00 is empty. Polling every 15
    minutes in a window nobody posts to buys nothing - and alerts are held
    overnight anyway ([quiet_hours] 23-07), so a car found at 03:00 is not
    announced until the morning regardless of when it was found.

    With `watches_running`, the same hour is stretched by how many searches are
    live: one request budget shared, so two watches at 15 minutes and four at 30
    cost Craigslist exactly the same. Adding a search makes every search a
    little slower instead of making the bot louder.
    """
    base = POLL_MINUTES if HOT_START_HOUR <= hour < HOT_END_HOUR else NIGHT_POLL_MINUTES
    if not watches_running or watches_running <= SHARED_BUDGET_WATCHES:
        return base
    stretched = int(round(base * watches_running / SHARED_BUDGET_WATCHES))
    if base >= NIGHT_POLL_MINUTES:
        # Twelve searches would otherwise poll every six hours, which stops
        # being a watcher: at that point a longer cadence is just absence.
        return min(stretched, NIGHT_MAX_MINUTES)
    return stretched


def is_crowded(watches_running: int | None) -> bool:
    """True when the stretch pushes daytime polls past half an hour."""
    return poll_interval_minutes(12, watches_running) > CROWDED_MINUTES


def next_wait_seconds(
    rng: random.Random, hour: int | None = None, watches_running: int | None = None
) -> float:
    """One watch's next wait: the window's cadence, jittered by ±2 minutes.

    `hour` defaults to the bot's local clock, which is what the polling loop
    wants; tests pass it explicitly so they never depend on when they run.
    `watches_running` stretches the cadence when several searches share the
    request budget.
    """
    base = poll_interval_minutes(
        datetime.now().hour if hour is None else hour, watches_running
    )
    return rng.uniform((base - JITTER_MINUTES) * 60, (base + JITTER_MINUTES) * 60)


def stagger_offsets(n: int, rng: random.Random) -> list[float]:
    """First-cycle sleep offsets so N watches ramp in instead of bursting."""
    return [i * STAGGER_GAP_SECONDS + rng.uniform(0, 15) for i in range(n)]
