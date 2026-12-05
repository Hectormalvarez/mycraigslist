"""US-007R M4: urlseed parsing, settings, cards, PTB wiring smoke test."""

import asyncio
import types
import dataclasses
import gzip
from pathlib import Path

import pytest

from telegram.error import BadRequest

from mcraigs.v2 import cards, flows, market, scraper, store, urlseed, watches
from mcraigs.v2 import telegram_ui
from mcraigs.v2 import settings as settings_mod
from mcraigs.v2.telegram_ui import Bridge, market_target

FIXTURES = Path(__file__).parent / "fixtures"


def test_urlseed_strips_budget_params_keeps_the_rest():
    text = (
        "check this https://austin.craigslist.org/search/cta?query=honda+civic"
        "&purveyor=owner&max_price=12000&max_auto_miles=150000 too"
    )
    seed = urlseed.find_seed(text, existing_names=set())
    assert seed is not None
    assert "max_price" not in seed.url and "max_auto_miles" not in seed.url
    assert "query=honda+civic" in seed.url and "purveyor=owner" in seed.url
    assert seed.query == "honda civic"
    assert seed.owner_only is True
    assert seed.suggested_name == "honda-civic"


def test_urlseed_name_collision_gets_suffix():
    seed = urlseed.find_seed(
        "https://x.craigslist.org/search/cta?query=civic", existing_names={"civic"}
    )
    assert seed.suggested_name == "civic-2"


def test_urlseed_without_url_is_none():
    assert urlseed.find_seed("hello bot", set()) is None


def test_urlseed_prefills_budgets_from_the_paste():
    seed = urlseed.find_seed(
        "https://austin.craigslist.org/search/cta?query=civic"
        "&max_price=9500&max_auto_miles=150000",
        set(),
    )
    assert seed.max_price == 9500 and seed.max_miles == 150000  # card prefill
    assert "max_price" not in seed.url  # ...but the saved URL stays stripped

    malformed = urlseed.find_seed(
        "https://x.craigslist.org/search/cta?query=civic&max_price=cheap", set()
    )
    assert malformed.max_price is None  # junk degrades to "any", never crashes


def test_urlseed_picks_up_zip_radius_and_drops_the_fragment():
    url = (
        "https://www.craigslist.org/search/city/austin-tx?cat=cta&max_price=10000"
        "&postal=78759&purveyor=owner&query=honda%20odyssey&radius=50#search=2~gallery~0"
    )
    seed = urlseed.find_seed(url, set())
    assert seed.postal == "78759" and seed.radius_miles == 50
    assert seed.query == "honda odyssey" and seed.owner_only is True
    assert "#" not in seed.url and "postal=78759" in seed.url  # fragment gone, area kept


def test_setup_card_rows_end_with_custom_entries():
    seed = urlseed.Seed(
        url="https://x.test/s?cat=cta&postal=78759&radius=50",
        query="civic",
        owner_only=False,
        suggested_name="civic",
        postal="78759",
        radius_miles=50,
    )
    text, markup = cards.setup_card(seed, 10000, 120000)
    assert "78759" in text and "within 50 mi" in text
    rows = markup["inline_keyboard"]
    assert rows[0][-1]["callback_data"].endswith(":p:c")
    assert rows[1][-1]["callback_data"].endswith(":m:c")
    assert rows[2][-1]["callback_data"].endswith(":a:c")
    # radius 50 -> lower 25 / higher 75 around it
    assert [b["callback_data"].rsplit(":", 1)[-1] for b in rows[2][:2]] == ["25", "75"]


def test_custom_input_parsers_and_url_rewrites():
    assert urlseed.parse_price_input("$8,500") == 8500
    assert urlseed.parse_price_input("cheap") is None
    assert urlseed.parse_miles_input("120k") == 120000
    assert urlseed.parse_miles_input("120,000 mi") == 120000
    assert urlseed.parse_area_input("78759") == ("78759", None)
    assert urlseed.parse_area_input("40 mi") == (None, 40)
    assert urlseed.parse_area_input("??") == (None, None)

    rewritten = urlseed.replace_params("https://x.test/s?query=a&radius=50", radius="40")
    assert "radius=40" in rewritten
    stripped = urlseed.replace_params("https://x.test/s?query=a&radius=50", radius=None)
    assert "radius" not in stripped


def test_listed_by_is_a_server_side_filter_on_the_url():
    assert urlseed.purveyor_from_url("https://x.test/s?purveyor=owner") == "owner"
    assert urlseed.purveyor_from_url("https://x.test/s?purveyor=dealer") == "dealer"
    assert urlseed.purveyor_from_url("https://x.test/s?purveyor=weird") is None
    assert urlseed.purveyor_from_url("https://x.test/s?query=civic") is None

    owner_only = "https://x.test/s?query=civic&purveyor=owner"
    assert "purveyor=dealer" in urlseed.replace_params(owner_only, purveyor="dealer")
    assert "purveyor" not in urlseed.replace_params(owner_only, purveyor=None)
    # the rest of the search survives every toggle
    assert "query=civic" in urlseed.replace_params(owner_only, purveyor=None)


def test_the_setup_card_shows_and_marks_the_listed_by_choice():
    seed = urlseed.Seed(
        url="https://x.test/s?cat=cta&query=civic&purveyor=owner",
        query="civic",
        owner_only=True,
        suggested_name="civic",
    )
    text, markup = cards.setup_card(seed, 10000, 120000)
    assert "Listed by: owner" in text
    listed = markup["inline_keyboard"][3]
    assert [b["callback_data"] for b in listed] == [
        "st:civic:10000:120000:y:o",
        "st:civic:10000:120000:y:d",
        "st:civic:10000:120000:y:a",
    ]
    assert listed[0]["text"].endswith("\u2713")  # the active one is marked
    assert not listed[1]["text"].endswith("\u2713")
    assert all(len(b["callback_data"]) <= 64 for row in markup["inline_keyboard"] for b in row)


