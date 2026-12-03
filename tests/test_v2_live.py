"""ADR-014: one live message per chat, and the dashboard it opens on."""

import asyncio
import json
import time
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from telegram.error import BadRequest

from mcraigs.v2 import cards, live, market, store, urlseed, watches
from mcraigs.v2.manager import WatchManager
from mcraigs.v2 import settings as settings_mod
from mcraigs.v2.telegram_ui import Bridge

MINIMAL = '[telegram]\nbot_token = "123:TOK"\nchat_id = "42"\n'


class Message:
    def __init__(self, message_id: int) -> None:
        self.message_id = message_id


class Bot:
    """The slice of telegram.Bot that LiveMessage and the bridge touch."""

    def __init__(self, fail_edit=None, fail_photo: bool = False) -> None:
        self.sent: list[dict] = []
        self.edits: list[dict] = []
        self.photos: list[dict] = []
        self.deleted: list[int] = []
        self.fail_edit = fail_edit
        self.fail_photo = fail_photo
        self.photo_ids: set[int] = set()  # Telegram: no text in these
        self._next = 100

    def _id(self) -> int:
        self._next += 1
        return self._next

    async def send_message(self, **kwargs):
        self.sent.append(kwargs)
        message_id = self._id()
        RENDERED[message_id] = {
            "text": kwargs["text"],
            "markup": kwargs.get("reply_markup"),
        }
        return Message(message_id)

    async def edit_message_text(self, **kwargs):
        if self.fail_edit is not None:
            raise self.fail_edit
        if kwargs["message_id"] in self.photo_ids:
            raise BadRequest("There is no text in the message to edit")
        self.edits.append(kwargs)
        RENDERED[kwargs["message_id"]] = {
            "text": kwargs["text"],
            "markup": kwargs.get("reply_markup"),
        }
        return Message(kwargs["message_id"])

    async def send_photo(self, **kwargs):
        if self.fail_photo:
            raise RuntimeError("telegram cannot fetch the image")
        self.photos.append(kwargs)
        message_id = self._id()
        self.photo_ids.add(message_id)
        RENDERED[message_id] = {
            "text": kwargs.get("caption"),
            "markup": kwargs.get("reply_markup"),
        }
        return Message(message_id)

    async def delete_message(self, **kwargs):
        self.deleted.append(kwargs["message_id"])
        self.photo_ids.discard(kwargs["message_id"])


class Query:
    """The slice of telegram.CallbackQuery the bridge touches.

    `text` and `markup` read what the *bot* last drew into this message, not a
    copy the fake keeps: the bridge renders through the one live message, so the
    only honest source for "what is on screen" is what Telegram was told.
    """

    def __init__(self, message_id: int = 500, text: str = "") -> None:
        self._text, self.answers = text, []
        self.message = Message(message_id)

    @property
    def text(self):
        return RENDERED.get(self.message.message_id, {}).get("text", self._text)

    @property
    def markup(self):
        return RENDERED.get(self.message.message_id, {}).get("markup")

    async def edit_message_text(self, text, reply_markup=None, parse_mode=None):
        self._text = text
        RENDERED[self.message.message_id] = {"text": text, "markup": reply_markup}

    async def answer(self, *args, **kwargs):
        self.answers.append(args[0] if args else "")


class Chat:
    def __init__(self, chat_id: int) -> None:
        self.id = chat_id


class Update:
    def __init__(self, chat_id: int = 42) -> None:
        self.effective_chat = Chat(chat_id)


class Context:
    def __init__(self, bot: Bot) -> None:
        self.bot = bot


def seed_listing(conn, listing_id="c1", title="2012 Honda Civic", price=6000) -> None:
    now = store.utcnow_iso()
    conn.execute(
        "INSERT INTO listings (listing_id, first_seen, last_seen, title, price,"
        " miles, location, url, year, raw_json) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (listing_id, now, now, title, price, 100000, "austin",
         f"https://x.test/{listing_id}", 2012, "{}"),
    )
    conn.execute(
        "INSERT INTO watch_hits (listing_id, watch_name, first_hit_at, last_hit_at)"
        " VALUES (?,?,?,?)",
        (listing_id, "civic", now, now),
    )
    conn.commit()


