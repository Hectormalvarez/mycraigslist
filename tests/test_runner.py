"""T7 acceptance: cycle orchestration, cross-cycle dedupe, watchdog, failure modes."""

import dataclasses
import json
import random
from datetime import datetime
from pathlib import Path

import httpx

from mcraigs import runner, store
from mcraigs.config import SearchConfig, Settings
from mcraigs.parser import ListingRow
from mcraigs.poller import FetchError, FetchResult, content_hash


def make_settings() -> Settings:
    return Settings(
        max_price=9500,
        max_miles=120000,
        search_url="https://x.test/search",
        interval_minutes=10,
        jitter_seconds=0,
        bot_token="TOK",
        chat_id="123456789",
        data_dir=Path("data"),
    )


def make_multi_settings() -> Settings:
    """Two aimed watches: civic (tight budget) and tacoma (loose budget)."""
    return dataclasses.replace(
        make_settings(),
        _searches=(
            SearchConfig(
                name="civic",
                url="https://x.test/civic",
                max_price=8000,
                max_miles=120000,
            ),
            SearchConfig(
                name="tacoma",
                url="https://x.test/tacoma",
                max_price=15000,
                max_miles=180000,
            ),
        ),
    )


def row_html(listing_id: str, title: str, price: str) -> str:
    return (
        f'<li class="cl-static-search-result"><a href="https://x.test/view/d/a/{listing_id}">'
        f'<div class="title">{title}</div><div class="details">'
        f'<div class="price">{price}</div><div class="location">oakland</div>'
        f"</div></a></li>"
    )


def search_page(*rows: str) -> str:
    return "<ul>" + "".join(rows) + "</ul>"


def detail_page(miles: int) -> str:
    return (
        "<html><head><title>2015 car for sale by owner - Oakland, CA - craigslist</title></head>"
        f"<body>odometer: {miles:,} title status: clean"
        '<span class="price">$5,000</span></body></html>'
    )


class FakeFetcher:
    """Maps url -> html (or exception); records every call."""

    def __init__(self) -> None:
        self.pages: dict[str, str] = {}
        self.errors: dict[str, Exception] = {}
        self.calls: dict[str, int] = {}

    def __call__(self, client, url: str, **kwargs) -> FetchResult:
        self.calls[url] = self.calls.get(url, 0) + 1
        if url in self.errors:
            raise self.errors[url]
        html = self.pages[url]
        return FetchResult(
            url=url,
            status_code=200,
            html=html,
            sha256=content_hash(html),
            elapsed_ms=0,
        )


class CountingTelegram:
    def __init__(self) -> None:
        self.posts: list[str] = []

    def client(self) -> httpx.Client:
        outer = self

        def handler(request: httpx.Request) -> httpx.Response:
            outer.posts.append(json.loads(request.content)["text"])
            return httpx.Response(200, json={"ok": True})

        return httpx.Client(transport=httpx.MockTransport(handler))


def setup(tmp_path) -> tuple[object, Settings]:
    return store.connect(tmp_path / "cars.db"), make_settings()


def seed(conn, settings, telegram, fetcher, listing_id="A", miles=80000):
    """Install-day cycle: store the standing inventory silently (no alerts)."""
    fetcher.pages["https://x.test/search"] = search_page(
        row_html(listing_id, "2015 Subaru Outback", "$5,000")
    )
    fetcher.pages[f"https://x.test/view/d/a/{listing_id}"] = detail_page(miles)
    return runner.run_once(conn, settings, telegram.client(), fetch_fn=fetcher)


def test_cycle_alerts_passing_listing_only(tmp_path) -> None:
    fetcher, telegram = FakeFetcher(), CountingTelegram()
    conn, settings = setup(tmp_path)
    seed(conn, settings, telegram, fetcher)

    fetcher.pages["https://x.test/search"] = search_page(
        row_html("A", "2015 Subaru Outback", "$5,000"),
        row_html("B", "2020 truck", "$20,000"),
        row_html("C", "2012 Honda Fit", "$6,500"),
    )
    fetcher.pages["https://x.test/view/d/a/C"] = detail_page(96000)
    stats = runner.run_once(conn, settings, telegram.client(), fetch_fn=fetcher)

    assert stats.alerts == 1
    assert stats.fresh == 2
    assert fetcher.calls.get("https://x.test/view/d/a/B", 0) == 0  # over price: no fetch
    assert len(telegram.posts) == 1
    assert "2012 Honda Fit" in telegram.posts[0]
    assert "$6,500" in telegram.posts[0]
    assert "96,000 mi" in telegram.posts[0]
    assert "owner" in telegram.posts[0]