def test_listed_by_taps_rewrite_the_url_and_the_next_poll_uses_it(tmp_path):
    s = settings_mod.load_settings(write_settings(tmp_path, MINIMAL))
    conn = store.connect(tmp_path / "cars.db")
    bridge = _bridge(s, conn)
    base = "https://austin.craigslist.org/search/cta?query=honda+odyssey&postal=78759"
    seed = urlseed.find_seed(base, set())
    bridge.pending_setup = dataclasses.replace(seed, suggested_name="odyssey")

    dealer = _Query()
    asyncio.run(
        bridge._setup_callback(
            dealer, ["st", "odyssey", "8000", "140000", "y", "d"]
        )
    )
    assert "Listed by: dealer" in dealer.text
    assert "purveyor=dealer" in bridge.pending_setup.url
    assert "postal=78759" in bridge.pending_setup.url  # the area survives

    anyone = _Query()
    asyncio.run(
        bridge._setup_callback(
            anyone, ["st", "odyssey", "8000", "140000", "y", "a"]
        )
    )
    assert "Listed by: anyone" in anyone.text
    assert "purveyor" not in bridge.pending_setup.url

    asyncio.run(
        bridge._setup_callback(anyone, ["st", "odyssey", "8000", "140000", "go"])
    )
    stored = watches.get_watch(conn, "odyssey")
    assert "purveyor" not in stored.url  # what the poller fetches
    assert "query=honda+odyssey" in stored.url


def test_changing_who_may_list_bounds_the_pool_like_a_keyword_edit(tmp_path):
    from mcraigs.v2 import market

    conn = store.connect(tmp_path / "cars.db")
    owner_url = "https://x.test/s?query=civic&purveyor=owner"
    watches.upsert_watch(conn, "civic", owner_url, 12000, None)
    assert store.watch_versions(conn, "civic")[-1]["reason"] == "created"

    # one car the owner-only search returned, hit before the toggle
    _seed_hit(conn, "c1", "2012 Honda Civic", 6000, 100000, 2012, "civic",
              posted_at=store.utcnow_iso())
    conn.execute("UPDATE watch_hits SET last_hit_at = '2020-01-01T00:00:00+00:00'")
    conn.commit()

    watches.upsert_watch(conn, "civic", "https://x.test/s?query=civic&purveyor=dealer",
                         12000, None)
    versions = store.watch_versions(conn, "civic")
    assert [v["reason"] for v in versions] == ["created", "purveyor"]

    # a different set of cars is a different pool, but nothing was deleted
    assert market.load_cohort(conn, watch="civic").tracked == 0
    assert store.count_for_watch(conn, "civic") == 1


def test_dropping_a_watch_keeps_the_cars_it_found(tmp_path):
    """Retention: the hits are the only record of what that search found."""
    conn = store.connect(tmp_path / "cars.db")
    watches.upsert_watch(conn, "civic", "https://x.test/c", 12000, 140000)
    _seed_hit(conn, "c1", "2012 Honda Civic", 6000, 100000, 2012, "civic",
              posted_at=store.utcnow_iso())

    assert watches.delete_watch(conn, "civic") is True
    assert watches.get_watch(conn, "civic") is None
    assert store.count_for_watch(conn, "civic") == 1  # not thrown away
    # An orphaned name is inert: only a watch that exists is ever queried.
    assert [w.name for w in watches.list_watches(conn)] == []


def test_recreating_a_dropped_name_starts_a_fresh_pool(tmp_path):
    """Its old hits survive, but `created` bounds the pool at the new search."""
    conn = store.connect(tmp_path / "cars.db")
    watches.upsert_watch(conn, "civic", "https://x.test/c", 12000, 140000)
    _seed_hit(conn, "c1", "2012 Honda Civic", 6000, 100000, 2012, "civic",
              posted_at=store.utcnow_iso())
    watches.delete_watch(conn, "civic")
    conn.execute("UPDATE watch_hits SET last_hit_at = '2020-01-01T00:00:00+00:00'")
    conn.commit()

    watches.upsert_watch(conn, "civic", "https://x.test/c", 12000, 140000)
    assert market.load_cohort(conn, watch="civic").tracked == 0  # stale by design
    assert store.count_for_watch(conn, "civic") == 1  # still on disk


def test_keyword_parsing_reads_and_normalizes_the_query_param():
    assert urlseed.keywords_from_url("https://x.test/s?query=honda+civic&radius=50") == "honda civic"
    assert urlseed.keywords_from_url("https://x.test/s?radius=50") is None

    assert urlseed.parse_query_input("  Honda   Odyssey EX-L ") == "Honda Odyssey EX-L"
    assert urlseed.parse_query_input("   ") is None
    assert urlseed.parse_query_input("") is None
    assert len(urlseed.parse_query_input("x" * 400)) == urlseed.MAX_KEYWORDS_CHARS


def test_keyword_edit_rewrites_the_stored_url_only():
    url = "https://austin.craigslist.org/search/cta?query=honda+civic&postal=78759"
    value = urlseed.parse_query_input(" Honda  Odyssey EX-L ")
    updated = urlseed.replace_params(url, query=value)
    assert "query=Honda+Odyssey+EX-L" in updated
    assert "postal=78759" in updated  # the area the owner chose survives
    assert urlseed.keywords_from_url(updated) == "Honda Odyssey EX-L"


def test_a_search_without_keywords_is_not_named_after_its_city():
    seed = urlseed.find_seed(
        "https://www.craigslist.org/search/city/austin-tx?cat=cta&postal=78759", set()
    )
    assert seed.query == "any car"  # the path is an area, not keywords
    assert urlseed.keywords_from_url(seed.url) is None
    assert seed.suggested_name == "any-car"
    assert "postal=78759" in seed.url  # the area it browses is still kept