RENDERED: dict[int, dict] = {}  # message_id -> the card last drawn there


async def _never_fetch(*args, **kwargs):
    raise AssertionError("a poll must not run in these tests")


def _write_settings(tmp_path):
    path = tmp_path / "settings.toml"
    if not path.exists():
        path.write_text(MINIMAL)
    return path


def make_bridge(tmp_path):
    settings = settings_mod.load_settings(_write_settings(tmp_path))
    conn = store.connect(tmp_path / "cars.db")
    RENDERED.clear()  # each test starts with an empty chat
    bridge = Bridge(settings, conn)
    bot = Bot()
    bridge.live.bot = bot  # _post_init does this when the app starts
    return bridge, conn, bot


# ---- the anchor ----------------------------------------------------------


def test_first_card_is_sent_and_remembered_in_the_store(tmp_path):
    conn = store.connect(tmp_path / "cars.db")
    bot = Bot()
    anchor = live.LiveMessage(bot, 42, conn)
    asyncio.run(anchor.show("hello", {"inline_keyboard": []}))

    assert [m["text"] for m in bot.sent] == ["hello"]
    assert store.get_meta(conn, live.ANCHOR_KEY) == str(anchor.message_id)
    # A restart reads the anchor back instead of posting a second greeting.
    assert live.LiveMessage(Bot(), 42, conn).message_id == anchor.message_id


def test_the_second_card_edits_the_first_instead_of_stacking(tmp_path):
    conn = store.connect(tmp_path / "cars.db")
    bot = Bot()
    anchor = live.LiveMessage(bot, 42, conn)
    asyncio.run(anchor.show("one"))
    first = anchor.message_id

    asyncio.run(anchor.show("two", parse_mode="HTML"))

    assert len(bot.sent) == 1  # still exactly one message
    assert len(bot.edits) == 1
    assert bot.edits[0]["message_id"] == first
    assert bot.edits[0]["text"] == "two" and bot.edits[0]["parse_mode"] == "HTML"


def test_an_unchanged_card_is_not_an_error(tmp_path):
    conn = store.connect(tmp_path / "cars.db")
    bot = Bot()
    anchor = live.LiveMessage(bot, 42, conn)
    asyncio.run(anchor.show("same"))
    bot.fail_edit = BadRequest("Message is not modified: identical content")

    asyncio.run(anchor.show("same", {"inline_keyboard": []}))

    assert len(bot.sent) == 1  # not re-posted, not deleted
    assert bot.deleted == []
    assert anchor.message_id is not None


def test_a_deleted_anchor_is_replaced_and_readopted(tmp_path):
    conn = store.connect(tmp_path / "cars.db")
    bot = Bot()
    anchor = live.LiveMessage(bot, 42, conn)
    asyncio.run(anchor.show("one"))
    first = anchor.message_id
    bot.fail_edit = BadRequest("Message to edit not found")

    asyncio.run(anchor.show("two"))

    assert len(bot.sent) == 2
    assert anchor.message_id != first
    assert store.get_meta(conn, live.ANCHOR_KEY) == str(anchor.message_id)


def test_a_photo_card_replaces_the_text_card_it_grows_out_of(tmp_path):
    conn = store.connect(tmp_path / "cars.db")
    bot = Bot()
    anchor = live.LiveMessage(bot, 42, conn)
    asyncio.run(anchor.show("text card"))
    first = anchor.message_id

    asyncio.run(anchor.show("car card", photo_url="https://img.test/x.jpg"))

    assert bot.photos and bot.deleted == [first]
    assert anchor.message_id != first