def test_two_searches_alert_with_own_thresholds_and_labels(tmp_path) -> None:
    fetcher, telegram = FakeFetcher(), CountingTelegram()
    conn, _ = setup(tmp_path)
    settings = make_multi_settings()
    fetcher.pages["https://x.test/civic"] = search_page(
        row_html("A", "2015 Honda Civic", "$7,500")
    )
    fetcher.pages["https://x.test/tacoma"] = search_page(
        row_html("T", "2020 Toyota Tacoma", "$14,000")
    )
    fetcher.pages["https://x.test/view/d/a/A"] = detail_page(96000)
    fetcher.pages["https://x.test/view/d/a/T"] = detail_page(100000)
    runner.run_once(conn, settings, telegram.client(), fetch_fn=fetcher)  # seed

    fetcher.pages["https://x.test/civic"] = search_page(
        row_html("A", "2015 Honda Civic", "$7,500"),
        row_html("C", "2012 Honda Fit", "$7,000"),
    )
    fetcher.pages["https://x.test/view/d/a/C"] = detail_page(96000)
    stats = runner.run_once(conn, settings, telegram.client(), fetch_fn=fetcher)

    assert stats.alerts == 1
    assert len(telegram.posts) == 1
    assert "[civic]" in telegram.posts[0]
    assert "2012 Honda Fit" in telegram.posts[0]
    assert store.get_listing(conn, "C")["search_name"] == "civic"
    assert store.get_listing(conn, "T")["search_name"] == "tacoma"


def test_per_search_thresholds_decide_the_alert(tmp_path) -> None:
    fetcher, telegram = FakeFetcher(), CountingTelegram()
    conn, _ = setup(tmp_path)
    settings = make_multi_settings()
    fetcher.pages["https://x.test/civic"] = search_page(
        row_html("A", "2015 Honda Civic", "$7,500")
    )
    fetcher.pages["https://x.test/tacoma"] = search_page(
        row_html("T", "2020 Toyota Tacoma", "$14,000")
    )
    fetcher.pages["https://x.test/view/d/a/A"] = detail_page(96000)
    fetcher.pages["https://x.test/view/d/a/T"] = detail_page(100000)
    runner.run_once(conn, settings, telegram.client(), fetch_fn=fetcher)  # seed

    # $9,000 fails civic (8000) though it passes the global budget (9500);
    # $12,000 passes only tacoma (15000).
    fetcher.pages["https://x.test/civic"] = search_page(
        row_html("A", "2015 Honda Civic", "$7,500"),
        row_html("X1", "2016 over-budget hatch", "$9,000"),
    )
    fetcher.pages["https://x.test/tacoma"] = search_page(
        row_html("T", "2020 Toyota Tacoma", "$14,000"),
        row_html("X2", "2019 Tacoma trim", "$12,000"),
    )
    fetcher.pages["https://x.test/view/d/a/X2"] = detail_page(60000)
    stats = runner.run_once(conn, settings, telegram.client(), fetch_fn=fetcher)

    assert stats.alerts == 1
    assert "[tacoma]" in telegram.posts[0]
    assert "2019 Tacoma trim" in telegram.posts[0]
    assert fetcher.calls.get("https://x.test/view/d/a/X1", 0) == 0  # civic said no


def test_one_search_failure_does_not_block_the_other(tmp_path) -> None:
    fetcher, telegram = FakeFetcher(), CountingTelegram()
    conn, _ = setup(tmp_path)
    settings = make_multi_settings()
    fetcher.pages["https://x.test/civic"] = search_page(
        row_html("A", "2015 Honda Civic", "$7,500")
    )
    fetcher.pages["https://x.test/tacoma"] = search_page(
        row_html("T", "2020 Toyota Tacoma", "$14,000")
    )
    fetcher.pages["https://x.test/view/d/a/A"] = detail_page(96000)
    fetcher.pages["https://x.test/view/d/a/T"] = detail_page(100000)
    runner.run_once(conn, settings, telegram.client(), fetch_fn=fetcher)  # seed

    fetcher.errors["https://x.test/civic"] = FetchError("403 for civic search")
    fetcher.pages["https://x.test/tacoma"] = search_page(
        row_html("T", "2020 Toyota Tacoma", "$14,000"),
        row_html("Y", "2018 Tacoma SR5", "$13,000"),
    )
    fetcher.pages["https://x.test/view/d/a/Y"] = detail_page(50000)
    stats = runner.run_once(conn, settings, telegram.client(), fetch_fn=fetcher)

    assert stats.error is not None  # civic failed...
    assert stats.alerts == 1  # ...but tacoma still alerted
    assert "[tacoma]" in telegram.posts[0]
    (note,) = conn.execute(
        "SELECT note FROM polls WHERE search_url = 'https://x.test/civic'"
        " ORDER BY rowid DESC LIMIT 1"
    ).fetchone()
    assert "403" in note