def test_setup_card_shows_keywords_and_offers_editing_them():
    seed = urlseed.Seed(
        url="https://x.test/s?cat=cta&query=civic",
        query="civic",
        owner_only=False,
        suggested_name="civic",
    )
    text, markup = cards.setup_card(seed, 10000, 120000)
    assert "Keywords: civic" in text
    flat = [b for row in markup["inline_keyboard"] for b in row]
    assert any(b.get("callback_data", "").endswith(":q:c") for b in flat)
    assert all(len(b.get("callback_data", "")) <= 64 for b in flat)
    # a 32-char name is the worst case the cap allows
    long_seed = urlseed.Seed(
        url="https://x.test/s?cat=cta&query=civic",
        query="civic",
        owner_only=False,
        suggested_name="c" * watches.MAX_NAME_CHARS,
    )
    _, long_markup = cards.setup_card(long_seed, 12000, 140000)
    assert all(
        len(b.get("callback_data", "")) <= 64
        for row in long_markup["inline_keyboard"]
        for b in row
    )


def write_settings(tmp_path, toml):
    path = tmp_path / "settings.toml"
    path.write_text(toml)
    return path


MINIMAL = '[telegram]\nbot_token = "123:TOK"\nchat_id = "42"\n'


def test_settings_minimal(tmp_path):
    s = settings_mod.load_settings(write_settings(tmp_path, MINIMAL))
    assert s.chat_id == "42" and s.min_price == 1500 and s.seed_url is None


def test_settings_legacy_seed_keys(tmp_path):
    toml = (
        MINIMAL
        + '[craigslist]\nsearch_url = "https://x.test/s"\n'
        + "[budget]\nmax_price = 9000\nmax_miles = 100000\n"
    )
    s = settings_mod.load_settings(write_settings(tmp_path, toml))
    assert s.seed_url == "https://x.test/s" and s.seed_max_price == 9000


def test_settings_missing_token_rejected(tmp_path):
    toml = '[telegram]\nbot_token = ""\nchat_id = "42"\n'
    with pytest.raises(settings_mod.ConfigError):
        settings_mod.load_settings(write_settings(tmp_path, toml))


def test_setup_card_is_lower_higher_custom_per_row():
    seed = urlseed.Seed(
        url="https://x.test/s?cat=cta&purveyor=owner",
        query="honda civic",
        owner_only=True,
        suggested_name="honda-civic",
    )
    text, markup = cards.setup_card(seed, 10000, 120000)
    assert "honda civic" in text and "Listed by: owner" in text
    rows = markup["inline_keyboard"]
    assert [len(row) for row in rows[:3]] == [3, 3, 3]  # lower, higher, custom
    assert rows[0][0]["callback_data"].endswith(":p:8000")
    assert rows[0][1]["callback_data"].endswith(":p:12000")
    assert rows[1][0]["callback_data"].endswith(":m:100000")
    assert rows[1][1]["callback_data"].endswith(":m:140000")
    flat = [b for row in rows for b in row]
    assert all(len(b.get("callback_data", "")) <= 64 for b in flat)
    verbs = [b["callback_data"].rsplit(":", 1)[-1] for b in flat]
    assert "go" in verbs and "rn" in verbs


def test_watches_card_rows_and_toggle(tmp_path):
    conn = store.connect(tmp_path / "cars.db")
    watches.upsert_watch(conn, "civic", "https://x.test/c", 12000, 140000)
    watches.set_paused(conn, "civic", True)
    stats = {"seen": 34, "active": 30, "in_budget": 28, "unique": 27}
    items = [(w, stats) for w in watches.list_watches(conn)]
    text, markup = cards.watches_card(items)
    assert f"1/{watches.MAX_WATCHES}" in text  # the cap, not a hardcoded 5
    assert "1 paused" in text and "34 seen" in text
    assert "28 in budget" in text and "30 active" in text
    row = markup["inline_keyboard"][0]
    # The search's own row leads with its name: with two watches the rows are
    # otherwise indistinguishable, and every tap is a commitment.
    assert [b["callback_data"] for b in row] == ["mk:civic:overview"]
    assert row[0]["text"].endswith("28 in budget") and "civic" in row[0]["text"]
    assert [b["callback_data"] for b in markup["inline_keyboard"][1]] == [
        "wk:civic:resume",
        "wk:civic:edit",
        "wk:civic:drop",
    ]
    assert all(
        len(b["callback_data"]) <= 64
        for row in markup["inline_keyboard"]
        for b in row
    )
    assert "No watches yet" in cards.watches_card([])[0]


def test_alert_card_drop_badge_and_triage_swap():
    listing = {
        "listing_id": "A",
        "title": "2019 Civic",
        "price": 11800,
        "miles": 104000,
        "location": "north austin",
        "seller_type": "owner",
        "url": "https://x.test/A",
    }
    text, markup = cards.alert_card(listing, "civic", prev_price=12500)
    assert "-$700 drop" in text and "civic" in text and "104,000 mi" in text
    callbacks = {
        b.get("callback_data")
        for b in markup["inline_keyboard"][0]
        if b.get("callback_data")
    }
    assert callbacks == {"tg:A:shortlist", "tg:A:hide"}

    swapped = cards.triage_confirmed(markup, "A", store.STATUS_SHORTLISTED)
    labels = [b["text"] for b in swapped["inline_keyboard"][0]]
    assert any("Shortlisted \u2713" in label for label in labels)

    unswapped = cards.triage_confirmed(swapped, "A", store.STATUS_NEW)
    labels = [b["text"] for b in unswapped["inline_keyboard"][0]]
    assert any(label.endswith("Shortlist") for label in labels)