def test_a_blocked_photo_falls_back_to_the_text_card(tmp_path):
    conn = store.connect(tmp_path / "cars.db")
    bot = Bot(fail_photo=True)
    anchor = live.LiveMessage(bot, 42, conn)

    asyncio.run(anchor.show("car card", photo_url="https://img.test/x.jpg"))

    assert bot.photos == [] and [m["text"] for m in bot.sent] == ["car card"]


def test_tapping_an_older_message_makes_it_the_anchor(tmp_path):
    conn = store.connect(tmp_path / "cars.db")
    anchor = live.LiveMessage(Bot(), 42, conn)
    anchor.adopt(777)
    assert anchor.message_id == 777
    assert store.get_meta(conn, live.ANCHOR_KEY) == "777"


# ---- home ----------------------------------------------------------------


def test_home_is_a_dashboard_with_every_way_in(tmp_path):
    bridge, conn, _ = make_bridge(tmp_path)
    watches.upsert_watch(
        conn, "civic", "https://x.test/s?query=honda+civic&purveyor=owner", 8000, 140000
    )
    seed_listing(conn)

    text, markup = bridge._home_view()
    assert text.startswith("\U0001f3e0")
    assert "1 in budget" in text and "1 added today" in text
    assert "honda civic" in text and "owner" in text
    callbacks = [b["callback_data"] for row in markup["inline_keyboard"] for b in row]
    assert "mk:civic:overview" in callbacks
    assert {"wk:home", "hm:shortlist", "hm:add"} <= set(callbacks)
    assert all(len(cb.encode("utf-8")) <= 64 for cb in callbacks)


def test_home_with_no_searches_still_explains_itself(tmp_path):
    bridge, _, _ = make_bridge(tmp_path)
    text, markup = bridge._home_view()
    assert "No searches yet" in text
    callbacks = [b["callback_data"] for row in markup["inline_keyboard"] for b in row]
    assert "hm:add" in callbacks


def test_home_counts_come_from_the_store(tmp_path):
    bridge, conn, _ = make_bridge(tmp_path)
    seed_listing(conn)
    conn.execute("UPDATE listings SET status = ?", (store.STATUS_SHORTLISTED,))
    conn.commit()

    stats = market.home_stats(conn)
    assert stats["shortlisted"] == 1 and stats["added_today"] == 1
    assert stats["last_poll_age"] is None  # no poll yet: never a fake number


def test_a_command_answers_in_the_live_message_not_a_new_one(tmp_path):
    bridge, conn, bot = make_bridge(tmp_path)
    watches.upsert_watch(conn, "civic", "https://x.test/c", 12000, 140000)

    asyncio.run(bridge.cmd_home(Update(), Context(bot)))
    asyncio.run(bridge.cmd_home(Update(), Context(bot)))

    assert len(bot.sent) == 1  # the dashboard, once
    assert len(bot.edits) == 1  # the second /home rewrote it
    assert "\U0001f3e0" in bot.sent[0]["text"]


def test_the_dashboard_buttons_edit_in_place(tmp_path):
    bridge, conn, _ = make_bridge(tmp_path)
    seed_listing(conn)

    shortlist = Query()
    asyncio.run(bridge._home_callback(shortlist, "shortlist"))
    assert shortlist.markup["inline_keyboard"][0][0]["callback_data"] == "hm:home"

    add = Query()
    asyncio.run(bridge._home_callback(add, "add"))
    assert "pasted Craigslist search URL" in add.text  # how to add a search
    assert add.markup["inline_keyboard"][0][0]["callback_data"] == "hm:home"

    home = Query()
    asyncio.run(bridge._home_callback(home, "home"))
    assert home.text.startswith("\U0001f3e0")