def test_overlapping_listing_alerts_once_first_claim(tmp_path) -> None:
    fetcher, telegram = FakeFetcher(), CountingTelegram()
    conn, _ = setup(tmp_path)
    settings = make_multi_settings()
    fetcher.pages["https://x.test/civic"] = search_page(
        row_html("A", "2015 Honda Civic", "$7,500")
    )
    fetcher.pages["https://x.test/tacoma"] = search_page(
        row_html("T", "2020 Toyota Tacoma", "$14,000")
    )
    fetcher.pages["https://x.test/view/d/a/A"] = detail_page(96000)
    fetcher.pages["https://x.test/view/d/a/T"] = detail_page(100000)
    runner.run_once(conn, settings, telegram.client(), fetch_fn=fetcher)  # seed

    # "S" is posted where both watches look; civic runs first in the tuple.
    fetcher.pages["https://x.test/civic"] = search_page(
        row_html("A", "2015 Honda Civic", "$7,500"),
        row_html("S", "2016 Honda Civic Si", "$7,900"),
    )
    fetcher.pages["https://x.test/tacoma"] = search_page(
        row_html("T", "2020 Toyota Tacoma", "$14,000"),
        row_html("S", "2016 Honda Civic Si", "$7,900"),
    )
    fetcher.pages["https://x.test/view/d/a/S"] = detail_page(30000)
    stats = runner.run_once(conn, settings, telegram.client(), fetch_fn=fetcher)

    assert stats.alerts == 1  # one car, one alert
    assert len(telegram.posts) == 1
    assert "[civic]" in telegram.posts[0]  # the first search owns it
    assert store.get_listing(conn, "S")["search_name"] == "civic"
    fetcher, telegram = FakeFetcher(), CountingTelegram()
    conn, settings = setup(tmp_path)
    seed(conn, settings, telegram, fetcher)

    page = search_page(
        row_html("A", "2015 Subaru Outback", "$5,000"),
        row_html("C", "2012 Honda Fit", "$6,500"),
    )
    fetcher.pages["https://x.test/search"] = page
    fetcher.pages["https://x.test/view/d/a/C"] = detail_page(96000)
    runner.run_once(conn, settings, telegram.client(), fetch_fn=fetcher)

    fetcher.pages["https://x.test/search"] = page  # identical: unchanged hash
    stats = runner.run_once(conn, settings, telegram.client(), fetch_fn=fetcher)

    assert stats.changed is False
    assert stats.fresh == 0
    assert stats.alerts == 0
    assert len(telegram.posts) == 1  # only the new-posting alert
    (note,) = conn.execute("SELECT note FROM polls ORDER BY rowid DESC LIMIT 1").fetchone()
    assert note == "unchanged"


def test_detail_says_over_miles_no_alert(tmp_path) -> None:
    fetcher, telegram = FakeFetcher(), CountingTelegram()
    conn, settings = setup(tmp_path)
    seed(conn, settings, telegram, fetcher)

    fetcher.pages["https://x.test/search"] = search_page(
        row_html("A", "2015 Subaru Outback", "$5,000"),
        row_html("C", "2012 Honda Fit", "$6,500"),
    )
    fetcher.pages["https://x.test/view/d/a/C"] = detail_page(500000)
    stats = runner.run_once(conn, settings, telegram.client(), fetch_fn=fetcher)

    assert stats.alerts == 0
    assert telegram.posts == []
    assert store.get_listing(conn, "C")["miles"] == 500000


