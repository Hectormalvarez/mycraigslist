"""US-007R M5: watch manager — baseline, alerts, drops, canary, outbox, pausing."""

import asyncio

from mcraigs.parser import ListingRow
from mcraigs.v2 import manager as manager_mod
from mcraigs.v2 import outbox, scraper, store, watches
from mcraigs.v2.settings import Settings


def row_html(listing_id: str, title: str, price: str) -> str:
    return (
        f'<li class="cl-static-search-result"><a href="https://x.test/view/d/a/{listing_id}">'
        f'<div class="title">{title}</div><div class="details">'
        f'<div class="price">{price}</div><div class="location">oakland</div>'
        f"</div></a></li>"
    )


def search_page(*rows: str) -> str:
    return "<ul>" + "".join(rows) + "</ul>"


def detail_html(miles: int, og: str | None = None) -> str:
    og_tag = f'<meta property="og:image" content="{og}">' if og else ""
    return (
        "<html><head><title>2015 car for sale by owner - Oakland</title>"
        f"{og_tag}</head><body>odometer: {miles:,} title status: clean"
        '<span class="price">$5,000</span></body></html>'
    )


class FakeFetch:
    def __init__(self) -> None:
        self.pages: dict[str, str] = {}
        self.calls: dict[str, int] = {}

    async def __call__(self, client, url: str, **kwargs):
        self.calls[url] = self.calls.get(url, 0) + 1
        html = self.pages[url]
        return scraper.FetchResult(
            url=url,
            status_code=200,
            html=html,
            sha256=scraper.content_hash(html),
            elapsed_ms=0,
        )


class Recorder:
    def __init__(self) -> None:
        self.sent: list[dict] = []
        self.fail = False

    async def __call__(self, text, markup=None, photo_url=None):
        if self.fail:
            raise RuntimeError("telegram down")
        self.sent.append({"text": text, "markup": markup, "photo": photo_url})


def setup(tmp_path):
    conn = store.connect(tmp_path / "cars.db")
    settings = Settings(bot_token="t", chat_id="42", data_dir=tmp_path, min_price=1500)
    fake, rec = FakeFetch(), Recorder()
    mgr = manager_mod.WatchManager(
        settings,
        conn,
        rec,
        fetch_fn=fake,
        quiet_check=lambda: False,
        next_wait=lambda rng: 0.005,
    )
    return conn, fake, rec, mgr


def new_watch(conn, name="civic", max_price=9500, max_miles=120000):
    watches.upsert_watch(conn, name, f"https://x.test/{name}", max_price, max_miles)
    return watches.get_watch(conn, name)


def six_cars(fake: FakeFetch) -> None:
    rows = []
    for i in range(6):
        lid = f"S{i}"
        rows.append(row_html(lid, f"{2010 + i} car {i}", "$5,000"))
        fake.pages[f"https://x.test/view/d/a/{lid}"] = detail_html(90000 + i)
    fake.pages["https://x.test/civic"] = search_page(*rows)


def test_baseline_alerts_newest_three_and_seeds_the_rest(tmp_path):
    conn, fake, rec, mgr = setup(tmp_path)
    watch = new_watch(conn)
    six_cars(fake)

    async def run():
        queued = await mgr.poll_once(watch, baseline=True)
        assert queued == 3  # newest-3 feedback burst
        await mgr.deliver_pending()
        assert len(rec.sent) == 1  # the burst is one card, not three
        digest = rec.sent[0]
        assert "3 new cars" in digest["text"] and "civic" in digest["text"]
        assert "2015 car 5" in digest["text"]  # newest first
        rows = digest["markup"]["inline_keyboard"]
        # every car in the burst stays one tap from its own card
        assert [row[0]["callback_data"] for row in rows[:-1]] == [
            "al:S5",
            "al:S4",
            "al:S3",
        ]
        assert store.count_for_watch(conn, "civic") == 6  # every car seeded silently

    asyncio.run(run())


def test_second_cycle_alerts_only_the_new_listing_with_photo(tmp_path):
    conn, fake, rec, mgr = setup(tmp_path)
    watch = new_watch(conn)
    six_cars(fake)

    async def run():
        await mgr.poll_once(watch, baseline=True)
        await mgr.deliver_pending()
        baseline_sends = len(rec.sent)

        fake.pages["https://x.test/civic"] = search_page(
            *[row_html(f"S{i}", f"{2010 + i} car {i}", "$5,000") for i in range(6)],
            row_html("NEW1", "2014 brand new listing", "$6,000"),
        )
        fake.pages["https://x.test/view/d/a/NEW1"] = detail_html(
            80000, og="https://img.test/x.jpg"
        )
        queued = await mgr.poll_once(watch)
        assert queued == 1
        await mgr.deliver_pending()
        assert len(rec.sent) == baseline_sends + 1
        assert "brand new listing" in rec.sent[-1]["text"]
        assert rec.sent[-1]["photo"] == "https://img.test/x.jpg"

    asyncio.run(run())