def test_market_chooser_lists_each_watch(tmp_path):
    conn = store.connect(tmp_path / "cars.db")
    watches.upsert_watch(conn, "civic", "https://x.test/c", 12000, 140000)
    watches.upsert_watch(conn, "trucks", "https://x.test/t", 20000, None)
    items = [(w, {"in_budget": 0}) for w in watches.list_watches(conn)]

    text, markup = cards.market_watches_card(items)
    assert "choose a search" in text and "civic" in text and "trucks" in text
    rows = markup["inline_keyboard"]
    assert [row[0]["callback_data"] for row in rows[:-1]] == [
        "mk:civic:overview",
        "mk:trucks:overview",
    ]
    assert rows[-1][0]["callback_data"] == "hm:home"  # the chooser is escapable
    assert "No watches yet" in cards.market_watches_card([])[0]


def test_shortlist_and_usage_cards():
    assert "empty" in cards.shortlist_card([])
    text = cards.shortlist_card(
        [{"title": "Civic", "price": 9000, "url": "https://x.test/A"}]
    )
    assert "Civic" in text and "$9,000" in text
    assert "pasted Craigslist" in cards.usage_card()


def test_a_shortlisted_car_that_left_craigslist_is_marked_not_hidden():
    text = cards.shortlist_card(
        [
            {
                "title": "1998 Civic",
                "price": 9000,
                "url": "https://x.test/A",
                "removed_at": "2026-12-03T04:10:00+00:00",
            }
        ]
    )
    assert "1998 Civic" in text  # the record stays: nothing is deleted
    assert "no longer listed (2026-12-03)" in text
    assert "https://x.test/A" in text


def test_the_gone_card_says_what_happened_and_goes_home():
    text, markup = cards.gone_card({"title": "1998 Civic", "price": 4700})
    assert "No longer listed" in text and "$4,700" in text
    assert "nothing was deleted" in text.lower()
    callbacks = [button["callback_data"] for row in markup["inline_keyboard"] for button in row]
    assert "hm:home" in callbacks


def test_the_car_page_leads_with_the_gone_status():
    detail = {
        "listing_id": "A",
        "title": "1998 Civic",
        "price": 4700,
        "removed_at": "2026-12-03T04:10:00+00:00",
        "days": 4,
        "days_source": "posted",
    }
    text, _ = cards.car_card(detail)
    assert "no longer listed 2026-12-03" in text


def test_market_target_routes_legacy_scoped_and_home_callbacks():
    assert market_target(["home"], "civic") == (None, None)
    assert market_target([], None) == (None, None)
    assert market_target(["overview"], "civic") == ("civic", "overview")
    assert market_target(["overview"], None) == (None, "overview")  # pre-scope message
    assert market_target(["civic", "price"], None) == ("civic", "price")
    assert market_target(["civic", "nonsense"], None) == ("civic", "overview")
    assert market_target(["home", "overview"], None) == ("home", "overview")


def test_market_scope_needs_exactly_one_watch(tmp_path):
    s = settings_mod.load_settings(write_settings(tmp_path, MINIMAL))
    conn = store.connect(tmp_path / "cars.db")
    bridge = _bridge(s, conn)
    assert bridge._market_scope() is None  # no watches: fall back to the pool
    watches.upsert_watch(conn, "civic", "https://x.test/c", 12000, 140000)
    assert bridge._market_scope() == "civic"
    watches.upsert_watch(conn, "trucks", "https://x.test/t", 20000, None)
    assert bridge._market_scope() is None  # ambiguous: the chooser decides


def test_watches_view_uses_the_same_stats_as_the_market(tmp_path):
    s = settings_mod.load_settings(write_settings(tmp_path, MINIMAL))
    conn = store.connect(tmp_path / "cars.db")
    watches.upsert_watch(conn, "civic", "https://x.test/c", 12000, 140000)
    now = store.utcnow_iso()
    conn.execute(
        "INSERT INTO listings (listing_id, first_seen, last_seen, title, price,"
        " miles, location, url, year, raw_json) VALUES (?,?,?,?,?,?,?,?,?,?)",
        ("c1", now, now, "2012 Honda Civic", 6000, 100000, "austin",
         "https://x.test/c1", 2012, "{}"),
    )
    conn.execute(
        "INSERT INTO watch_hits (listing_id, watch_name, first_hit_at, last_hit_at)"
        " VALUES (?,?,?,?)",
        ("c1", "civic", now, now),
    )
    conn.commit()

    bridge = _bridge(s, conn)
    text, markup = bridge._watches_view()
    assert "1 seen" in text and "1 in budget" in text and "1 active" in text
    assert markup["inline_keyboard"][0][0]["callback_data"] == "mk:civic:overview"
    assert bridge._market_items()[0][1]["in_budget"] == 1


def test_bridge_wires_offline(tmp_path):
    s = settings_mod.load_settings(write_settings(tmp_path, MINIMAL))
    conn = store.connect(tmp_path / "cars.db")
    bridge = _bridge(s, conn)
    handlers = bridge.app.handlers[0]
    assert len(handlers) >= 5  # watches/start, shortlist, text, callbacks