def test_a_digest_row_opens_that_cars_card(tmp_path):
    bridge, conn, _ = make_bridge(tmp_path)
    seed_listing(conn)
    payload = {"text": "2012 Honda Civic - $6,000", "markup": cards.home_only()}
    conn.execute(
        "INSERT INTO alerts (listing_id, channel, status, payload) VALUES (?,?,?,?)",
        ("c1", "telegram", "sent", json.dumps(payload)),
    )
    conn.commit()

    query = Query()
    asyncio.run(bridge._alert_callback(query, "c1"))
    assert query.text == payload["text"]

    missing = Query()
    asyncio.run(bridge._alert_callback(missing, "nope"))
    assert missing.answers == ["That car is no longer in the alert log."]


# ---- timestamps, refresh, and no dead ends -------------------------------


def test_every_dashboard_says_when_it_was_read(tmp_path, monkeypatch):
    bridge, conn, _ = make_bridge(tmp_path)
    watches.upsert_watch(conn, "civic", "https://x.test/s?query=civic", 8000, 140000)
    seed_listing(conn)

    # Pinned to the zone the bot actually runs in, so the assertion is the same
    # on any machine and the zone name is part of what is being checked.
    monkeypatch.setenv("TZ", "America/Chicago")
    time.tzset()
    try:
        moment = datetime(2026, 12, 2, 23, 8, tzinfo=ZoneInfo("America/Chicago"))
        home, _ = cards.home_card(
            bridge._market_items(), market.home_stats(conn), moment
        )
        listing, _ = cards.watches_card(bridge._market_items(), updated_at=moment)
        assert "as of 2026-12-02 23:08:00 CST" in home
        assert "as of 2026-12-02 23:08:00 CST" in listing

        # Market pages carry the same clock, on the counts line.
        page, _ = cards.market_card(
            "overview", market.page_data(conn, "overview", watch="civic")
        )
        assert "as of " in page.splitlines()[1]

        # A UTC moment renders in Central too - and daylight time says CDT.
        assert cards._stamp(moment).endswith("CST")
        summer = datetime(2026, 7, 2, 23, 8, tzinfo=timezone.utc)
        assert cards._stamp(summer) == "as of 2026-07-02 18:08:00 CDT"
    finally:
        monkeypatch.undo()
        time.tzset()


def test_the_dashboards_can_refresh_themselves(tmp_path):
    bridge, conn, _ = make_bridge(tmp_path)
    watches.upsert_watch(conn, "civic", "https://x.test/s?query=civic", 8000, 140000)
    seed_listing(conn)
    items = bridge._market_items()

    _, home = cards.home_card(items, market.home_stats(conn))
    assert "hm:home" in [b["callback_data"] for row in home["inline_keyboard"] for b in row]

    _, listing = cards.watches_card(items)
    callbacks = [b["callback_data"] for row in listing["inline_keyboard"] for b in row]
    assert "wk:home" in callbacks and "hm:home" in callbacks

    # A market page refreshes *itself*, not some other page. Which pages exist
    # depends on the flow the watch resolves to, so ask the cohort instead of
    # assuming the car set.
    pages = market.page_data(conn, "overview", watch="civic")["cohort"].flow.pages
    assert pages  # whatever flow this watch resolves to, it has pages
    for page in pages:
        _, markup = cards.market_card(
            page, market.page_data(conn, page, watch="civic")
        )
        callbacks = [b["callback_data"] for row in markup["inline_keyboard"] for b in row]
        if page == "items":  # the list refreshes through its own pager token
            assert any(cb.startswith("cr:civic:") for cb in callbacks)
        else:
            assert f"mk:civic:{page}" in callbacks
        assert "wk:home" in callbacks and "hm:home" in callbacks


