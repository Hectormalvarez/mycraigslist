"""v2 manager: per-watch jittered polling, triage-aware alerting, outbox (ADR-008).

One asyncio task per watch (staggered first cycle), one outbox delivery task.
Alerts persist before they send, so a Telegram outage delays cards instead of
losing them. All decisions live here; the UI only renders and routes taps.
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
from collections.abc import Awaitable, Callable
from datetime import datetime

import httpx

from mcraigs.parser import parse_search_page
from mcraigs.v2 import cards, flows, outbox, scraper, store, urlseed, watches
from mcraigs.v2.settings import Settings

log = logging.getLogger(__name__)

BASELINE_ALERTS = 3  # newest-N feedback burst when a watch is created
OUTBOX_INTERVAL = 20.0  # seconds between delivery attempts
HASH_KEY = "hash:{name}"  # meta key holding each watch's last page hash

# Shortlist watch: quiet cars get one confirmation fetch, not a verdict by
# absence. Three hours covers the 15-minute daytime cadence and the hourly
# night one, so a car still returned by a search is never a candidate.
SHORTLIST_SILENT_HOURS = 3.0
SHORTLIST_RECHECK_HOURS = 6.0  # still live last time: look again this often
SHORTLIST_MAX_FETCHES = 5  # politeness cap per cycle (the shortlist is small)
SHORTLIST_GAP_SECONDS = 2.0

SendFn = Callable[..., Awaitable[None]]  # send(text=, markup=, photo_url=)


def in_quiet_hours(hour: int, start: int, end: int) -> bool:
    if start == end:
        return False
    if start < end:
        return start <= hour < end
    return hour >= start or hour < end


class WatchManager:
    def __init__(
        self,
        settings: Settings,
        conn,  # noqa: ANN001 - sqlite3.Connection
        send: SendFn,
        fetch_fn=scraper.fetch,  # injectable for tests
        rng: random.Random | None = None,
        quiet_check: Callable[[], bool] | None = None,
        next_wait: Callable[[random.Random], float] = scraper.next_wait_seconds,
        on_cycle: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        self.settings = settings
        self.conn = conn
        self.send = send
        self.fetch_fn = fetch_fn
        self.rng = rng or random.Random()
        self.next_wait = next_wait
        self.quiet_check = quiet_check or (
            lambda: in_quiet_hours(
                datetime.now().hour, settings.quiet_start, settings.quiet_end
            )
        )
        # Called after a poll cycle: the dashboard is a snapshot, and the one
        # card on screen should not keep a timestamp from an hour ago.
        self.on_cycle = on_cycle
        self.tasks: dict[str, asyncio.Task] = {}
        self._outbox_task: asyncio.Task | None = None
        self._client: httpx.AsyncClient | None = None

    # ---- lifecycle -------------------------------------------------------

    async def start(self) -> None:
        self._client = scraper.make_client()
        active = watches.list_watches(self.conn)
        for offset, watch in zip(scraper.stagger_offsets(len(active), self.rng), active):
            await self.spawn(watch.name, offset)
        self._outbox_task = asyncio.create_task(self._outbox_loop())

    async def stop(self) -> None:
        for task in list(self.tasks.values()):
            task.cancel()
        if self._outbox_task:
            self._outbox_task.cancel()
        if self._client:
            await self._client.aclose()

    async def spawn(self, name: str, offset: float = 0.0) -> None:
        """Start (or restart) one watch's polling task with a first-cycle offset."""
        old = self.tasks.pop(name, None)
        if old is not None:
            old.cancel()
        self.tasks[name] = asyncio.create_task(self._watch_loop(name, offset))

    async def _watch_loop(self, name: str, offset: float) -> None:
        if offset:
            await asyncio.sleep(offset)
        while True:
            watch = watches.get_watch(self.conn, name)
            if watch is None:
                self.tasks.pop(name, None)
                return  # dropped: task retires silently
            if not watch.paused:
                try:
                    await self.poll_once(watch)
                except asyncio.CancelledError:
                    raise
                except Exception:  # noqa: BLE001 - one bad cycle never kills the watch
                    log.exception("poll failed for %s; continuing", name)
                else:
                    # After the market comes the shortlist: same cycle, one
                    # check at most per car, and never on a failed poll.
                    try:
                        await self.verify_shortlist()
                    except asyncio.CancelledError:
                        raise
                    except Exception:  # noqa: BLE001
                        log.exception("shortlist check failed; continuing")
            await self._after_cycle()
            await asyncio.sleep(self._sleep_seconds())

    async def _after_cycle(self) -> None:
        """Tell the UI a poll landed, so a dashboard can redraw itself."""
        if self.on_cycle is None:
            return
        try:
            await self.on_cycle()
        except Exception:  # noqa: BLE001 - a redraw must never stop polling
            log.exception("post-cycle hook failed; polling continues")

    def _sleep_seconds(self) -> float:
        """How long this cycle sleeps, stretched by how many searches are live.

        The real clock is told the count so several watches share one request
        budget, and every search slows down a little instead of the bot getting
        louder. A test's injected clock keeps its own signature: it already
        knows what it wants to return.
        """
        if self.next_wait is not scraper.next_wait_seconds:
            return self.next_wait(self.rng)
        return self.next_wait(
            self.rng, watches_running=watches.count_watches(self.conn)
        )

    async def on_watch_created(self, watch: watches.Watch) -> None:
        """Immediate baseline scan: newest-3 alerts, the rest seeded silently."""
        try:
            await self.poll_once(watch, baseline=True)
        except Exception:  # noqa: BLE001
            log.exception("baseline poll failed for %s", watch.name)
        await self.spawn(watch.name, scraper.STAGGER_GAP_SECONDS)

    # ---- one poll --------------------------------------------------------

    async def poll_once(self, watch: watches.Watch, baseline: bool = False) -> int:
        """One polite cycle for one watch; returns alerts queued."""
        client = self._client or scraper.make_client()
        try:
            page = await self.fetch_fn(client, watch.url)
        except scraper.FetchError as exc:
            watches.record_health(
                self.conn, watch.name, ok=False, result_count=0, note=str(exc)
            )
            raise
        hash_key = HASH_KEY.format(name=watch.name)
        if store.get_meta(self.conn, hash_key) == page.sha256:
            # Identical HTML, but this search still returns these cars. Refresh
            # the hit clock so the 48 h window means "this search returned it
            # recently" rather than "the page happened to change recently" -
            # otherwise a quiet search's whole pool ages out while it is being
            # polled successfully every ten minutes. No alerts: nothing is new.
            rows = parse_search_page(page.html)
            store.record_watch_hits(
                self.conn, [row.listing_id for row in rows], watch.name
            )
            # An identical page still proves its cars are listed: a shortlisted
            # car marked gone that turns up here was relisted, not deleted.
            store.clear_removed(self.conn, [row.listing_id for row in rows])
            watches.record_health(
                self.conn, watch.name, ok=True, result_count=0, note="unchanged"
            )
            watches.touch_polled(self.conn, watch.name)
            return 0
        store.set_meta(self.conn, hash_key, page.sha256)

        rows = parse_search_page(page.html)
        store.upsert_listings(
            self.conn, rows, category=urlseed.category_from_url(watch.url)
        )
        new_hits = store.record_watch_hits(
            self.conn, [row.listing_id for row in rows], watch.name
        )
        watches.record_health(self.conn, watch.name, ok=True, result_count=len(rows))
        watches.prune_health(self.conn)
        watches.touch_polled(self.conn, watch.name)

        if not rows:
            if watches.should_fire_zero_canary(self.conn, watch.name, 0):
                watches.record_health(
                    self.conn, watch.name, ok=True, result_count=0,
                    note="zero-result canary",
                )
                self._queue_raw(
                    f"meta:zero:{watch.name}",
                    f"\u26a0\ufe0f {watch.name} returned 0 results - posting paused"
                    " or the search URL drifted. Polling continues.",
                )
            return 0

        by_id = {row.listing_id: row for row in rows}
        candidates = [by_id[lid] for lid in new_hits if lid in by_id]
        candidates = [row for row in candidates if self._qualifies(row, watch)]
        if baseline:
            candidates.sort(key=lambda r: (r.year or 0, r.price or 0), reverse=True)
            candidates = candidates[:BASELINE_ALERTS]

        queued = await self._alert_new(watch, candidates)
        known = [
            by_id[lid]
            for lid in by_id
            if lid not in set(new_hits) and self._qualifies(by_id[lid], watch)
        ]
        queued += self._alert_drops(watch, known)  # price cuts on cars we know
        return queued

    @staticmethod
    def _qualifies(row, watch: watches.Watch) -> bool:  # noqa: ANN001 - ListingRow
        if row.price is None:
            return False
        if watch.max_price is not None and row.price > watch.max_price:
            return False
        return True

    async def _alert_new(self, watch: watches.Watch, candidates) -> int:  # noqa: ANN001
        """Detail-fetch the guard-approved rows and queue their cards."""
        if not candidates:
            return 0
        details = await scraper.ensure_details(
            self._client,
            candidates,
            min_price=self.settings.min_price,
            max_price=watch.max_price,
            fetch_fn=self.fetch_fn,
        )
        by_id = {d.listing_id: d for d in details}
        queued = 0
        for row in candidates:
            detail = by_id.get(row.listing_id)
            if detail is None:
                continue  # fetch failed: no miles, card still goes out (v1 rule)
            # Capture first, budget second. A car over the mileage ceiling is
            # still market data; dropping it here is how coverage used to be lost.
            store.update_detail(
                self.conn,
                row.listing_id,
                detail.info,
                photo_url=detail.photo_url,
                html=detail.html,
            )
            if (
                detail.info.miles is not None
                and watch.max_miles is not None
                and detail.info.miles > watch.max_miles
            ):
                continue  # over the mileage budget: never alerted
            queued += self._queue_card(row.listing_id, watch.name, prev_price=None)
        return queued

    def _alert_drops(self, watch: watches.Watch, rows) -> int:  # noqa: ANN001
        """Price cuts on known cars: alert once per distinct previous price."""
        queued = 0
        for row in rows:
            previous = store.prev_price(self.conn, row.listing_id)
            if previous is None or row.price is None or row.price >= previous:
                continue
            if self._queue_card(
                row.listing_id,
                watch.name,
                prev_price=previous,
                channel=f"drop:{previous}",
            ):
                queued += 1
        return queued

    def _queue_card(
        self,
        listing_id: str,
        watch_name: str,
        prev_price: int | None,
        channel: str = "telegram",
    ) -> int:
        listing = store.get_listing(self.conn, listing_id)
        if listing is None:
            return 0
        if listing["status"] == store.STATUS_HIDDEN and channel == "telegram":
            return 0  # triage wins: hidden cars never re-alert
        text, markup = cards.alert_card(
            listing, watch_name, prev_price=prev_price,
            flow=self._flow_for(watch_name),
        )
        payload = json.dumps(
            {"text": text, "markup": markup, "photo": listing.get("photo_url")}
        )
        return 1 if outbox.queue_alert(self.conn, listing_id, channel, payload) else 0

    def _flow_for(self, watch_name: str):
        """The flow whose words an alert should use for this search."""
        watch = watches.get_watch(self.conn, watch_name)
        return flows.for_url(watch.url) if watch else flows.CARS

    def _queue_raw(self, key: str, text: str) -> None:
        outbox.queue_alert(self.conn, key, "telegram", json.dumps({"text": text}))

    # ---- shortlist watch -------------------------------------------------

    async def verify_shortlist(self) -> int:
        """Confirm shortlisted cars that stopped appearing; alert the gone ones.

        Craigslist retires a post by turning its URL into a 404 - the only
        signal a search edit, a quiet page or a failed poll cannot produce.
        So the verdict is a fetch, never a comparison: a shortlisted car can
        drop out of every search and still be for sale.
        """
        due = store.shortlist_stale(
            self.conn,
            older_than_hours=SHORTLIST_SILENT_HOURS,
            recheck_hours=SHORTLIST_RECHECK_HOURS,
        )
        if not due:
            return 0
        client = self._client or scraper.make_client()
        gone = 0
        for index, listing in enumerate(due[:SHORTLIST_MAX_FETCHES]):
            if index:
                await asyncio.sleep(SHORTLIST_GAP_SECONDS)
            try:
                await self.fetch_fn(client, listing["url"])
            except scraper.FetchError as exc:
                if exc.status in scraper.PERMANENT_ERRORS:
                    if store.mark_removed(self.conn, listing["listing_id"]):
                        self._queue_gone(listing)
                        gone += 1
                else:
                    log.info(
                        "shortlist check for %s inconclusive: %s",
                        listing["listing_id"],
                        exc,
                    )
            # Throttle either way: a car that is still live (or a fetch that
            # failed) must not be re-asked on every poll.
            store.note_gone_checked(self.conn, listing["listing_id"])
        return gone

    def _queue_gone(self, listing: dict) -> None:  # noqa: ANN001
        """The one message the shortlist earns: a saved car is not for sale."""
        text, markup = cards.gone_card(listing)
        outbox.queue_alert(
            self.conn,
            f"gone:{listing['listing_id']}",
            "telegram",
            json.dumps({"text": text, "markup": markup}),
        )

    # ---- outbox delivery -------------------------------------------------

    async def deliver_pending(self) -> int:
        """Send every pending alert once, as one message; failures retry.

        A cycle can queue several cars at once and the bot keeps a single
        message, so the batch is delivered as one card instead of a stack where
        only the last would still be visible.
        """
        if self.quiet_check():
            return 0  # quiet hours: hold the outbox until morning
        pending = [
            alert
            for alert in outbox.pending_alerts(self.conn)
            if not outbox.gave_up(self.conn, alert["listing_id"], alert["channel"])
        ]
        if not pending:
            return 0
        payloads = [(alert, self._payload(alert)) for alert in pending]
        try:
            await self.send(**self._batch(payloads))
        except Exception as exc:  # noqa: BLE001 - delivery never crashes the loop
            log.warning("alert delivery failed for %d alert(s): %s", len(payloads), exc)
            for alert, _ in payloads:
                outbox.bump_attempt(self.conn, alert["listing_id"], alert["channel"])
                if outbox.gave_up(self.conn, alert["listing_id"], alert["channel"]):
                    outbox.queue_gave_up_notice(self.conn, alert)
            return 0
        for alert, _ in payloads:
            outbox.mark_sent(self.conn, alert["listing_id"], alert["channel"])
        return len(payloads)

    @staticmethod
    def _payload(alert) -> dict:  # noqa: ANN001
        try:
            payload = json.loads(alert["payload"])
        except json.JSONDecodeError:
            return {"text": str(alert["payload"])}
        return payload if isinstance(payload, dict) else {"text": str(alert["payload"])}

    def _batch(self, payloads) -> dict:  # noqa: ANN001
        """One message per delivery pass: a burst of cars becomes one card."""
        if len(payloads) == 1:
            # Same shape as the digest below: send() takes photo_url, a stored
            # payload calls it photo.
            payload = payloads[0][1]
            return {
                "text": payload.get("text", ""),
                "markup": payload.get("markup"),
                "photo_url": payload.get("photo"),
            }
        cars: list[dict] = []
        notices: list[str] = []
        for alert, payload in payloads:
            listing_id = alert["listing_id"]
            if listing_id.startswith("meta:") or not payload.get("markup"):
                notices.append(payload.get("text", ""))
                continue
            listing = store.get_listing(self.conn, listing_id) or {}
            cars.append(
                {
                    "listing_id": listing_id,
                    "title": listing.get("title"),
                    "price": listing.get("price"),
                    "watch": self._watch_for(listing_id),
                }
            )
        digest_text, markup = cards.alert_digest_card(cars) if cars else ("", None)
        head = "\n\n".join(part for part in notices if part)
        return {
            "text": "\n\n".join(part for part in (head, digest_text) if part),
            "markup": markup,
        }

    def _watch_for(self, listing_id: str) -> str | None:
        row = self.conn.execute(
            "SELECT watch_name FROM watch_hits WHERE listing_id = ?"
            " ORDER BY last_hit_at DESC LIMIT 1",
            (listing_id,),
        ).fetchone()
        return row["watch_name"] if row is not None else None

    async def _outbox_loop(self) -> None:
        while True:
            try:
                await self.deliver_pending()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                log.exception("outbox pass failed; continuing")
            await asyncio.sleep(OUTBOX_INTERVAL)