def test_watch_history_keeps_every_version(tmp_path):
    conn = store.connect(tmp_path / "cars.db")
    civic = "https://x.test/s?query=honda+civic"
    watches.upsert_watch(conn, "civic", civic, 12000, 140000)
    versions = store.watch_versions(conn, "civic")
    assert [v["reason"] for v in versions] == ["created"]
    assert versions[0]["keywords"] == "honda civic"

    # re-tapping the same card is not a change, so it never spams the trail
    watches.upsert_watch(conn, "civic", civic, 12000, 140000)
    assert len(store.watch_versions(conn, "civic")) == 1

    # a new keyword string is recorded, and the old query survives
    odyssey = "https://x.test/s?query=honda+odyssey+ex-l"
    watches.upsert_watch(conn, "civic", odyssey, 12000, 140000)
    versions = store.watch_versions(conn, "civic")
    assert [v["reason"] for v in versions] == ["created", "keywords"]
    assert versions[0]["keywords"] == "honda civic"
    assert versions[1]["keywords"] == "honda odyssey ex-l"

    watches.set_budgets(conn, "civic", 9000, 140000)
    assert store.watch_versions(conn, "civic")[-1]["reason"] == "limits"
    watches.set_budgets(conn, "civic", 9000, 140000)  # unchanged: no new row
    assert len(store.watch_versions(conn, "civic")) == 3


def test_watch_history_adopts_a_watch_that_predates_the_trail(tmp_path):
    conn = store.connect(tmp_path / "cars.db")
    conn.execute(
        "INSERT INTO watches (name, url, max_price, max_miles, paused, created_at)"
        " VALUES (?,?,?,?,0,?)",
        ("legacy", "https://x.test/s?query=honda+odyssey", 12000, 140000,
         "2026-11-01T00:00:00+00:00"),
    )
    conn.commit()
    assert store.watch_versions(conn, "legacy") == []

    assert watches.adopt_existing_history(conn) == 1
    adopted = store.watch_versions(conn, "legacy")[0]
    assert adopted["reason"] == "adopted"
    assert adopted["keywords"] == "honda odyssey"
    assert adopted["changed_at"] == "2026-11-01T00:00:00+00:00"  # its own birthday

    assert watches.adopt_existing_history(conn) == 0  # never twice


def test_watch_history_follows_a_rename_and_survives_a_drop(tmp_path):
    conn = store.connect(tmp_path / "cars.db")
    watches.upsert_watch(conn, "civic", "https://x.test/s?query=civic", 12000, 140000)
    assert watches.rename_watch(conn, "civic", "hatch")
    assert [v["reason"] for v in store.watch_versions(conn, "hatch")] == [
        "created",
        "renamed",
    ]
    assert store.watch_versions(conn, "civic") == []

    watches.delete_watch(conn, "hatch")
    assert len(store.watch_versions(conn, "hatch")) == 2  # dropped, not erased


RENDERED: dict[int, dict] = {}  # message_id -> the card last drawn there


class _Bot:
    """Enough of telegram.Bot that the live message renders for real.

    The bridge draws through one message and nothing else, so a fake that only
    implemented `query.edit_message_text` would test a path production does not
    have. This one answers the way Telegram does, including refusing to put text
    into a photo message - the failure that used to swallow a tap.
    """

    def __init__(self):
        self.sent: list[dict] = []
        self.edits: list[dict] = []
        self.photos: list[dict] = []
        self.deleted: list[int] = []
        self.photo_ids: set[int] = set()
        self._next = 500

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
        return types.SimpleNamespace(message_id=message_id)

    async def edit_message_text(self, **kwargs):
        message_id, text = kwargs["message_id"], kwargs["text"]
        if message_id in self.photo_ids:
            raise BadRequest("There is no text in the message to edit")
        self.edits.append(
            {
                "message_id": message_id,
                "text": text,
                "parse_mode": kwargs.get("parse_mode"),
            }
        )
        RENDERED[message_id] = {"text": text, "markup": kwargs.get("reply_markup")}
        return types.SimpleNamespace(message_id=message_id)

    async def send_photo(self, **kwargs):
        self.photos.append(kwargs)
        message_id = self._id()
        self.photo_ids.add(message_id)
        RENDERED[message_id] = {
            "text": kwargs.get("caption"),
            "markup": kwargs.get("reply_markup"),
        }
        return types.SimpleNamespace(message_id=message_id)

    async def delete_message(self, **kwargs):
        message_id = kwargs["message_id"]
        self.deleted.append(message_id)
        self.photo_ids.discard(message_id)


def _bridge(s, conn):
    """A bridge whose live message can actually render."""
    RENDERED.clear()
    bridge = Bridge(s, conn)
    bridge.live.bot = _Bot()
    return bridge


class _Query:
    """The slice of telegram.CallbackQuery the bridge actually touches.

    `text` and `markup` read what the *bot* last drew into this message: the
    bridge renders through the one live message, so that is the only honest
    answer to "what is on screen".
    """

    def __init__(self, message_id: int = 500):
        self.message = types.SimpleNamespace(message_id=message_id)
        self.answers: list = []

    @property
    def text(self):
        return RENDERED.get(self.message.message_id, {}).get("text")

    @property
    def markup(self):
        return RENDERED.get(self.message.message_id, {}).get("markup")

    async def edit_message_text(self, text, reply_markup=None, parse_mode=None):
        RENDERED[self.message.message_id] = {"text": text, "markup": reply_markup}

    async def answer(self, *args, **kwargs):
        self.answers.append(args[0] if args else "")


def _seed_hit(conn, listing_id, title, price, miles, year, watch_name, posted_at=None):
    now = store.utcnow_iso()
    conn.execute(
        "INSERT INTO listings (listing_id, first_seen, last_seen, title, price,"
        " miles, location, url, year, posted_at, raw_json)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (listing_id, now, now, title, price, miles, "austin",
         f"https://x.test/{listing_id}", year, posted_at, "{}"),
    )
    conn.execute(
        "INSERT INTO watch_hits (listing_id, watch_name, first_hit_at, last_hit_at)"
        " VALUES (?,?,?,?)",
        (listing_id, watch_name, now, now),
    )
    conn.commit()