def test_no_card_is_a_dead_end(tmp_path):
    """Every screen carries at least one way out - the audit, not a spot check."""
    bridge, conn, _ = make_bridge(tmp_path)
    watches.upsert_watch(
        conn, "civic", "https://x.test/s?query=honda+civic", 8000, 140000
    )
    seed_listing(conn)
    items = bridge._market_items()
    seed = urlseed.Seed(
        url="https://x.test/s?query=civic",
        query="civic",
        owner_only=False,
        suggested_name="civic",
    )

    screens = {
        "home": cards.home_card(items, market.home_stats(conn)),
        "watches": cards.watches_card(items),
        "setup": cards.setup_card(seed, 8000, 140000),
        "chooser": cards.market_watches_card(items),
        "digest": cards.alert_digest_card(
            [{"listing_id": "c1", "title": "2012 Honda Civic", "price": 6000}]
        ),
        "alert": cards.alert_card(store.get_listing(conn, "c1"), "civic"),
        # Plain-text cards travel with their own button from the bridge.
        "shortlist": (cards.shortlist_card([]), cards.home_only()),
        "usage": (cards.usage_card(), cards.home_only()),
        "car": cards.car_card(market.car_detail(conn, "c1", watch="civic"), "civic"),
        "cars": cards.car_list_card(market.page_data(conn, "car", watch="civic")),
    }
    for page in cards.MARKET_PAGES:
        screens[page] = cards.market_card(page, market.page_data(conn, page, watch="civic"))

    nav = ("hm:", "wk:", "mk:", "cr:", "cc:")
    for name, (_text, markup) in screens.items():
        callbacks = [
            b.get("callback_data", "") for row in markup["inline_keyboard"] for b in row
        ]
        assert any(cb.startswith(nav) for cb in callbacks), f"{name} is a dead end"


def test_a_burst_of_alerts_renders_one_digest_card():
    entries = [
        {"listing_id": "c1", "title": "2012 Honda Civic", "price": 6000, "watch": "civic"},
        {"listing_id": "c2", "title": "2013 Honda Odyssey EX-L", "price": 9000, "watch": "van"},
    ]
    text, markup = cards.alert_digest_card(entries)
    assert "2 new cars" in text
    assert "1. 2012 Honda Civic" in text and "2. 2013 Honda Odyssey EX-L" in text
    rows = markup["inline_keyboard"]
    assert [row[0]["callback_data"] for row in rows[:-1]] == ["al:c1", "al:c2"]
    assert rows[-1][0]["callback_data"] == "hm:home"
    assert all(len(b["callback_data"]) <= 64 for row in rows for b in row)


# ---- one render path: a tap always lands somewhere ------------------------


def test_a_tap_on_a_photo_card_still_redraws(tmp_path):
    """Telegram refuses to put text into a photo message.

    `query.edit_message_text` raised, every handler swallowed it, and the tap
    did nothing at all - the screen stayed on the card that was tapped.
    """
    bridge, conn, _ = make_bridge(tmp_path)
    seed_listing(conn)
    bot = bridge.live.bot

    async def run():
        # an alert with a photo becomes the one card on screen
        await bridge.live.show("a car \u2014 $6,000", {}, photo_url="http://x/p.jpg")
        photo_id = bridge.live.message_id
        assert photo_id in bot.photo_ids

        query = Query(message_id=photo_id)
        await bridge._home_callback(query, "home")
        assert bridge.live.message_id != photo_id  # replaced, not ignored
        assert bridge.live.showing("home")
        # the card now lives in a *new* message: a photo cannot grow text
        assert "\U0001f3e0" in RENDERED[bridge.live.message_id]["text"]
        assert photo_id in bot.deleted  # the un-editable card is gone

    asyncio.run(run())


