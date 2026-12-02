"""Runner: one poll cycle and the forever loop.

Flow per cycle (ADR-001): fetch list page -> skip if unchanged -> parse ->
store (dedupe) -> price threshold -> detail-fetch miles -> thresholds ->
alert -> retry pending sends -> watchdog for silent markup drift.
"""

from __future__ import annotations

import logging
import random
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

import httpx

from mcraigs import digest, explore, filter as filt
from mcraigs import notify, poller, score as scorer, store
from mcraigs.config import SearchConfig, Settings, load_settings
from mcraigs.parser import ListingRow, parse_detail_page, parse_search_page
from mcraigs.pool import pool_stats_from_store

log = logging.getLogger(__name__)

WATCHDOG_THRESHOLD = 3  # consecutive changed-but-unparsable polls before screaming
TICK_SECONDS = 30.0  # command-reply latency bound (US-003 AC1: one minute)
OFFSET_KEY = "last_update_id"  # tg_state row that survives restarts (ADR-003)
USAGE_REPLY = (
    "I answer /stats, /pricecuts, and /stale - add a search name to filter,"
    " like /stats civic."
)


@dataclass
class CycleStats:
    changed: bool = False
    parsed: int = 0
    fresh: int = 0
    alerts: int = 0
    backfilled: int = 0
    error: str | None = None


BACKFILL_PER_CYCLE = 2  # market-age re-fetches per cycle until the backlog drains (ADR-005)


def _backfill_market_age(
    conn,  # noqa: ANN001 - sqlite3.Connection
    settings: Settings,
    client: httpx.Client,
    fetch_fn: Callable,
) -> int:
    """Re-read up to BACKFILL_PER_CYCLE detail pages that lack a posting date.

    One-time catch-up for the pre-US-004 pool (ADR-005, owner-approved):
    oldest listings first, and the backlog self-extinguishes - once every
    row carries `posted_at`, this adds zero traffic. Permanent 404/410
    marks the listing removed so it leaves the backlog; anything else
    skips the row for this cycle.
    """
    pending = conn.execute(
        "SELECT listing_id, url FROM listings"
        " WHERE posted_at IS NULL AND removed_at IS NULL"
        " ORDER BY first_seen LIMIT ?",
        (BACKFILL_PER_CYCLE,),
    ).fetchall()
    filled = 0
    for row in pending:
        try:
            result = fetch_fn(client, row["url"])
            store.store_detail_html(conn, row["listing_id"], result.html)
            info = parse_detail_page(result.html)
        except poller.FetchError as exc:
            if getattr(exc, "status", None) in poller.PERMANENT_ERRORS:
                store.update_listing(
                    conn, row["listing_id"], removed_at=store.utcnow_iso()
                )
                log.info(
                    "backfill: %s is gone (%s); marked removed",
                    row["listing_id"],
                    exc.status,
                )
            else:
                log.warning("backfill fetch failed for %s: %s", row["listing_id"], exc)
            continue
        except Exception:  # noqa: BLE001 - one bad row must never kill the cycle
            log.exception("backfill row failed unexpectedly; skipping")
            continue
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
    return filled


def run_once(
    conn,  # noqa: ANN001 - sqlite3.Connection
    settings: Settings,
    client: httpx.Client,
    *,
    fetch_fn: Callable = poller.fetch,
    quiet: bool = False,
) -> CycleStats:
    """One polite poll of every configured search plus what follows it."""
    stats = CycleStats()
    stats.backfilled = _backfill_market_age(conn, settings, client, fetch_fn)
    if stats.backfilled:
        log.info("backfill: recovered %d posting dates", stats.backfilled)
    # Snapshot emptiness BEFORE any upsert: on install day every search
    # seeds its standing inventory silently, none of it alerts.
    was_empty = conn.execute("SELECT COUNT(*) FROM listings").fetchone()[0] == 0
    for search in settings.searches:
        _poll_one_search(
            conn,
            settings,
            client,
            search,
            stats,
            was_empty=was_empty,
            quiet=quiet,
            fetch_fn=fetch_fn,
        )
    _retry_and_watchdog(conn, settings, client)
    return stats