def test_car_callbacks_render_the_list_then_the_car(tmp_path):
    s = settings_mod.load_settings(write_settings(tmp_path, MINIMAL))
    conn = store.connect(tmp_path / "cars.db")
    watches.upsert_watch(conn, "civic", "https://x.test/s?cat=cta&query=civic", 12000, 140000)
    _seed_hit(conn, "c1", "2012 Honda Civic LX", 5000, 100000, 2012, "civic",
              posted_at=store.utcnow_iso())
    bridge = _bridge(s, conn)

    listing = _Query()
    asyncio.run(bridge._cars_callback(listing, "civic", "b2"))
    assert "Cars \u00b7 4-6k" in listing.text
    assert listing.markup["inline_keyboard"][1][0]["callback_data"] == "cc:civic:c1"

    car = _Query()
    asyncio.run(bridge._car_callback(car, "civic", "c1"))
    assert "Honda Civic LX" in car.text and "100,000 mi" in car.text
    assert car.markup["inline_keyboard"][-1][0]["callback_data"] == "cr:civic:b2p0"

    gone = _Query()
    drawn = len(bridge.live.bot.edits)
    asyncio.run(bridge._car_callback(gone, "civic", "does-not-exist"))
    assert gone.answers and "gone" in gone.answers[0]
    assert len(bridge.live.bot.edits) == drawn  # a vanished listing draws nothing

    unscoped = _Query()
    asyncio.run(bridge._cars_callback(unscoped, cards.NO_WATCH, None))
    assert "Honda Civic LX" in unscoped.text  # '-' means the unscoped pool

    dropped = _Query()
    asyncio.run(bridge._cars_callback(dropped, "no-such-watch", None))
    assert dropped.answers and "dropped" in dropped.answers[0]


def _bridge_with_a_bare_car(tmp_path):
    s = settings_mod.load_settings(write_settings(tmp_path, MINIMAL))
    conn = store.connect(tmp_path / "cars.db")
    # cat=cta is what makes this a *car* search: a URL with no category
    # browses everything and renders as a generic item.
    watches.upsert_watch(
        conn, "civic", "https://x.test/s?cat=cta&query=civic", 12000, 140000
    )
    _seed_hit(conn, "c1", "2012 Honda Civic LX", 5000, None, None, "civic")
    return _bridge(s, conn), conn


def test_opening_a_bare_car_reads_its_page_once(tmp_path, monkeypatch):
    bridge, conn = _bridge_with_a_bare_car(tmp_path)
    html = (FIXTURES / "detail_page.html").read_text()
    calls = []

    async def fake_enrich_one(client, listing_id, url, **kwargs):
        calls.append(listing_id)
        return scraper.DetailResult(
            listing_id=listing_id,
            info=scraper.parse_detail_page(html),
            photo_url=None,
            html=html,
        )

    monkeypatch.setattr(scraper, "enrich_one", fake_enrich_one)

    opened = _Query()
    asyncio.run(bridge._car_callback(opened, "civic", "c1"))
    assert opened.answers and "Reading" in opened.answers[0]  # toast, then the card
    assert "179,628 mi" in opened.text  # the odometer the page carried
    assert calls == ["c1"]

    second = _Query()
    asyncio.run(bridge._car_callback(second, "civic", "c1"))
    assert calls == ["c1"]  # it has facts now: never read twice
    assert "179,628 mi" in second.text
    assert second.answers == [""]  # a complete car needs no toast


def test_a_stored_page_is_reparsed_instead_of_refetched(tmp_path, monkeypatch):
    bridge, conn = _bridge_with_a_bare_car(tmp_path)
    html = (FIXTURES / "detail_page.html").read_text()
    conn.execute(
        "UPDATE listings SET detail_gz = ? WHERE listing_id = 'c1'",
        (gzip.compress(html.encode("utf-8")),),
    )
    conn.commit()

    async def refuse(*args, **kwargs):
        raise AssertionError("a stored page must never be fetched again")

    monkeypatch.setattr(scraper, "enrich_one", refuse)
    assert asyncio.run(bridge._enrich_listing("c1")) is True
    row = store.get_listing(conn, "c1")
    assert row["miles"] == 179628 and row["posted_at"] and row["attrs"]


def test_a_failed_read_still_renders_the_car(tmp_path, monkeypatch):
    bridge, _ = _bridge_with_a_bare_car(tmp_path)

    async def unavailable(*args, **kwargs):
        return None  # Craigslist said no; the card must still open

    monkeypatch.setattr(scraper, "enrich_one", unavailable)
    query = _Query()
    asyncio.run(bridge._car_callback(query, "civic", "c1"))
    assert "listed unknown" in query.text and "miles  unknown" in query.text
    assert "\U0001f517 Open" not in query.text  # buttons, not text
    assert query.markup is not None


def test_saving_limits_leaves_both_surfaces_one_tap_away(tmp_path):
    s = settings_mod.load_settings(write_settings(tmp_path, MINIMAL))
    conn = store.connect(tmp_path / "cars.db")
    bridge = _bridge(s, conn)
    seed = urlseed.find_seed(
        "https://austin.craigslist.org/search/cta?query=honda+odyssey", set()
    )
    bridge.pending_setup = dataclasses.replace(seed, suggested_name="odyssey")

    query = _Query()
    asyncio.run(
        bridge._setup_callback(query, ["st", "odyssey", "8000", "140000", "go"])
    )
    assert "Watching odyssey" in query.text
    callbacks = [b["callback_data"] for row in query.markup["inline_keyboard"] for b in row]
    assert callbacks == ["wk:home", "mk:odyssey:overview"]