def test_every_tap_renders_through_the_one_live_message(tmp_path):
    """No handler edits a message behind the bot's back."""
    bridge, conn, _ = make_bridge(tmp_path)
    watches.upsert_watch(conn, "civic", "https://x.test/s?cat=cta&query=civic", 8000, 140000)
    seed_listing(conn)
    bot = bridge.live.bot

    async def run():
        home = Query()
        await bridge._home_callback(home, "home")
        drawn = bridge.live.message_id

        # every screen changes the same message, and the bot knows which one
        for handler, expected in (
            (lambda q: bridge._watches_callback(q), "watches"),
            (lambda q: bridge._home_callback(q, "shortlist"), "shortlist"),
            (lambda q: bridge._home_callback(q, "add"), "flow"),
        ):
            query = Query(message_id=drawn)
            await handler(query)
            assert bridge.live.message_id == drawn, expected
            assert bridge.live.showing(expected), expected
        assert len({edit["message_id"] for edit in bot.edits}) == 1

    asyncio.run(run())


def test_refreshing_home_after_a_poll_moves_the_clock(tmp_path):
    bridge, conn, _ = make_bridge(tmp_path)
    seed_listing(conn)
    bot = bridge.live.bot

    async def run():
        await bridge.live.show("stale card", {}, view="home")
        assert await bridge.refresh_dashboard() is True
        assert "\U0001f3e0" in bot.edits[-1]["text"]
        assert "as of " in bot.edits[-1]["text"]

    asyncio.run(run())


def test_a_poll_never_redraws_over_a_car_page(tmp_path):
    """The dashboard refreshes itself; the car someone is reading stays put."""
    bridge, conn, _ = make_bridge(tmp_path)
    seed_listing(conn)
    bot = bridge.live.bot

    async def run():
        await bridge.live.show("a car page", {}, view="cc:civic:c1")
        drawn = len(bot.edits)
        assert await bridge.refresh_dashboard() is False
        assert len(bot.edits) == drawn  # nothing was redrawn

    asyncio.run(run())


def test_the_view_survives_a_restart(tmp_path):
    bridge, conn, _ = make_bridge(tmp_path)

    async def run():
        await bridge.live.show("home", {}, view="home")
        restarted = live.LiveMessage(bridge.live.bot, 42, conn)
        assert restarted.showing("home")
        assert restarted.message_id == bridge.live.message_id

    asyncio.run(run())


def test_a_poll_that_lands_asks_the_ui_to_redraw(tmp_path):
    """The hook the manager calls after each cycle."""
    calls = []

    async def on_cycle():
        calls.append(1)

    conn = store.connect(tmp_path / "cars.db")
    settings = settings_mod.load_settings(_write_settings(tmp_path))
    manager = WatchManager(
        settings, conn, lambda *a, **k: None, fetch_fn=_never_fetch, on_cycle=on_cycle
    )

    async def run():
        await manager._after_cycle()

    asyncio.run(run())
    assert calls == [1]


def test_a_failing_redraw_never_stops_polling(tmp_path):
    async def on_cycle():
        raise RuntimeError("telegram is down")

    conn = store.connect(tmp_path / "cars.db")
    settings = settings_mod.load_settings(_write_settings(tmp_path))
    manager = WatchManager(
        settings, conn, lambda *a, **k: None, fetch_fn=_never_fetch, on_cycle=on_cycle
    )
    asyncio.run(manager._after_cycle())  # must not raise


def test_a_cleared_chat_rebuilds_its_card(tmp_path):
    """The owner deleted the chat's history: the anchor is gone.

    Telegram answers `message to edit not found`, which is not "not modified" -
    so the card has to be resent rather than the update quietly dropped. This is
    what made the bot look dead after a history wipe.
    """
    bridge, conn, _ = make_bridge(tmp_path)
    bot = bridge.live.bot
    bot.fail_edit = BadRequest("Message to edit not found")
    bridge.live._remember(999)  # a message the owner has since deleted
    bridge.live._remember_view("home")

    async def run():
        assert await bridge.refresh_dashboard() is True
        assert bridge.live.message_id != 999  # a fresh card, not the dead id
        assert bot.sent, "a new card was never sent"
        assert "\U0001f3e0" in bot.sent[-1]["text"]
        assert store.get_meta(conn, live.ANCHOR_KEY) == str(bridge.live.message_id)

    asyncio.run(run())