def test_detail_fetch_failure_still_alerts_with_unknown_miles(tmp_path) -> None:
    fetcher, telegram = FakeFetcher(), CountingTelegram()
    conn, settings = setup(tmp_path)
    seed(conn, settings, telegram, fetcher)

    fetcher.pages["https://x.test/search"] = search_page(
        row_html("A", "2015 Subaru Outback", "$5,000"),
        row_html("C", "2012 Honda Fit", "$6,500"),
    )
    fetcher.errors["https://x.test/view/d/a/C"] = FetchError("network down")
    stats = runner.run_once(conn, settings, telegram.client(), fetch_fn=fetcher)

    assert stats.alerts == 1
    assert "mileage n/a" in telegram.posts[0]


def test_search_fetch_failure_is_logged_not_fatal(tmp_path) -> None:
    fetcher, telegram = FakeFetcher(), CountingTelegram()
    fetcher.errors["https://x.test/search"] = FetchError("403 for search")
    conn, settings = setup(tmp_path)

    stats = runner.run_once(conn, settings, telegram.client(), fetch_fn=fetcher)

    assert stats.error is not None
    assert telegram.posts == []
    (note,) = conn.execute("SELECT note FROM polls").fetchone()
    assert "403" in note


def test_watchdog_fires_once_per_drift_episode(tmp_path) -> None:
    fetcher, telegram = FakeFetcher(), CountingTelegram()
    conn, settings = setup(tmp_path)

    # markup drift = the page CHANGES (new hash) but parses to zero rows
    for cycle in range(runner.WATCHDOG_THRESHOLD):
        fetcher.pages["https://x.test/search"] = f"<html>redesigned v{cycle}</html>"
        runner.run_once(conn, settings, telegram.client(), fetch_fn=fetcher)
    assert len(telegram.posts) == 1  # the meta-alert
    assert "markup may have drifted" in telegram.posts[0]

    fetcher.pages["https://x.test/search"] = "<html>still broken</html>"
    runner.run_once(conn, settings, telegram.client(), fetch_fn=fetcher)
    assert len(telegram.posts) == 1  # streak reset: no repeat screaming


def test_below_gate_listing_files_into_digest(tmp_path) -> None:
    fetcher, telegram = FakeFetcher(), CountingTelegram()
    conn, settings = setup(tmp_path)
    # 31-row seed = reliable pool = the scoring gate engages
    fetcher.pages["https://x.test/search"] = search_page(
        *[row_html(f"s{i}", f"2013 car {i}", f"${3000 + i * 200}") for i in range(31)]
    )
    runner.run_once(conn, settings, telegram.client(), fetch_fn=fetcher)

    fetcher.pages["https://x.test/search"] = search_page(
        *[row_html(f"s{i}", f"2013 car {i}", f"${3000 + i * 200}") for i in range(31)],
        row_html("C", "2012 Honda Fit", "$6,500"),
    )
    fetcher.pages["https://x.test/view/d/a/C"] = detail_page(96000)
    stats = runner.run_once(conn, settings, telegram.client(), fetch_fn=fetcher)

    assert stats.alerts == 0
    assert telegram.posts == []
    items = conn.execute(
        "SELECT listing_id, score FROM digest_items"
    ).fetchall()
    assert len(items) == 1
    assert items[0]["listing_id"] == "C"
    assert items[0]["score"] < settings.scoring.instant_score_threshold


def test_above_gate_listing_pushes_with_score(tmp_path) -> None:
    fetcher, telegram = FakeFetcher(), CountingTelegram()
    conn, settings = setup(tmp_path)
    fetcher.pages["https://x.test/search"] = search_page(
        *[row_html(f"s{i}", f"2013 car {i}", f"${3000 + i * 200}") for i in range(31)]
    )
    runner.run_once(conn, settings, telegram.client(), fetch_fn=fetcher)

    fetcher.pages["https://x.test/search"] = search_page(
        *[row_html(f"s{i}", f"2013 car {i}", f"${3000 + i * 200}") for i in range(31)],
        row_html("D", "2014 Civic one owner", "$3,200"),
    )
    fetcher.pages["https://x.test/view/d/a/D"] = detail_page(96000)
    stats = runner.run_once(conn, settings, telegram.client(), fetch_fn=fetcher)

    assert stats.alerts == 1
    assert len(telegram.posts) == 1
    assert "score" in telegram.posts[0]
    assert conn.execute("SELECT COUNT(*) FROM digest_items").fetchone()[0] == 0