def _poll_one_search(
    conn,  # noqa: ANN001 - sqlite3.Connection
    settings: Settings,
    client: httpx.Client,
    search: SearchConfig,
    stats: CycleStats,
    *,
    was_empty: bool,
    quiet: bool,
    fetch_fn: Callable,
) -> None:
    """Poll one search: fetch, hash-dedupe, store, consider fresh rows.

    A failing search logs its error into the polls table and returns;
    the remaining searches still run this cycle (US-006 AC1).
    """
    try:
        result = fetch_fn(client, search.url)
    except poller.FetchError as exc:
        stats.error = str(exc)
        log.warning('search "%s" failed: %s', search.name, exc)
        store.record_poll(
            conn,
            search.url,
            http_status=None,
            result_count=0,
            parsed_count=0,
            content_hash=None,
            changed=False,
            note=str(exc),
        )
        return

    (last_hash,) = conn.execute(
        "SELECT content_hash FROM polls WHERE search_url = ?"
        " ORDER BY rowid DESC LIMIT 1",
        (search.url,),
    ).fetchone() or (None,)
    if last_hash is not None and last_hash == result.sha256:
        store.record_poll(
            conn,
            search.url,
            http_status=result.status_code,
            result_count=0,
            parsed_count=0,
            content_hash=result.sha256,
            changed=False,
            note="unchanged",
        )
        return

    rows = parse_search_page(result.html)
    stats.changed = True
    stats.parsed += len(rows)
    fresh = store.upsert_listings(conn, rows, search_name=search.name)
    stats.fresh += len(fresh)
    store.record_poll(
        conn,
        search.url,
        http_status=result.status_code,
        result_count=len(rows),
        parsed_count=len(rows),
        content_hash=result.sha256,
        changed=True,
    )

    # First poll after install: the whole current inventory is "fresh" by
    # construction. Those are not newly posted cars - seed silently, alert
    # only from the next posting onward.
    pool = pool_stats_from_store(conn)
    if was_empty:
        log.info(
            'first poll for "%s": seeded %d existing listings without alerting',
            search.name,
            len(fresh),
        )
    else:
        for row in fresh:
            if _consider(
                conn,
                settings,
                client,
                row,
                pool,
                search=search,
                quiet=quiet,
                fetch_fn=fetch_fn,
            ):
                stats.alerts += 1


def _consider(
    conn,  # noqa: ANN001 - sqlite3.Connection
    settings: Settings,
    client: httpx.Client,
    row: ListingRow,
    pool,  # noqa: ANN001 - mcraigs.pool.PoolStats
    *,
    search: SearchConfig,
    quiet: bool = False,
    fetch_fn: Callable,
) -> bool:
    """Alert one fresh listing when it passes its search's thresholds.

    The search that found the row decides its fate (US-006): its own
    price/miles budget applies both before and after the detail fetch.
    List rows never carry odometer data, so a price-passing listing gets one
    detail-page fetch to learn its miles. If that fetch fails, the alert still
    goes out marked 'mileage n/a' — unknown is not the same as over-budget,
    and a lost car is worse than a noisy alert.

    Scoring gate (ADR-002): at/above threshold pushes instantly; below files
    into the digest. An unreliable pool means threshold-only mode - the
    listing pushes without a score (US-002 AC5). During quiet hours nothing
    pushes at all: everything waits for the digest.
    """
    if not filt.passes_price(row.price, search.max_price):
        return False
    listing = store.get_listing(conn, row.listing_id)
    if listing is None:
        return False

    if listing["miles"] is None:
        try:
            detail = fetch_fn(client, row.url)
        except poller.FetchError as exc:
            log.warning("detail fetch failed for %s: %s", row.listing_id, exc)
        else:
            store.store_detail_html(conn, row.listing_id, detail.html)
            info = parse_detail_page(detail.html)
            patch: dict[str, object] = {}
            if info.miles is not None:
                patch["miles"] = info.miles
            if info.seller_type is not None:
                patch["seller_type"] = info.seller_type
            if info.posted_at is not None:
                patch["posted_at"] = info.posted_at
            if info.updated_at is not None:
                patch["updated_at"] = info.updated_at
            if patch:
                store.update_listing(conn, row.listing_id, **patch)
            listing = store.get_listing(conn, row.listing_id)

    if not (
        filt.passes_price(listing["price"], search.max_price)
        and filt.passes_miles(listing["miles"], search.max_miles)
    ):
        return False

    listing_score = scorer.score(listing, pool, settings.scoring)
    below_gate = (
        listing_score is not None
        and listing_score < settings.scoring.instant_score_threshold
    )
    if quiet or below_gate:
        store.queue_digest(
            conn,
            row.listing_id,
            listing_score,
            notify.format_alert(listing, listing_score, search_name=search.name),
        )
        return False
    return notify.queue_and_deliver(
        conn,
        listing,
        client,
        settings.bot_token,
        settings.chat_id,
        score_value=listing_score,
        search_name=search.name,
    )