def test_hidden_listing_is_never_requeued(tmp_path):
    conn, fake, rec, mgr = setup(tmp_path)
    new_watch(conn)
    store.upsert_listings(
        conn,
        [ListingRow(listing_id="H1", title="2015 hidden car", url="https://x.test/h1", price=5000)],
    )
    store.set_listing_status(conn, "H1", store.STATUS_HIDDEN)
    assert mgr._queue_card("H1", "civic", prev_price=None) == 0  # triage wins
    assert mgr._queue_card("H1", "civic", prev_price=9000, channel="drop:9000") == 1
    # ...drops still notify (a cut on a hidden car is fresh information)


def test_price_drop_alerts_once_with_badge(tmp_path):
    conn, fake, rec, mgr = setup(tmp_path)
    watch = new_watch(conn)
    fake.pages["https://x.test/civic"] = search_page(
        row_html("D1", "2015 honda civic", "$9,000")
    )
    fake.pages["https://x.test/view/d/a/D1"] = detail_html(90000)

    async def run():
        await mgr.poll_once(watch)
        await mgr.deliver_pending()
        assert len(rec.sent) == 1  # initial alert

        fake.pages["https://x.test/civic"] = search_page(
            row_html("D1", "2015 honda civic", "$8,000")  # the cut
        )
        queued = await mgr.poll_once(watch)
        assert queued == 1
        await mgr.deliver_pending()
        assert "-$1,000 drop" in rec.sent[-1]["text"]

        fake.pages["https://x.test/civic"] = search_page(
            row_html("D1", "2015 honda civic", "$8,000"),
            row_html("D2", "2011 filler", "$4,000"),  # bust the page hash
        )
        fake.pages["https://x.test/view/d/a/D2"] = detail_html(120000)
        await mgr.deliver_pending()
        before = len(rec.sent)
        queued = await mgr.poll_once(watch)
        await mgr.deliver_pending()
        assert queued == 1  # only the new D2 car; the repeated cut is deduped
        assert len(rec.sent) == before + 1
        assert "filler" in rec.sent[-1]["text"]

    asyncio.run(run())


def test_zero_result_canary_fires_once(tmp_path):
    conn, fake, rec, mgr = setup(tmp_path)
    watch = new_watch(conn)
    watches.record_health(conn, "civic", ok=True, result_count=12)  # healthy history
    fake.pages["https://x.test/civic"] = search_page()

    async def run():
        await mgr.poll_once(watch)
        pending = [a for a in outbox.pending_alerts(conn) if a["listing_id"] == "meta:zero:civic"]
        assert len(pending) == 1

        fake.pages["https://x.test/civic"] = "<ul> </ul>"  # new hash, still empty
        await mgr.poll_once(watch)
        pending = [a for a in outbox.pending_alerts(conn) if a["listing_id"] == "meta:zero:civic"]
        assert len(pending) == 1  # deduped: one canary per episode

    asyncio.run(run())


def test_outbox_failure_retries_then_gives_up(tmp_path):
    conn, fake, rec, mgr = setup(tmp_path)
    outbox.queue_alert(conn, "A", "telegram", '{"text": "car A"}')
    for _ in range(outbox.ALERT_MAX_ATTEMPTS - 1):
        outbox.bump_attempt(conn, "A", "telegram")
    rec.fail = True

    async def run():
        assert await mgr.deliver_pending() == 0  # last attempt fails
        keys = {alert["listing_id"] for alert in outbox.pending_alerts(conn)}
        assert "meta:gave-up:A" in keys  # never vanishes silently

    asyncio.run(run())


def test_paused_watch_is_not_polled(tmp_path):
    conn, fake, rec, mgr = setup(tmp_path)
    watch = new_watch(conn)
    watches.set_paused(conn, watch.name, True)
    six_cars(fake)

    async def run():
        await mgr.spawn(watch.name, 0)
        await asyncio.sleep(0.06)  # several cadence ticks at 5ms
        assert fake.calls.get("https://x.test/civic", 0) == 0
        await mgr.stop()

    asyncio.run(run())


def test_unchanged_page_is_skipped(tmp_path):
    conn, fake, rec, mgr = setup(tmp_path)
    watch = new_watch(conn)
    six_cars(fake)

    async def run():
        await mgr.poll_once(watch, baseline=True)
        queued = await mgr.poll_once(watch)  # identical page
        assert queued == 0
        (note,) = conn.execute(
            "SELECT note FROM poll_health ORDER BY id DESC LIMIT 1"
        ).fetchone()
        assert note == "unchanged"

    asyncio.run(run())



def test_an_unchanged_poll_still_refreshes_the_hit_clock(tmp_path):
    """The 48 h window must mean "this search returned it", not "HTML changed".

    A quiet search returns the same page for hours. If the hit clock only moved
    when the page changed, its whole pool would age out while every poll was
    succeeding.
    """
    conn, fake, rec, mgr = setup(tmp_path)
    watch = new_watch(conn)
    six_cars(fake)

    async def run():
        await mgr.poll_once(watch, baseline=True)
        older = "2020-01-01T00:00:00+00:00"
        conn.execute("UPDATE watch_hits SET last_hit_at = ?", (older,))
        conn.commit()

        queued = await mgr.poll_once(watch)  # identical page, zero alerts
        assert queued == 0
        stamps = {
            row[0]
            for row in conn.execute(
                "SELECT last_hit_at FROM watch_hits WHERE watch_name = ?", (watch.name,)
            )
        }
        assert stamps != {older}  # every hit was refreshed by the quiet poll

    asyncio.run(run())