def test_unreliable_pool_pushes_without_score(tmp_path) -> None:
    fetcher, telegram = FakeFetcher(), CountingTelegram()
    conn, settings = setup(tmp_path)
    seed(conn, settings, telegram, fetcher)  # 1 listing: pool unreliable

    fetcher.pages["https://x.test/search"] = search_page(
        row_html("A", "2015 Subaru Outback", "$5,000"),
        row_html("C", "2012 Honda Fit", "$6,500"),
    )
    fetcher.pages["https://x.test/view/d/a/C"] = detail_page(96000)
    stats = runner.run_once(conn, settings, telegram.client(), fetch_fn=fetcher)

    assert stats.alerts == 1  # threshold-only fallback (AC5)
    assert "score" not in telegram.posts[0]


def test_run_loop_survives_unexpected_errors(tmp_path) -> None:
    """Code-review blocker regression: one bad cycle must not kill the loop."""
    settings_file = tmp_path / "settings.toml"
    settings_file.write_text(
        "\n".join(
            [
                "[budget]",
                "max_price = 9500",
                "max_miles = 150000",
                "[craigslist]",
                'search_url = "https://x.test/search"',
                "[polling]",
                "interval_minutes = 1",
                "[telegram]",
                'bot_token = "123456:TESTTOKEN"',
                'chat_id = "123456789"',
                "[server]",
                f'data_dir = "{tmp_path / "data"}"',
            ]
        )
        + "\n"
    )

    calls = {"n": 0}

    def fetch_fn(client, url, **kwargs):  # unexpected, NOT a FetchError
        calls["n"] += 1
        raise RuntimeError("unexpected blow-up")

    def sleep(seconds: float) -> None:
        if calls["n"] >= 2:
            raise KeyboardInterrupt  # stop after proving survival

    runner.run(str(settings_file), sleep=sleep, fetch_fn=fetch_fn)  # must not raise
    assert calls["n"] == 2  # cycle 1 blew up, cycle 2 still ran


def test_sleep_seconds_stays_polite() -> None:
    import dataclasses

    settings = make_settings()
    rng = random.Random(1)
    peak_evening = datetime(2026, 11, 29, 17, 0)
    values = [runner.sleep_seconds(settings, rng, now=peak_evening) for _ in range(50)]
    assert all(600 - 0 <= v <= 601 for v in values)  # 10 min peak cadence

    offpeak_night = datetime(2026, 11, 29, 3, 0)
    values = [
        runner.sleep_seconds(settings, rng, now=offpeak_night) for _ in range(50)
    ]
    assert all(1800 <= v <= 1800.999 for v in values)  # 30 min offpeak cadence

    jittered = dataclasses.replace(settings, jitter_seconds=90)
    values = [
        runner.sleep_seconds(jittered, rng, now=peak_evening) for _ in range(200)
    ]
    assert all(510 <= v <= 690 for v in values)


def test_in_quiet_hours_wraps_midnight() -> None:
    from datetime import datetime as dt

    assert runner.in_quiet_hours(dt(2026, 11, 29, 23, 30), 23, 7) is True
    assert runner.in_quiet_hours(dt(2026, 11, 29, 3, 0), 23, 7) is True
    assert runner.in_quiet_hours(dt(2026, 11, 29, 12, 0), 23, 7) is False
    assert runner.in_quiet_hours(dt(2026, 11, 29, 7, 0), 23, 7) is False  # end exclusive
    assert runner.in_quiet_hours(dt(2026, 11, 29, 12, 0), 9, 9) is False  # disabled


def test_quiet_hours_route_pushes_into_digest(tmp_path) -> None:
    fetcher, telegram = FakeFetcher(), CountingTelegram()
    conn, settings = setup(tmp_path)
    fetcher.pages["https://x.test/search"] = search_page(
        *[row_html(f"s{i}", f"2013 car {i}", f"${3000 + i * 200}") for i in range(31)]
    )
    runner.run_once(conn, settings, telegram.client(), fetch_fn=fetcher)

    fetcher.pages["https://x.test/search"] = search_page(
        *[row_html(f"s{i}", f"2013 car {i}", f"${3000 + i * 200}") for i in range(31)],
        row_html("D", "2014 Civic one owner", "$3,200"),  # would pass the gate
    )
    fetcher.pages["https://x.test/view/d/a/D"] = detail_page(96000)
    stats = runner.run_once(
        conn, settings, telegram.client(), fetch_fn=fetcher, quiet=True
    )

    assert stats.alerts == 0
    assert telegram.posts == []  # quiet: nothing pushes
    items = conn.execute(
        "SELECT listing_id, score FROM digest_items WHERE listing_id = 'D'"
    ).fetchall()
    assert len(items) == 1
    assert items[0]["score"] >= settings.scoring.instant_score_threshold