def _retry_and_watchdog(
    conn,  # noqa: ANN001 - sqlite3.Connection
    settings: Settings,
    client: httpx.Client,
) -> None:
    """Retry unsent alerts, then scream once if parsing is silently broken."""
    notify.deliver_pending(conn, client, settings.bot_token, settings.chat_id)

    for search in settings.searches:
        # Trailing streak: matching polls since the last non-matching one. A
        # reset row or an unchanged poll both break the streak by construction.
        (broken_streak,) = conn.execute(
            "SELECT COUNT(*) FROM polls"
            " WHERE search_url = ? AND changed = 1 AND parsed_count = 0"
            " AND poll_id > COALESCE(("
            "   SELECT MAX(poll_id) FROM polls"
            "   WHERE search_url = ? AND (changed = 0 OR parsed_count != 0)), 0)",
            (search.url, search.url),
        ).fetchone()
        if broken_streak < WATCHDOG_THRESHOLD:
            continue
        try:
            notify.send_message(
                client,
                settings.bot_token,
                settings.chat_id,
                f"\u26a0\ufe0f mcraigslist [{search.name}]: {WATCHDOG_THRESHOLD}"
                " changed pages in a row parsed 0 listings - Craigslist markup"
                " may have drifted. The parser needs a look; polling continues.",
            )
        except notify.SendMessageError as exc:
            log.error("watchdog meta-alert failed to send: %s", exc)
        # Break the streak so this fires once per drift episode, not every cycle.
        store.record_poll(
            conn,
            search.url,
            http_status=None,
            result_count=0,
            parsed_count=0,
            content_hash=None,
            changed=False,
            note="watchdog fired; streak reset",
        )


def in_quiet_hours(now: datetime, start: int, end: int) -> bool:
    """Quiet window with wraparound (23 -> 7). Equal start/end disables it."""
    if start == end:
        return False
    if start < end:
        return start <= now.hour < end
    return now.hour >= start or now.hour < end


def sleep_seconds(
    settings: Settings, rng: random.Random, now: datetime | None = None
) -> float:
    """Wait until the next poll: +-jitter, never under 30s (ADR-001 politeness).

    Peak posting hours (peak_start..peak_end local, default 16:00-22:00) poll
    every interval_minutes; all other hours poll every offpeak_interval_minutes.
    """
    now = now or datetime.now()
    in_peak = (
        settings.peak_start <= now.hour < settings.peak_end
        if settings.peak_start < settings.peak_end
        else now.hour >= settings.peak_start or now.hour < settings.peak_end
    )
    base_minutes = (
        settings.interval_minutes if in_peak else settings.offpeak_interval_minutes
    )
    jitter = rng.uniform(-settings.jitter_seconds, settings.jitter_seconds)
    return max(30.0, base_minutes * 60 + jitter)