def test_the_dashboard_opens_from_inside_the_market(tmp_path):
    s = settings_mod.load_settings(write_settings(tmp_path, MINIMAL))
    conn = store.connect(tmp_path / "cars.db")
    watches.upsert_watch(conn, "odyssey", "https://x.test/s?query=honda+odyssey", 8000, 140000)
    _seed_hit(conn, "c1", "2015 Honda Odyssey", 6000, 100000, 2015, "odyssey",
              posted_at=store.utcnow_iso())
    bridge = _bridge(s, conn)

    dashboard = _Query()
    asyncio.run(bridge._watches_callback(dashboard))
    assert "honda odyssey" in dashboard.text  # the search, not just the slug
    assert "1 in budget" in dashboard.text
    # and straight back into that search's market
    assert dashboard.markup["inline_keyboard"][0][0]["callback_data"] == "mk:odyssey:overview"


def test_two_taps_in_the_same_breath_do_not_burst_requests(tmp_path, monkeypatch):
    bridge, conn = _bridge_with_a_bare_car(tmp_path)
    _seed_hit(conn, "c2", "2013 Honda Civic EX", 6000, None, None, "civic")
    html = (FIXTURES / "detail_page.html").read_text()
    calls = []

    async def fake_enrich_one(client, listing_id, url, **kwargs):
        calls.append(listing_id)
        return scraper.DetailResult(
            listing_id=listing_id,
            info=scraper.parse_detail_page(html),
            photo_url=None,
            html=html,
        )

    monkeypatch.setattr(scraper, "enrich_one", fake_enrich_one)
    assert asyncio.run(bridge._enrich_listing("c1")) is True
    assert asyncio.run(bridge._enrich_listing("c2")) is False  # throttled
    assert calls == ["c1"]


# ---- a band screen fills itself in as it is browsed ------------------------


def _screen_of_bare_cars(tmp_path, count: int = 5):
    """A watch whose whole 4-6k band is unread: the case the sweep exists for.

    No mileage ceiling on purpose: the fixture car has 179,628 mi, and a cap
    below that would (correctly) drop each car out of the band the moment its
    odometer was read - a different behaviour from the one under test.
    """
    s = settings_mod.load_settings(write_settings(tmp_path, MINIMAL))
    conn = store.connect(tmp_path / "cars.db")
    watches.upsert_watch(
        conn, "civic", "https://x.test/s?cat=cta&query=civic", 12000, None
    )
    for index in range(count):
        _seed_hit(conn, f"c{index}", f"2012 Honda Civic LX {index}", 5000, None, 2012, "civic")
    return _bridge(s, conn), conn


def _reader(bridge, calls: list[str], before_read: list[int] | None = None):
    """A detail read that records what was on the glass when it was called."""
    html = (FIXTURES / "detail_page.html").read_text()

    async def fake_enrich_one(client, listing_id, url, **kwargs):
        if before_read is not None:
            before_read.append(len(bridge.live.bot.edits))
        calls.append(listing_id)
        return scraper.DetailResult(
            listing_id=listing_id,
            info=scraper.parse_detail_page(html),
            photo_url=None,
            html=html,
        )

    return fake_enrich_one


def test_opening_a_band_reads_a_few_cards_then_redraws_once(tmp_path, monkeypatch):
    bridge, _conn = _screen_of_bare_cars(tmp_path)
    calls, before_read = [], []
    monkeypatch.setattr(scraper, "enrich_one", _reader(bridge, calls, before_read))
    monkeypatch.setattr(telegram_ui, "ON_DEMAND_GAP", 0.0)

    query = _Query()
    asyncio.run(bridge._cars_callback(query, "civic", "b2"))

    assert calls == ["c4", "c3", "c2"]  # newest first, the order on the screen
    assert before_read and before_read[0] >= 1  # the card was on the glass first
    assert query.text.count("179k mi") == 3  # what the reads found
    assert query.text.count("mi n/a") == 2  # and the rest still say so
    assert len(bridge.live.bot.edits) == 2  # drawn, then redrawn once


def test_the_next_tap_reads_the_next_few(tmp_path, monkeypatch):
    bridge, _conn = _screen_of_bare_cars(tmp_path)
    calls = []
    monkeypatch.setattr(scraper, "enrich_one", _reader(bridge, calls))
    monkeypatch.setattr(telegram_ui, "ON_DEMAND_GAP", 0.0)

    asyncio.run(bridge._cars_callback(_Query(), "civic", "b2"))
    second = _Query()
    asyncio.run(bridge._cars_callback(second, "civic", "b2"))

    assert calls == ["c4", "c3", "c2", "c1", "c0"]  # five cars, two taps, each once
    assert len(set(calls)) == len(calls)  # never the same page twice
    assert "mi n/a" not in second.text  # the band is filled in by browsing it
    assert len(bridge.live.bot.edits) == 4  # two draws, two redraws


def test_a_screen_survives_a_page_it_cannot_read(tmp_path, monkeypatch):
    bridge, _conn = _screen_of_bare_cars(tmp_path, count=2)

    async def unavailable(*args, **kwargs):
        return None  # Craigslist said no; the list must still be readable

    monkeypatch.setattr(scraper, "enrich_one", unavailable)
    monkeypatch.setattr(telegram_ui, "ON_DEMAND_GAP", 0.0)

    query = _Query()
    asyncio.run(bridge._cars_callback(query, "civic", "b2"))
    assert "Honda Civic LX" in query.text and "mi n/a" in query.text
    assert query.answers  # the tap was answered whatever the network did


def test_a_redraw_never_yanks_an_owner_who_moved_on(tmp_path, monkeypatch):
    bridge, _conn = _screen_of_bare_cars(tmp_path, count=1)
    html = (FIXTURES / "detail_page.html").read_text()

    async def moved_on(client, listing_id, url, **kwargs):
        bridge.live.view = "mk:civic:overview"  # they opened another page mid-read
        return scraper.DetailResult(
            listing_id=listing_id,
            info=scraper.parse_detail_page(html),
            photo_url=None,
            html=html,
        )

    monkeypatch.setattr(scraper, "enrich_one", moved_on)
    monkeypatch.setattr(telegram_ui, "ON_DEMAND_GAP", 0.0)

    query = _Query()
    asyncio.run(bridge._cars_callback(query, "civic", "b2"))
    assert "mi n/a" in query.text  # drawn once, from what was stored
    assert len(bridge.live.bot.edits) == 1  # and never redrawn over their new page