def test_first_poll_seeds_silently_then_alerts_new_postings(tmp_path) -> None:
    fetcher, telegram = FakeFetcher(), CountingTelegram()
    fetcher.pages["https://x.test/search"] = search_page(
        row_html("A", "2015 Subaru Outback", "$5,000")
    )
    fetcher.pages["https://x.test/view/d/a/A"] = detail_page(80000)
    conn, settings = setup(tmp_path)

    stats = runner.run_once(conn, settings, telegram.client(), fetch_fn=fetcher)
    assert stats.fresh == 1
    assert stats.alerts == 0  # install-day inventory seeds silently
    assert telegram.posts == []
    assert store.get_listing(conn, "A") is not None

    # a genuinely new posting appears next cycle
    fetcher.pages["https://x.test/search"] = search_page(
        row_html("A", "2015 Subaru Outback", "$5,000"),
        row_html("C", "2012 Honda Fit", "$6,500"),
    )
    fetcher.pages["https://x.test/view/d/a/C"] = detail_page(96000)
    stats = runner.run_once(conn, settings, telegram.client(), fetch_fn=fetcher)
    assert stats.alerts == 1
    assert len(telegram.posts) == 1
    assert "2012 Honda Fit" in telegram.posts[0]



def tg_drain_client(batches: list[list[dict]]):
    """getUpdates returns batches in order (empty after exhaustion); records offsets and send texts."""
    calls = {"n": 0}
    offsets: list[str] = []
    sent: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/getUpdates"):
            offsets.append(str(request.url.params["offset"]))
            index = calls["n"]
            calls["n"] += 1
            batch = batches[index] if index < len(batches) else []
            return httpx.Response(200, json={"ok": True, "result": batch})
        sent.append(json.loads(request.content)["text"])
        return httpx.Response(200, json={"ok": True})

    return httpx.Client(transport=httpx.MockTransport(handler)), sent, offsets


def seeded_conn(tmp_path):
    conn = store.connect(tmp_path / "cars.db")
    store.upsert_listings(
        conn,
        [
            ListingRow(
                listing_id="A",
                title="2015 Honda Civic",
                url="https://x.test/view/d/a/A",
                price=8000,
                location="oakland",
                year=2015,
            )
        ],
    )
    return conn


def test_owner_command_gets_answer_and_offset_persists(tmp_path) -> None:
    conn = seeded_conn(tmp_path)
    client, sent, offsets = tg_drain_client(
        [[{"update_id": 5, "message": {"chat": {"id": 123456789}, "text": "/stats"}}]]
    )
    runner._handle_commands(conn, make_settings(), client)
    assert len(sent) == 1
    assert "listings collected" in sent[0]
    assert offsets == ["0"]
    assert store.get_state(conn, runner.OFFSET_KEY) == "6"

    runner._handle_commands(conn, make_settings(), client)
    assert offsets[-1] == "6"  # resume point: no replay after restart
    assert len(sent) == 1


def test_strangers_are_ignored_ac5(tmp_path) -> None:
    conn = seeded_conn(tmp_path)
    client, sent, _ = tg_drain_client(
        [
            [
                {"update_id": 1, "message": {"chat": {"id": 999}, "text": "/stats"}},
                {
                    "update_id": 2,
                    "message": {"chat": {"id": 123456789}, "text": "/stats"},
                },
            ]
        ]
    )
    runner._handle_commands(conn, make_settings(), client)
    assert len(sent) == 1  # exactly one reply: the owner's


def test_unknown_command_gets_usage_reply(tmp_path) -> None:
    conn = seeded_conn(tmp_path)
    client, sent, _ = tg_drain_client(
        [[{"update_id": 3, "message": {"chat": {"id": 123456789}, "text": "/help"}}]]
    )
    runner._handle_commands(conn, make_settings(), client)
    assert sent == [runner.USAGE_REPLY]


def test_plain_text_gets_no_reply(tmp_path) -> None:
    conn = seeded_conn(tmp_path)
    client, sent, _ = tg_drain_client(
        [[{"update_id": 4, "message": {"chat": {"id": 123456789}, "text": "hello bot"}}]]
    )
    runner._handle_commands(conn, make_settings(), client)
    assert sent == []