def wait_with_ticks(
    total_seconds: float,
    sleep: Callable[[float], None],
    on_tick: Callable[[], None],
) -> None:
    """Sleep in short ticks, draining owner commands between naps (ADR-003).

    One long sleep would leave commands unanswered for up to half an hour;
    ticks keep reply latency near TICK_SECONDS without touching the poll
    cadence math. A failing tick is logged and the waiting continues - the
    same survive-anything rule as poll cycles.
    """
    remaining = total_seconds
    while remaining > 0:
        try:
            on_tick()
        except Exception:  # noqa: BLE001 - a bad tick must never kill the loop
            log.exception("command tick failed; continuing")
        nap = min(TICK_SECONDS, remaining)
        sleep(nap)
        remaining -= nap


def _handle_commands(
    conn,  # noqa: ANN001 - sqlite3.Connection
    settings: Settings,
    client: httpx.Client,
) -> None:
    """Drain inbound Telegram messages once and reply to owner commands.

    Owner-only: any other chat is ignored without a reply (US-003 AC5).
    Replies send once; a failed reply is logged, not queued - the alerts
    retry machinery stays reserved for alerts (ADR-003).
    """
    offset = int(store.get_state(conn, OFFSET_KEY) or 0)
    updates, next_offset = notify.fetch_updates(client, settings.bot_token, offset)
    if next_offset != offset:
        store.set_state(conn, OFFSET_KEY, str(next_offset))
    owner_id = int(settings.chat_id)
    for update in updates:
        if update.chat_id != owner_id:
            continue
        text = update.text.strip().lower()
        if not text.startswith("/"):
            continue
        parts = text.split(maxsplit=1)
        arg = parts[1].strip() if len(parts) > 1 else None
        if parts[0] == "/stats":
            reply = explore.stats_view(
                conn, settings.max_price, settings.max_miles, search_name=arg
            )
        elif parts[0] == "/pricecuts":
            reply = explore.pricecuts_view(conn, search_name=arg)
        elif parts[0] == "/stale":
            reply = explore.stale_view(conn, search_name=arg)
        else:
            reply = USAGE_REPLY
        try:
            notify.send_message(client, settings.bot_token, settings.chat_id, reply)
        except (notify.SendMessageError, httpx.HTTPError) as exc:
            log.warning("command reply failed: %s", exc)


def run(
    settings_path: str | None = None,
    *,
    sleep: Callable = time.sleep,
    fetch_fn: Callable = poller.fetch,
) -> None:
    """Forever loop. Ctrl-C exits cleanly; unexpected errors never kill it."""
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s"
    )
    # httpx logs full URLs at INFO, and Telegram URLs embed the bot token -
    # keep request logs out of watcher.log / docker logs (token hygiene).
    for noisy in ("httpx", "httpcore"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    settings = load_settings(settings_path)
    conn = store.connect(settings.db_path)
    rng = random.Random()
    last_digest_day = None
    with poller.make_client() as client:
        while True:
            now = datetime.now()
            try:
                quiet = in_quiet_hours(now, settings.quiet_start, settings.quiet_end)
                stats = run_once(conn, settings, client, fetch_fn=fetch_fn, quiet=quiet)
                if stats.error:
                    log.warning("poll failed: %s", stats.error)
                else:
                    log.info(
                        "poll ok: changed=%s parsed=%d fresh=%d alerts=%d",
                        stats.changed,
                        stats.parsed,
                        stats.fresh,
                        stats.alerts,
                    )
                if digest.digest_due(now, settings.digest_hour, last_digest_day):
                    delivered = digest.send_digest(conn, settings, client)
                    last_digest_day = now.date()
                    log.info("digest: delivered %d listings", delivered)
            except KeyboardInterrupt:
                log.info("stopping")
                return
            except Exception:
                # Code-review blocker fix: one bad cycle must never kill the
                # loop. Log with traceback and keep watching.
                log.exception("cycle failed; continuing")
            try:
                wait_with_ticks(
                    sleep_seconds(settings, rng, now=now),
                    sleep,
                    lambda: _handle_commands(conn, settings, client),
                )
            except KeyboardInterrupt:
                log.info("stopping")
                return


def main() -> None:
    run()