# ---- flows: creating a watch without knowing a category code --------------


class _Context:
    def __init__(self):
        self.bot = _Bot()


def test_build_search_url_swaps_the_category_and_keeps_the_place():
    template = (
        "https://www.craigslist.org/search/city/austin-tx?cat=cta"
        "&postal=78759&radius=50&purveyor=owner&max_price=8000&query=old"
    )
    url = urlseed.build_search_url(template, "fua", "walnut credenza")
    assert "cat=fua" in url and "cat=cta" not in url
    assert "postal=78759" in url and "radius=50" in url
    assert "query=walnut+credenza" in url
    assert "max_price" not in url  # budgets are columns, not URL params
    assert url.startswith("https://www.craigslist.org/search/city/austin-tx")
    assert "query=" not in urlseed.build_search_url(template, "sss", None)


def test_a_watch_with_no_keywords_is_named_for_its_flow():
    seed = urlseed.find_seed(
        "https://www.craigslist.org/search/city/austin-tx?cat=fua", set(), any_noun="item"
    )
    assert seed.query == "any item" and seed.suggested_name == "any-item"


def test_the_picker_offers_every_flow_and_a_url_door():
    _, markup = cards.flow_picker_card()
    cbs = [b["callback_data"] for row in markup["inline_keyboard"] for b in row]
    for flow in flows.FLOWS:
        assert f"fl:{flow.key}" in cbs
    assert "hm:paste" in cbs and "hm:home" in cbs


def test_the_setup_card_for_furniture_asks_no_car_questions():
    seed = urlseed.Seed(
        url="https://x.test/s?cat=fua&postal=78759",
        query="any item",
        owner_only=False,
        suggested_name="any-item",
    )
    text, markup = cards.setup_card(seed, 500, None)
    assert flows.FURNITURE.label in text and "Type:" in text
    flat = [b for row in markup["inline_keyboard"] for b in row]
    assert any(":p:" in b.get("callback_data", "") for b in flat)  # price still
    assert not any(":m:" in b.get("callback_data", "") for b in flat)  # no miles
    assert not any("Owner" in b["text"] for b in flat)  # no by-owner choice


def test_the_general_flow_refuses_to_watch_everything_without_words():
    text, _ = cards.keywords_prompt_card(flows.ANYTHING, reminder=True)
    assert "needs words" in text
    offered, _ = cards.keywords_prompt_card(flows.FURNITURE)
    assert "Send -" in offered  # furniture may browse its whole category


def test_creating_a_furniture_watch_needs_no_category_code(tmp_path):
    s = settings_mod.load_settings(write_settings(tmp_path, MINIMAL))
    conn = store.connect(tmp_path / "cars.db")
    watches.upsert_watch(
        conn,
        "odyssey",
        "https://www.craigslist.org/search/city/austin-tx?cat=cta&postal=78759&radius=50",
        8000,
        160000,
    )
    bridge = _bridge(s, conn)
    context = _Context()

    asyncio.run(bridge._create_from_flow(context, "furniture", "walnut credenza"))
    seed = bridge.pending_setup
    assert seed is not None
    assert "cat=fua" in seed.url
    assert "postal=78759" in seed.url and "radius=50" in seed.url
    assert seed.query == "walnut credenza"
    assert seed.suggested_name.startswith("walnut")
    assert bridge.live.bot.sent, "the setup card was never rendered"
    assert flows.FURNITURE.label in bridge.live.bot.sent[-1]["text"]


def test_the_general_flow_will_not_start_without_keywords(tmp_path):
    s = settings_mod.load_settings(write_settings(tmp_path, MINIMAL))
    conn = store.connect(tmp_path / "cars.db")
    watches.upsert_watch(conn, "odyssey", "https://x.test/s?cat=cta", 8000, 160000)
    bridge = _bridge(s, conn)
    context = _Context()

    asyncio.run(bridge._create_from_flow(context, "anything", "-"))
    assert bridge.pending_setup is None
    assert "needs words" in bridge.live.bot.sent[-1]["text"]
    assert bridge.pending_input == ("flow", "anything")  # still waiting for words


def test_the_dashboard_explains_slower_polls_when_searches_pile_up(tmp_path):
    s = settings_mod.load_settings(write_settings(tmp_path, MINIMAL))
    conn = store.connect(tmp_path / "cars.db")
    for i in range(6):
        watches.upsert_watch(
            conn, f"s{i}", f"https://x.test/s?cat=cta&query=q{i}", 8000, 150000
        )
    bridge = _bridge(s, conn)
    items = bridge._market_items()

    text, _ = cards.watches_card(items, next_poll_minutes=45)
    assert "each waits ~45m" in text
    assert "6/" + str(watches.MAX_WATCHES) in text

    home_text, _ = cards.home_card(items, {})
    assert "polls every 45m" in home_text


def test_a_couple_of_searches_are_not_warned_about(tmp_path):
    s = settings_mod.load_settings(write_settings(tmp_path, MINIMAL))
    conn = store.connect(tmp_path / "cars.db")
    for i in range(2):
        watches.upsert_watch(
            conn, f"s{i}", f"https://x.test/s?cat=cta&query=q{i}", 8000, 150000
        )
    items = _bridge(s, conn)._market_items()
    text, _ = cards.watches_card(items, next_poll_minutes=15)
    assert "one request budget" not in text
    home_text, _ = cards.home_card(items, {})
    assert "polls every" not in home_text