def test_pricecuts_and_stale_dispatch(tmp_path) -> None:
    conn = seeded_conn(tmp_path)
    client, sent, _ = tg_drain_client(
        [
            [
                {
                    "update_id": 7,
                    "message": {"chat": {"id": 123456789}, "text": "/pricecuts"},
                },
                {
                    "update_id": 8,
                    "message": {"chat": {"id": 123456789}, "text": "/STALE"},
                },
            ]
        ]
    )
    runner._handle_commands(conn, make_settings(), client)
    assert len(sent) == 2
    assert "price cut" in sent[0]
    assert "still listed" in sent[1]


def test_command_argument_filters_the_view(tmp_path) -> None:
    conn = seeded_conn(tmp_path)
    store.upsert_listings(
        conn,
        [
            ListingRow(
                listing_id="T2",
                title="2020 Toyota Tacoma",
                url="https://x.test/view/d/a/T2",
                price=14000,
                location="oakland",
                year=2020,
            )
        ],
        search_name="tacoma",
    )

    client, sent, _ = tg_drain_client(
        [[{"update_id": 9, "message": {"chat": {"id": 123456789}, "text": "/stats tacoma"}}]]
    )
    runner._handle_commands(conn, make_settings(), client)
    assert len(sent) == 1
    assert "1 listings collected" in sent[0]  # only the tacoma-owned row

    client, sent, _ = tg_drain_client(
        [[{"update_id": 10, "message": {"chat": {"id": 123456789}, "text": "/stats"}}]]
    )
    runner._handle_commands(conn, make_settings(), client)
    assert "2 listings collected" in sent[0]  # bare command still sees everything


def test_wait_with_ticks_slices_and_swallows_tick_errors() -> None:
    naps: list[float] = []
    ticks = {"n": 0}

    def fake_sleep(seconds: float) -> None:
        naps.append(seconds)

    def bad_tick() -> None:
        ticks["n"] += 1
        raise RuntimeError("boom")

    runner.wait_with_ticks(95.0, fake_sleep, bad_tick)
    assert naps == [30.0, 30.0, 30.0, 5.0]
    assert ticks["n"] == 4


def test_wait_with_ticks_zero_total_does_nothing() -> None:
    naps: list[float] = []
    ticks = {"n": 0}

    def fake_sleep(seconds: float) -> None:
        naps.append(seconds)

    def tick() -> None:
        ticks["n"] += 1

    runner.wait_with_ticks(0.0, fake_sleep, tick)
    assert naps == []
    assert ticks["n"] == 0


def test_detail_read_records_market_age_dates(tmp_path) -> None:
    conn = store.connect(tmp_path / "cars.db")
    # a pre-seeded pool makes the next poll non-first, so new listings get
    # considered (and their detail page fetched) instead of silently seeded
    store.upsert_listings(
        conn,
        [
            ListingRow(
                listing_id="PRE",
                title="2015 Honda Prelude",
                url="https://x.test/view/d/a/PRE",
                price=7000,
                location="oakland",
                year=2015,
            )
        ],
    )
    settings = make_settings()
    fetcher = FakeFetcher()
    fetcher.pages[settings.search_url] = search_page(
        row_html("TOKD", "2015 Honda Civic", "$8,000")
    )
    fetcher.pages["https://x.test/view/d/a/TOKD"] = (
        "<html><head><title>2015 Honda Civic</title></head><body>"
        "odometer: 90,000 title status: clean"
        '<span class="price">$8,000</span>'
        '<p class="postinginfo reveal">posted: '
        '<time class="date timeago" datetime="2026-11-18T10:00:00-0800">'
        "2026-11-18 10:00</time></p>"
        '<p class="postinginfo reveal">updated: '
        '<time class="date timeago" datetime="2026-11-24T09:00:00-0800">'
        "2026-11-24 09:00</time></p>"
        "</body></html>"
    )
    ok_client = httpx.Client(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(200, json={"ok": True})
        )
    )
    runner.run_once(conn, settings, ok_client, fetch_fn=fetcher, quiet=True)
    (posted, updated) = conn.execute(
        "SELECT posted_at, updated_at FROM listings WHERE listing_id = 'TOKD'"
    ).fetchone()
    assert posted == "2026-11-18T10:00:00-0800"
    assert updated == "2026-11-24T09:00:00-0800"
    (html,) = conn.execute(
        "SELECT detail_html FROM listings WHERE listing_id = 'TOKD'"
    ).fetchone()
    assert html is not None and "odometer" in html


def dated_detail_page(day: str) -> str:
    return (
        "<html><head><title>old car for sale by owner - town - craigslist</title></head><body>"
        "odometer: 120,000 title status: clean"
        '<p class="postinginfo reveal">posted: '
        f'<time class="date timeago" datetime="2026-11-{day}T10:00:00-0800">'
        f"2026-11-{day} 10:00</time></p>"
        "</body></html>"
    )


def seed_backlog(tmp_path, count: int = 3):
    conn = store.connect(tmp_path / "cars.db")
    for i in range(1, count + 1):
        store.upsert_listings(
            conn,
            [
                ListingRow(
                    listing_id=f"PRE{i}",
                    title=f"2015 car {i}",
                    url=f"https://x.test/view/d/a/PRE{i}",
                    price=7000,
                    location="oakland",
                    year=2015,
                )
            ],
        )
    for i, hour in enumerate(("21", "22", "23"), start=1):
        conn.execute(
            "UPDATE listings SET first_seen = ? WHERE listing_id = ?",
            (f"2026-11-29T{hour}:00:00+00:00", f"PRE{i}"),
        )
    conn.commit()
    return conn


def test_backfill_fills_two_oldest_per_cycle(tmp_path) -> None:
    conn = seed_backlog(tmp_path)
    settings = make_settings()
    fetcher = FakeFetcher()
    fetcher.pages[settings.search_url] = search_page()  # quiet search page
    fetcher.pages["https://x.test/view/d/a/PRE1"] = dated_detail_page("10")
    fetcher.pages["https://x.test/view/d/a/PRE2"] = dated_detail_page("12")
    # PRE3 has no page: an unexpected fetch error must skip, not crash
    ok_client = httpx.Client(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(200, json={"ok": True})
        )
    )
    stats = runner.run_once(conn, settings, ok_client, fetch_fn=fetcher, quiet=True)
    assert stats.backfilled == 2  # the cap holds even with 3 in the backlog
    rows = {
        r["listing_id"]: r["posted_at"]
        for r in conn.execute("SELECT listing_id, posted_at FROM listings")
    }
    assert rows["PRE1"] == "2026-11-10T10:00:00-0800"  # oldest first
    assert rows["PRE2"] == "2026-11-12T10:00:00-0800"
    assert rows["PRE3"] is None  # waits for a later cycle
    (miles, seller) = conn.execute(
        "SELECT miles, seller_type FROM listings WHERE listing_id = 'PRE1'"
    ).fetchone()
    assert miles == 120000  # the same re-fetch fills the whole fact set
    assert seller == "owner"


def test_backfill_marks_permanently_gone_listings_removed(tmp_path) -> None:
    conn = seed_backlog(tmp_path)
    settings = make_settings()
    fetcher = FakeFetcher()
    fetcher.pages[settings.search_url] = search_page()
    fetcher.errors["https://x.test/view/d/a/PRE1"] = FetchError(
        "404 for https://x.test/view/d/a/PRE1 - not retrying", status=404
    )
    fetcher.pages["https://x.test/view/d/a/PRE2"] = dated_detail_page("12")
    ok_client = httpx.Client(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(200, json={"ok": True})
        )
    )
    stats = runner.run_once(conn, settings, ok_client, fetch_fn=fetcher, quiet=True)
    assert stats.backfilled == 1
    (removed, posted) = conn.execute(
        "SELECT removed_at, posted_at FROM listings WHERE listing_id = 'PRE1'"
    ).fetchone()
    assert removed is not None  # gone listings leave the backlog
    assert posted is None


def test_backfill_skips_transient_failures(tmp_path) -> None:
    conn = seed_backlog(tmp_path)
    settings = make_settings()
    fetcher = FakeFetcher()
    fetcher.pages[settings.search_url] = search_page()
    fetcher.errors["https://x.test/view/d/a/PRE1"] = FetchError(
        "giving up on https://x.test/view/d/a/PRE1 after 3 attempts: 503"
    )
    fetcher.pages["https://x.test/view/d/a/PRE2"] = dated_detail_page("12")
    ok_client = httpx.Client(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(200, json={"ok": True})
        )
    )
    stats = runner.run_once(conn, settings, ok_client, fetch_fn=fetcher, quiet=True)
    assert stats.backfilled == 1
    (removed, posted) = conn.execute(
        "SELECT removed_at, posted_at FROM listings WHERE listing_id = 'PRE1'"
    ).fetchone()
    assert removed is None  # transient: retried on a later cycle, not removed
    assert posted is None
