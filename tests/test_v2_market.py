"""The /market dashboard: cohort math, segment profiles, and page rendering."""

from datetime import datetime, timedelta, timezone

import pytest

from mcraigs.v2 import cards, flows, market, store, watches

NOW = datetime(2026, 12, 3, 12, 0, tzinfo=timezone.utc)


def ts(hours_ago: float = 1) -> str:
    return (NOW - timedelta(hours=hours_ago)).isoformat(timespec="seconds")


def add(
    conn,
    listing_id,
    title,
    price,
    *,
    miles=None,
    year=None,
    posted_at=None,
    last_seen=None,
    removed_at=None,
    title_status=None,
    category="cta",
):
    conn.execute(
        "INSERT OR REPLACE INTO listings (listing_id, first_seen, last_seen,"
        " removed_at, title, price, miles, location, url, year, posted_at,"
        " title_status, category, status, raw_json)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            listing_id,
            last_seen or ts(2),
            last_seen or ts(2),
            removed_at,
            title,
            price,
            miles,
            "austin",
            f"https://x.test/{listing_id}",
            year,
            posted_at,
            title_status,
            category,
            "new",
            "{}",
        ),
    )
    conn.commit()


@pytest.fixture()
def conn(tmp_path):
    return store.connect(tmp_path / "cars.db")


def watch(conn, name, max_price=None, max_miles=None, paused=False, url=None):
    conn.execute(
        "INSERT OR REPLACE INTO watches"
        " (name, url, max_price, max_miles, paused, created_at)"
        " VALUES (?,?,?,?,?,?)",
        (
            name,
            url or f"https://x.test/search/cta?query={name}",
            max_price,
            max_miles,
            int(paused),
            ts(24),
        ),
    )
    conn.commit()


def hit(conn, listing_id, watch_name, hours_ago=1):
    when = ts(hours_ago)
    conn.execute(
        "INSERT OR REPLACE INTO watch_hits"
        " (listing_id, watch_name, first_hit_at, last_hit_at) VALUES (?,?,?,?)",
        (listing_id, watch_name, when, when),
    )
    conn.commit()


def fleet(conn):
    """A small, predictable market: five Civics across years, plus noise."""
    add(conn, "c1", "2012 Honda Civic LX", 6000, miles=120000, year=2012)
    add(conn, "c2", "2013 Honda Civic EX", 7000, miles=110000, year=2013)
    add(conn, "c3", "2012 Honda Civic DX", 9500, miles=100000, year=2012)
    add(conn, "c4", "2011 Honda Civic LX", 6500, miles=130000, year=2011)
    add(conn, "c5", "2014 Honda Civic LX", 7200, miles=99000, year=2014)
    add(conn, "c6", "2012 Honda Civic Si", 8000, miles=105000, year=2012)
    add(conn, "f1", "2015 Ford F-150 XLT", 11000, miles=120000, year=2015)
    add(conn, "stale", "2010 Honda Civic", 3000, miles=150000, year=2010, last_seen=ts(100))
    add(conn, "gone", "2012 Honda Civic LX", 6000, miles=120000, year=2012,
        removed_at=ts(5))
    add(conn, "bait", "2012 Honda Civic LX", 200, miles=120000, year=2012)
    add(conn, "rich", "2024 Lexus ES 350", 49500, year=2024, miles=None)
    add(conn, "dup", "2012 Honda Civic LX", 6000, miles=120000, year=2012,
        last_seen=ts(1))


# ---- cohort --------------------------------------------------------------


def test_cohort_counts_every_dropout(conn):
    fleet(conn)
    cohort = market.load_cohort(conn, max_price=12000, now=NOW)
    assert cohort.tracked == 12
    assert cohort.active == 10  # 'stale' aged out, 'gone' was removed
    assert cohort.in_budget == 8  # 'rich' over cap, 'bait' under the floor
    assert cohort.unique == 7  # 'dup' is the same car+price as c1
    assert cohort.duplicates == 1
    assert cohort.stubs == 2


def test_dedupe_keeps_the_most_recently_seen_row(conn):
    fleet(conn)
    cohort = market.load_cohort(conn, max_price=12000, now=NOW)
    civic = [row for row in cohort.rows if row["listing_id"] in ("c1", "dup")]
    assert len(civic) == 1 and civic[0]["listing_id"] == "dup"


def test_caps_come_from_active_watches_when_not_passed(conn):
    from mcraigs.v2 import watches

    watches.upsert_watch(conn, "cars", "https://x.test/cta?cat=cta", 12000, 140000)
    fleet(conn)
    assert market.load_cohort(conn, now=NOW).max_price == 12000


def test_mileage_ceiling_excludes_only_when_known(conn):
    add(conn, "over", "2012 Honda Civic", 6000, miles=200000, year=2012)
    add(conn, "unknown", "2012 Honda Civic", 6000, miles=None, year=2012)
    cohort = market.load_cohort(conn, max_price=12000, max_miles=140000, now=NOW)
    ids = {row["listing_id"] for row in cohort.rows}
    assert ids == {"unknown"}


# ---- watch-scoped cohort -------------------------------------------------


def test_scoped_cohort_counts_only_the_rows_that_search_saw(conn):
    fleet(conn)
    watch(conn, "civic", 12000, 140000)
    watch(conn, "trucks", 20000, 200000)
    for listing_id in ("c1", "c2", "c3", "c4", "c5", "c6", "dup", "bait", "rich"):
        hit(conn, listing_id, "civic")
    hit(conn, "stale", "civic", hours_ago=100)  # this search stopped returning it
    hit(conn, "gone", "civic")
    hit(conn, "f1", "trucks")

    cohort = market.load_cohort(conn, now=NOW, watch="civic")
    assert cohort.watch_name == "civic"
    assert "f1" not in {row["listing_id"] for row in cohort.rows}
    assert cohort.tracked == 11  # everything this search ever returned
    assert cohort.active == 9  # 'stale' aged out, 'gone' was removed
    assert cohort.in_budget == 7  # 'rich' over cap, 'bait' under the floor
    assert cohort.unique == 6  # c1 and 'dup' are the same car+price


def test_scoped_cohort_uses_the_hit_clock_not_the_poll_clock(conn):
    add(conn, "elsewhere", "2012 Honda Civic", 6000, year=2012, last_seen=ts(1))
    add(conn, "here", "2013 Honda Civic", 7000, year=2013, last_seen=ts(100))
    watch(conn, "civic", 12000, None)
    hit(conn, "elsewhere", "civic", hours_ago=100)  # fresh elsewhere, not here
    hit(conn, "here", "civic", hours_ago=2)  # stale everywhere else, fresh here

    cohort = market.load_cohort(conn, now=NOW, watch="civic")
    assert {row["listing_id"] for row in cohort.rows} == {"here"}


def test_scoped_cohort_uses_that_watch_budget_not_the_union(conn):
    fleet(conn)
    watch(conn, "civic", 8000, None)
    watch(conn, "trucks", 40000, None)
    for listing_id in ("c1", "c3", "c5", "rich"):
        hit(conn, listing_id, "civic")

    cohort = market.load_cohort(conn, now=NOW, watch="civic")
    assert cohort.max_price == 8000  # not the widest watch's 40000
    assert {row["listing_id"] for row in cohort.rows} == {"c1", "c5"}


def test_a_paused_watch_is_still_analysable(conn):
    """Pausing stops polling, not analysis: the market stays readable."""
    add(conn, "c1", "2012 Honda Civic", 6000, year=2012, miles=100000)
    watch(conn, "civic", 12000, None, paused=True)
    hit(conn, "c1", "civic")

    cohort = market.load_cohort(conn, now=NOW, watch="civic")
    assert cohort.unique == 1 and cohort.max_price == 12000


def test_scoped_dedupe_keeps_the_most_recent_hit(conn):
    add(conn, "c1", "2012 Honda Civic LX", 6000, year=2012, last_seen=ts(4))
    add(conn, "dup", "2012 Honda Civic LX", 6000, year=2012, last_seen=ts(3))
    watch(conn, "civic", 12000, None)
    hit(conn, "c1", "civic", hours_ago=5)
    hit(conn, "dup", "civic", hours_ago=1)

    cohort = market.load_cohort(conn, now=NOW, watch="civic")
    assert [row["listing_id"] for row in cohort.rows] == ["dup"]


def test_explicit_caps_still_win_over_the_watch(conn):
    add(conn, "c1", "2012 Honda Civic", 6000, year=2012, miles=100000)
    watch(conn, "civic", 12000, None)
    hit(conn, "c1", "civic")

    cohort = market.load_cohort(conn, max_price=7000, now=NOW, watch="civic")
    assert cohort.max_price == 7000


def test_unknown_watch_yields_an_empty_scope_not_an_error(conn):
    fleet(conn)
    cohort = market.load_cohort(conn, now=NOW, watch="dropped")
    assert cohort.rows == [] and cohort.tracked == 0
    assert cohort.watch_name == "dropped" and cohort.query is None


# ---- watch label ---------------------------------------------------------


def test_watch_label_reads_the_search_query_back_out_of_the_url(conn):
    watch(
        conn,
        "civic",
        url="https://austin.craigslist.org/search/cta?query=honda+civic&purveyor=owner",
    )
    assert market.watch_label(conn, "civic") == "honda civic"
    assert market.watch_label(conn, "missing") is None


def test_watch_label_falls_back_to_the_name(conn):
    watch(conn, "trucks")  # a non-craigslist host carries no searchable query
    assert market.watch_label(conn, "trucks") == "trucks"


def test_scoped_cohort_carries_the_search_label(conn):
    add(conn, "c1", "2012 Honda Civic", 6000, year=2012, miles=100000)
    watch(
        conn,
        "civic",
        12000,
        url="https://austin.craigslist.org/search/cta?query=honda+civic",
    )
    hit(conn, "c1", "civic")

    assert market.load_cohort(conn, now=NOW, watch="civic").query == "honda civic"
    assert market.load_cohort(conn, now=NOW).query is None


# ---- watch stats ---------------------------------------------------------


def test_watch_stats_agree_with_the_scoped_cohort_and_store_count(conn):
    fleet(conn)
    watch(conn, "civic", 12000, 140000)
    watch(conn, "trucks", 20000, 200000)
    for listing_id in ("c1", "c3", "c5", "rich"):
        hit(conn, listing_id, "civic")
    hit(conn, "f1", "trucks")

    stats = market.watch_stats(conn, "civic", now=NOW)
    cohort = market.load_cohort(conn, now=NOW, watch="civic")
    assert stats["seen"] == store.count_for_watch(conn, "civic") == 4
    assert stats["active"] == cohort.active
    assert stats["in_budget"] == cohort.in_budget == 3  # 'rich' over the cap
    assert stats["max_price"] == 12000 and stats["max_miles"] == 140000


def test_page_data_passes_the_scope_through(conn):
    add(conn, "c1", "2012 Honda Civic", 6000, year=2012, miles=100000)
    watch(conn, "civic", 12000, None)
    hit(conn, "c1", "civic")

    data = market.page_data(conn, "overview", now=NOW, watch="civic")
    assert data["cohort"].watch_name == "civic"
    assert data["cohort"].unique == 1


# ---- primitives ----------------------------------------------------------


def test_parse_ts_accepts_every_form_craigslist_emits():
    assert market.parse_ts("2026-12-02T18:23:56-0600").hour == 18
    assert market.parse_ts("2026-12-02T18:23:56-06:00").tzinfo is not None
    assert market.parse_ts("2026-12-02T18:23:56Z").tzinfo is not None
    assert market.parse_ts("2026-12-02T18:23:56+00:00") is not None
    assert market.parse_ts("") is None
    assert market.parse_ts("yesterday") is None


@pytest.mark.parametrize(
    "title, expected",
    [
        ("2012 Honda Civic LX", ("HONDA", "CIVIC")),
        ("2018 Chevy Silverado 1500", ("CHEVROLET", "SILVERADO")),
        ("2015 VW Golf Alltrack", ("VOLKSWAGEN", "GOLF")),
        ("03 Audi Allroad", ("AUDI", "ALLROAD")),
        ("1 owner infiniti g35", ("INFINITI", "G35")),
        ("For sale This Classic Car Chevrolet impala", ("CHEVROLET", "IMPALA")),
        ("2016 Mercedes-Benz C300", ("MERCEDES-BENZ", "C300")),
    ],
)
def test_parse_identity_merges_aliases(title, expected):
    assert market.parse_identity(title) == expected


def test_parse_identity_gives_up_rather_than_guessing():
    assert market.parse_identity("for sale") == ("", "")
    assert market.parse_identity("") == ("", "")


# ---- profiles ------------------------------------------------------------


def test_price_summary_is_robust_and_reports_mileage_coverage(conn):
    fleet(conn)
    summary = market.price_summary(market.load_cohort(conn, max_price=12000, now=NOW).rows)
    assert summary["n"] == 7
    assert summary["p25"] < summary["median"] < summary["p75"]
    assert summary["miles_n"] == summary["n"]  # this fixture has mileages


def test_year_profile_folds_thin_years_instead_of_dropping_them(conn):
    fleet(conn)
    profile = market.year_profile(market.load_cohort(conn, max_price=12000, now=NOW).rows)
    assert profile["years"] and all(item["n"] >= 3 for item in profile["years"])
    assert profile["folded"] > 0  # the lone 2015 Ford lives here, not silently gone


def test_make_profile_merges_chevy_into_chevrolet(conn):
    add(conn, "x1", "2012 Chevy Silverado", 9000, year=2012, miles=100000)
    add(conn, "x2", "2012 Chevrolet Silverado", 9200, year=2012, miles=101000)
    rows = market.load_cohort(conn, max_price=12000, now=NOW).rows
    items = market.make_profile(rows)
    assert [item["make"] for item in items["items"]].count("CHEVROLET") == 1
    chevy = next(item for item in items["items"] if item["make"] == "CHEVROLET")
    assert chevy["n"] == 2


def test_age_profile_counts_only_seller_posted_dates(conn):
    add(conn, "a1", "2012 Honda Civic", 6000, year=2012, posted_at=ts(24 * 3))
    add(conn, "a2", "2012 Honda Civic EX", 6200, year=2012)  # no posted date
    age = market.age_profile(market.load_cohort(conn, max_price=12000, now=NOW).rows, NOW)
    assert age["n"] == 2 and age["dated"] == 1 and age["undated"] == 1
    assert dict(age["buckets"])["0-7d"] == 1  # only the dated car is bucketed
    assert age["median_days"] == 3


def test_first_seen_never_inflates_the_age_histogram(conn):
    for index in range(5):
        # distinct prices: identical title+price is one car by the dedupe rule
        add(conn, f"n{index}", "2012 Honda Civic", 6000 + index, year=2012)  # seen today
    add(conn, "old", "2011 Honda Civic", 5900, year=2011, posted_at=ts(24 * 25))
    age = market.age_profile(market.load_cohort(conn, max_price=12000, now=NOW).rows, NOW)
    buckets = dict(age["buckets"])
    assert buckets["0-7d"] == 0  # five cars seen today do not become five new listings
    assert buckets["22-30d"] == 1
    assert age["undated"] == 5 and age["dated"] == 1

    text, _ = cards.market_card(
        "age", market.page_data(conn, "age", now=NOW, watch=None)
    )
    assert "posted 1/6" in text and "5 no date" in text


# ---- standouts -----------------------------------------------------------


def test_standouts_flags_the_car_far_under_its_comps(conn):
    fleet(conn)
    picks = market.standouts(market.load_cohort(conn, max_price=12000, now=NOW).rows)
    top = picks[0]
    assert top["residual"] <= -0.10
    assert top["comp_n"] >= 5
    assert top["basis"].startswith("HONDA CIVIC")


def test_standouts_suppresses_rows_without_enough_comps(conn):
    add(conn, "solo", "2012 Honda Civic", 4000, year=2012, miles=120000)
    picks = market.standouts(market.load_cohort(conn, max_price=12000, now=NOW).rows)
    assert picks == []  # one car is not a market


def test_standouts_never_promotes_a_salvage_title(conn):
    fleet(conn)
    add(conn, "salv", "2012 Honda Civic salvaged", 3000, year=2012, miles=120000)
    picks = market.standouts(market.load_cohort(conn, max_price=12000, now=NOW).rows)
    assert all("salv" not in pick["listing_id"] for pick in picks)


def test_standouts_treats_a_suspiciously_cheap_car_as_bait(conn):
    fleet(conn)
    # $2,000 against a ~$7,000 Civic pool is a down-payment teaser, not a deal
    add(conn, "bait2", "2012 Honda Civic LX clean", 2000, year=2012, miles=120000)
    picks = market.standouts(market.load_cohort(conn, max_price=12000, now=NOW).rows)
    assert all(pick["listing_id"] != "bait2" for pick in picks)


def test_standouts_needs_a_known_mileage(conn):
    fleet(conn)
    add(conn, "nomiles", "2012 Honda Civic LX", 4000, year=2012, miles=None)
    picks = market.standouts(market.load_cohort(conn, max_price=12000, now=NOW).rows)
    assert all(pick["listing_id"] != "nomiles" for pick in picks)


# ---- rendering -----------------------------------------------------------


def test_every_page_renders_under_the_telegram_limit(conn):
    fleet(conn)
    for page in cards.MARKET_PAGES:
        data = market.page_data(conn, page, now=NOW)
        text, markup = cards.market_card(page, data)
        assert len(text) < 3900, f"{page} is too long for one message"
        assert "Market" in text or "Not enough" in text
        assert markup["inline_keyboard"][0][1]["callback_data"] == "mk:overview"


def test_no_page_emits_html_telegram_cannot_parse(conn):
    """Regression: a '<2k' band label was read as an opening tag by Telegram.

    The dashboard is the only surface sent with parse_mode=HTML, so any stray
    '<' or '&' in generated text is a hard delivery failure. Strip the tags we
    do emit and assert nothing markup-ish survives.
    """
    fleet(conn)
    for page in cards.MARKET_PAGES:
        text, _ = cards.market_card(page, market.page_data(conn, page, now=NOW))
        leftover = text.replace("<pre>", "").replace("</pre>", "")
        assert "<" not in leftover, f"{page} emits a tag-like fragment"
        assert "&" not in leftover.replace("&amp;", ""), f"{page} emits a raw ampersand"


def test_value_page_escapes_html_in_titles(conn):
    add(conn, "cheap", "2012 Honda Civic LX & <b>deal</b>", 6500, year=2013, miles=115000)
    for index in range(6):
        add(conn, f"p{index}", f"2013 Honda Civic EX {index}", 9000, year=2013,
            miles=115000)
    text, markup = cards.market_card("value", market.page_data(conn, "value", now=NOW))
    assert "&amp;" in text  # escaped, so Telegram's HTML parser stays happy
    assert "<b>" not in text
    # nav row first, one link per pick last, with the dashboard row between
    assert markup["inline_keyboard"][0][1]["callback_data"] == "mk:overview"
    assert markup["inline_keyboard"][-1][0]["url"] == "https://x.test/cheap"


def test_empty_pool_gets_a_sentence_not_a_crash(tmp_path):
    empty = store.connect(tmp_path / "empty.db")
    text, markup = cards.market_card("overview", market.page_data(empty, "overview", now=NOW))
    assert "Not enough data yet" in text
    assert markup["inline_keyboard"]


def test_an_empty_search_names_itself_and_keeps_its_scope(conn):
    watch(
        conn,
        "civic",
        12000,
        url="https://austin.craigslist.org/search/cta?query=honda+civic",
    )
    text, markup = cards.market_card(
        "overview", market.page_data(conn, "overview", now=NOW, watch="civic")
    )
    assert "no results yet" in text and "honda civic" in text
    assert "Not enough data yet" not in text
    assert markup["inline_keyboard"][0][1]["callback_data"] == "mk:civic:overview"


def test_unknown_page_falls_back_to_overview(conn):
    fleet(conn)
    text, _ = cards.market_card("nonsense", market.page_data(conn, "overview", now=NOW))
    assert "Overview" in text


def test_search_context_describes_one_search(conn):
    add(conn, "c1", "2012 Honda Civic", 6000, year=2012, miles=100000)
    watch(
        conn,
        "civic",
        12000,
        140000,
        url="https://austin.craigslist.org/search/cta?query=honda+civic&postal=78759",
    )
    hit(conn, "c1", "civic")
    conn.execute(
        "INSERT INTO poll_health (watch_name, ts, ok, result_count) VALUES (?,?,?,?)",
        ("civic", ts(0.4), 1, 12),
    )
    conn.execute("UPDATE watches SET last_polled_at = ? WHERE name = 'civic'", (ts(0.3),))
    conn.execute(
        "INSERT INTO watch_history"
        " (watch_name, url, keywords, max_price, max_miles, reason, changed_at)"
        " VALUES (?,?,?,?,?,?,?)",
        ("civic", "https://x.test/s?query=honda+civic", "honda civic",
         12000, 140000, "keywords", ts(5)),
    )
    conn.commit()

    ctx = market.search_context(conn, "civic", now=NOW)
    assert ctx["keywords"] == "honda civic"
    assert ctx["max_price"] == 12000 and ctx["max_miles"] == 140000
    assert ctx["paused"] is False and ctx["poll_ok"] is True
    assert 0.3 <= ctx["last_poll_age"] < 0.6
    assert ctx["changed_reason"] == "keywords" and ctx["changed_age"] == 5
    # one source: the numbers and the description travel together
    stats = market.watch_stats(conn, "civic", now=NOW)
    assert stats["keywords"] == "honda civic" and stats["in_budget"] == 1


def test_market_header_names_both_caps_and_the_search_state(conn):
    add(conn, "c1", "2015 Honda Odyssey", 6000, year=2015, miles=100000)
    watch(
        conn,
        "odyssey",
        8000,
        140000,
        paused=True,
        url="https://austin.craigslist.org/search/cta?query=honda+odyssey",
    )
    hit(conn, "c1", "odyssey")
    conn.execute(
        "INSERT INTO watch_history"
        " (watch_name, url, keywords, max_price, max_miles, reason, changed_at)"
        " VALUES (?,?,?,?,?,?,?)",
        ("odyssey", "https://x.test/s?query=honda+odyssey", "honda odyssey",
         8000, 140000, "keywords", ts(3)),
    )
    conn.commit()

    text, _ = cards.market_card(
        "overview", market.page_data(conn, "overview", now=NOW, watch="odyssey")
    )
    assert "honda odyssey" in text
    assert "\u2264$8k / 140k mi" in text  # the cap that decides "in budget"
    assert "paused" in text  # a paused search still analyses, and says so
    assert "search changed 3h ago" in text


def test_watches_card_shows_what_each_search_asks_for(tmp_path):
    conn = store.connect(tmp_path / "cars.db")
    watches.upsert_watch(conn, "odyssey", "https://x.test/s?query=honda+odyssey", 8000, 140000)
    item = watches.list_watches(conn)[0]
    stats = {
        "seen": 9,
        "active": 8,
        "in_budget": 7,
        "unique": 7,
        "keywords": "honda odyssey",
        "last_poll_age": 0.2,
    }
    text, _ = cards.watches_card([(item, stats)])
    assert "honda odyssey" in text  # the search itself, not just its slug
    assert "7 in budget" in text and "9 seen" in text
    assert "poll 12m" in text


def test_a_keyword_edit_starts_a_fresh_pool_without_deleting_anything(conn):
    add(conn, "old1", "2012 Honda Civic", 6000, year=2012, miles=100000, posted_at=ts(24))
    add(conn, "old2", "2013 Honda Civic EX", 7000, year=2013, miles=100000, posted_at=ts(24))
    add(conn, "new1", "2015 Honda Odyssey", 6200, year=2015, miles=100000, posted_at=ts(2))
    watch(conn, "vans", 12000, url="https://x.test/s?query=honda+odyssey")
    hit(conn, "old1", "vans", hours_ago=30)
    hit(conn, "old2", "vans", hours_ago=30)
    hit(conn, "new1", "vans", hours_ago=1)

    conn.execute(
        "INSERT INTO watch_history"
        " (watch_name, url, keywords, max_price, max_miles, reason, changed_at)"
        " VALUES (?,?,?,?,?,?,?)",
        ("vans", "https://x.test/s?query=honda+odyssey", "honda odyssey",
         12000, None, "keywords", ts(20)),
    )
    conn.commit()

    cohort = market.load_cohort(conn, watch="vans", now=NOW)
    assert [row["listing_id"] for row in cohort.rows] == ["new1"]  # the query it asks now
    assert cohort.tracked == 1
    # nothing was deleted: the old query's hits are still on disk for analysis
    assert store.count_for_watch(conn, "vans") == 3


def test_a_budget_change_does_not_reset_the_pool(conn):
    add(conn, "c1", "2012 Honda Civic", 6000, year=2012, miles=100000, posted_at=ts(24))
    add(conn, "c2", "2013 Honda Civic EX", 7000, year=2013, miles=100000, posted_at=ts(24))
    watch(conn, "civic", 8000, url="https://x.test/s?query=honda+civic")
    hit(conn, "c1", "civic", hours_ago=30)
    hit(conn, "c2", "civic", hours_ago=30)
    conn.execute(
        "INSERT INTO watch_history"
        " (watch_name, url, keywords, max_price, max_miles, reason, changed_at)"
        " VALUES (?,?,?,?,?,?,?)",
        ("civic", "https://x.test/s?query=honda+civic", "honda civic",
         10000, None, "limits", ts(20)),
    )
    conn.commit()

    # same query, wider budget: the cars it returned are still its pool
    assert market.load_cohort(conn, watch="civic", now=NOW).tracked == 2


def test_a_car_page_names_the_search_that_found_it(conn):
    add(conn, "c1", "2012 Honda Civic", 6000, year=2012, miles=100000, posted_at=ts(24 * 3))
    watch(conn, "civic", 12000, url="https://x.test/s?query=honda+civic")
    hit(conn, "c1", "civic")

    detail = market.car_detail(conn, "c1", now=NOW, watch="civic")
    assert detail["found_by"] == ["civic"]

    # inside its own search the header already says who it is: no noise line
    scoped_text, scoped = cards.car_card(detail, "civic")
    assert "found" not in scoped_text
    callbacks = [b.get("callback_data") for row in scoped["inline_keyboard"] for b in row]
    assert "mk:civic:overview" in callbacks  # one tap back into the search
    assert scoped["inline_keyboard"][-1][0]["callback_data"] == "cr:civic:b2p0"

    # from the unscoped pool, provenance is the only place it can be said
    loose_text, _ = cards.car_card(detail, None)
    assert "found  civic" in loose_text

    # and a car two searches caught names both
    watch(conn, "vans", 15000, url="https://x.test/s?query=minivan")
    hit(conn, "c1", "vans")
    shared = market.car_detail(conn, "c1", now=NOW, watch="civic")
    shared_text, _ = cards.car_card(shared, "civic")
    assert "found  civic, vans" in shared_text


def test_header_names_the_scoped_search_with_matching_counts(conn):
    add(conn, "c1", "2012 Honda Civic", 6000, year=2012, miles=100000)
    add(conn, "c2", "2013 Honda Civic", 7000, year=2013, miles=100000)
    watch(
        conn,
        "civic",
        12000,
        url="https://austin.craigslist.org/search/cta?query=honda+civic",
    )
    hit(conn, "c1", "civic")
    hit(conn, "c2", "civic")

    text, _ = cards.market_card(
        "overview", market.page_data(conn, "overview", now=NOW, watch="civic")
    )
    assert "honda civic" in text
    assert "all searches" not in text
    assert "2 in budget" in text and "2 active" in text and "2 unique" in text


def test_header_escapes_a_search_query_that_looks_like_html(conn):
    add(conn, "c1", "2012 Honda Civic", 6000, year=2012, miles=100000)
    watch(
        conn,
        "civic",
        12000,
        url="https://austin.craigslist.org/search/cta?query=civic+%26+accord",
    )
    hit(conn, "c1", "civic")

    text, _ = cards.market_card(
        "overview", market.page_data(conn, "overview", now=NOW, watch="civic")
    )
    assert "&amp;" in text
    assert "&" not in text.replace("&amp;", "")


def test_scoped_nav_callbacks_carry_the_watch(conn):
    add(conn, "c1", "2012 Honda Civic", 6000, year=2012, miles=100000)
    watch(conn, "civic", 12000)
    hit(conn, "c1", "civic")

    for page in cards.MARKET_PAGES:
        _, markup = cards.market_card(
            page, market.page_data(conn, page, now=NOW, watch="civic")
        )
        callbacks = [
            button["callback_data"]
            for row in markup["inline_keyboard"]
            for button in row
            if "callback_data" in button
        ]
        pages = [
            cb for cb in callbacks if cb not in ("mk:home", "wk:home", "hm:home")
        ]
        # Nav stays on mk:<watch>:<page>; band taps open cars on cr:<watch>:...
        assert pages and all(
            cb.startswith("mk:civic:") or cb.startswith("cr:civic:") for cb in pages
        )
        assert all(len(cb.encode("utf-8")) <= 64 for cb in callbacks)


def test_nav_callbacks_fit_even_for_a_long_watch_name(conn):
    name = "a" * 40
    add(conn, "c1", "2012 Honda Civic", 6000, year=2012, miles=100000)
    watch(conn, name, 12000)
    hit(conn, "c1", name)

    for page in cards.MARKET_PAGES:
        _, markup = cards.market_card(
            page, market.page_data(conn, page, now=NOW, watch=name)
        )
        for row in markup["inline_keyboard"]:
            for button in row:
                data = button.get("callback_data")
                assert data is None or len(data.encode("utf-8")) <= 64


# ---- drill-down: from a band to the cars in it ----------------------------


def test_a_band_button_opens_exactly_that_bands_cars(conn):
    add(conn, "b0", "2010 Honda Civic", 1800, miles=100000, year=2010, posted_at=ts(3))
    add(conn, "b1", "2011 Honda Civic", 3900, miles=100000, year=2011, posted_at=ts(2))
    add(conn, "b2", "2012 Honda Civic", 4100, miles=100000, year=2012, posted_at=ts(1))
    watch(conn, "civic", 12000)
    for lid in ("b0", "b1", "b2"):
        hit(conn, lid, "civic")

    _, markup = cards.market_card(
        "overview", market.page_data(conn, "overview", now=NOW, watch="civic")
    )
    taps = [
        button["callback_data"]
        for row in markup["inline_keyboard"]
        for button in row
        if button.get("callback_data", "").startswith("cr:")
    ]
    assert taps == ["cr:civic:b0", "cr:civic:b1", "cr:civic:b2"]  # empty bands: no button

    cars = market.page_data(conn, "car", now=NOW, watch="civic", band=2)["cars"]
    assert [car["listing_id"] for car in cars["items"]] == ["b2"]
    assert cars["total"] == 1 and cars["label"] == "4-6k"
    # the band's own count and the list it opens always agree
    bands = dict(market.price_bands(market.load_cohort(conn, watch="civic", now=NOW).rows,
                                   ceiling=12000))
    for index, (label, count) in enumerate(bands.items()):
        listed = market.page_data(conn, "car", now=NOW, watch="civic", band=index)["cars"]
        assert listed["total"] == count


def test_car_list_pages_through_a_band_once(conn):
    for index in range(11):
        add(conn, f"c{index}", f"2012 Honda Civic {index}", 5000, miles=100000, year=2012,
            posted_at=ts(index + 1))
        hit(conn, f"c{index}", "civic")
    watch(conn, "civic", 12000)

    first = market.page_data(conn, "car", now=NOW, watch="civic", band=2)["cars"]
    second = market.page_data(conn, "car", now=NOW, watch="civic", band=2, index=1)["cars"]
    assert first["total"] == 11 and first["pages"] == 2
    assert len(first["items"]) == 8 and len(second["items"]) == 3
    listed = [car["listing_id"] for car in first["items"] + second["items"]]
    assert len(set(listed)) == 11  # every car exactly once
    assert listed[0] == "c0"  # newest first
    clamped = market.page_data(conn, "car", now=NOW, watch="civic", band=2, index=99)["cars"]
    assert clamped["index"] == 1  # out-of-range page lands on the last one


def test_car_tokens_round_trip_and_junk_is_safe():
    assert market.parse_car_token("b2p1") == (2, 1)
    assert market.parse_car_token("b0") == (0, 0)
    assert market.parse_car_token("p7") == (None, 7)
    assert market.parse_car_token(None) == (None, 0)
    assert market.parse_car_token("nonsense!") == (None, 0)
    assert market.car_token(3, 4) == "b3p4"
    assert market.car_token(None, 0) == "p0"
    assert market.band_of(2000) == 0 and market.band_of(2001) == 1
    assert market.band_of(None) is None and market.band_of(0) is None


def test_car_page_reads_what_was_stored_and_says_unknown(conn):
    add(conn, "full", "2012 Honda Civic <LX> & co", 6000, miles=120000, year=2012,
        posted_at=ts(48), title_status="clean")
    conn.execute(
        "UPDATE listings SET attrs = ? WHERE listing_id = 'full'",
        ('{"auto_bodytype":"sedan","auto_transmission":"automatic"}',),
    )
    conn.commit()
    watch(conn, "civic", 12000)
    hit(conn, "full", "civic")

    text, markup = cards.car_card(market.car_detail(conn, "full", now=NOW), "civic")
    assert "price  $6,000" in text and "miles  120,000 mi" in text
    assert "year   2012" in text and "sedan" in text and "2d ago" in text
    assert "&lt;LX&gt;" in text and "&amp;" in text  # escaped inside <pre>
    assert "price  unknown" not in text and "miles  unknown" not in text
    assert "seller unknown" in text  # the fixture stores no seller: never invented
    assert "tg:full:shortlist" in [
        b.get("callback_data") for row in markup["inline_keyboard"] for b in row
    ]

    add(conn, "bare", "CAR", 5800)
    bare = cards.car_card(market.car_detail(conn, "bare", now=NOW), "civic")[0]
    assert bare.count("unknown") >= 3  # never blank, never a zero


def test_a_car_with_no_posted_date_does_not_claim_to_be_new(conn):
    # seven days ago, never enriched: last_seen is fresh, posted_at is missing
    add(conn, "sparse", "Buick Off-Road-Master Wagon", 2900, last_seen=ts(1))
    conn.execute("UPDATE listings SET first_seen = ? WHERE listing_id = 'sparse'", (ts(24 * 7),))
    conn.commit()

    detail = market.car_detail(conn, "sparse", now=NOW)
    assert detail["days_source"] == "seen"  # not "posted"
    text = cards.car_card(detail, "civic")[0]
    assert "listed unknown" in text
    assert "seen   7d ago" in text  # when we first picked it up, labelled as such
    assert "listed 0d" not in text

    add(conn, "posted", "2012 Honda Civic", 6000, posted_at=ts(24 * 9))
    posted_detail = market.car_detail(conn, "posted", now=NOW)
    assert posted_detail["days_source"] == "posted"
    posted_text = cards.car_card(posted_detail, "civic")[0]
    assert "listed 9d ago" in posted_text
    assert "seen" not in posted_text  # one clock only, and it is the seller's


def test_back_returns_to_the_screen_the_car_was_on(conn):
    for index in range(10):
        add(conn, f"c{index}", f"2012 Honda Civic {index}", 5000, miles=100000, year=2012,
            posted_at=ts(index + 1))
        hit(conn, f"c{index}", "civic")
    watch(conn, "civic", 12000)

    detail = market.car_detail(conn, "c9", now=NOW, watch="civic")  # oldest = last on page 2
    assert detail["band"] == 2 and detail["page"] == 1
    _, markup = cards.car_card(detail, "civic")
    assert markup["inline_keyboard"][-1][0]["callback_data"] == "cr:civic:b2p1"


def test_car_callbacks_fit_even_for_a_long_watch_name(conn):
    name = "a" * 32
    add(conn, "c1", "2012 Honda Civic", 6000, miles=100000, year=2012, posted_at=ts(2))
    watch(conn, name, 12000)
    hit(conn, "c1", name)

    text, markup = cards.car_list_card(
        market.page_data(conn, "car", now=NOW, watch=name, band=2)
    )
    detail = market.car_detail(conn, "c1", now=NOW, watch=name)
    car_text, car_markup = cards.car_card(detail, name)
    for board in (markup, car_markup):
        for row in board["inline_keyboard"]:
            for button in row:
                assert len(button.get("callback_data", "").encode()) <= 64
    assert len(text) < 3900 and len(car_text) < 3900
    assert "<LX>" not in text  # no raw angle brackets reach Telegram's parser


def test_the_unscoped_pool_still_reaches_its_cars(conn):
    add(conn, "c1", "2012 Honda Civic", 6000, miles=100000, year=2012, posted_at=ts(2))
    text, markup = cards.car_list_card(market.page_data(conn, "car", now=NOW, band=2))
    assert "Honda Civic" in text
    assert markup["inline_keyboard"][1][0]["callback_data"] == "cc:-:c1"
    detail = market.car_detail(conn, "c1", now=NOW)
    _, car_markup = cards.car_card(detail, None)
    assert car_markup["inline_keyboard"][-1][0]["callback_data"] == "cr:-:b2p0"


# ---- a car card: the same facts on every card ------------------------------


def fact_lines(text: str) -> list[str]:
    """The indented fact lines of a car list - the ones under each name.

    The `<pre>` tag rides on the first and last line, so it is stripped before
    measuring: a column count is about what the owner reads.
    """
    body = text.replace("<pre>", "").replace("</pre>", "")
    return [line for line in body.splitlines() if line.startswith("   ")]


def test_a_car_card_keeps_the_sellers_exact_price(conn):
    """$1,195 and $1,240 are different cars; "$1.2k" twice is not a deal list."""
    add(conn, "p1", "2005 Honda Civic LX", 1195, year=2005, posted_at=ts(5))
    add(conn, "p2", "2006 Honda Civic EX", 1240, year=2006, posted_at=ts(4))
    watch(conn, "civic", 12000)
    for lid in ("p1", "p2"):
        hit(conn, lid, "civic")

    text = cards.car_list_card(
        market.page_data(conn, "car", now=NOW, watch="civic", band=0)
    )[0]
    assert "$1,195" in text and "$1,240" in text  # dollars, not tenths of a k
    assert "$1.2k" not in text and "$1.1k" not in text


def test_a_card_never_read_in_detail_says_mi_na_instead_of_nothing(conn):
    """A field that silently disappears makes two cards look different."""
    add(conn, "bare", "2005 Honda Civic LX", 1195, year=2005, posted_at=ts(5))
    add(conn, "full", "2006 Honda Civic EX", 1240, miles=181000, year=2006, posted_at=ts(4))
    watch(conn, "civic", 12000)
    for lid in ("bare", "full"):
        hit(conn, lid, "civic")

    text = cards.car_list_card(
        market.page_data(conn, "car", now=NOW, watch="civic", band=0)
    )[0]
    assert "mi n/a" in text  # we never read that page
    assert "181k mi" in text  # we did read this one
    assert len(fact_lines(text)) == 4  # two cards, each with both fact lines


def test_a_car_card_carries_location_age_and_the_drop(conn):
    add(conn, "c1", "2012 Honda Civic LX", 11500, miles=100000, year=2012, posted_at=ts(72))
    conn.execute(
        "INSERT INTO listing_snapshots (listing_id, seen_at, price) VALUES (?,?,?)",
        ("c1", ts(96), 12000),
    )
    conn.commit()
    watch(conn, "civic", 12000)
    hit(conn, "c1", "civic")

    text = cards.car_list_card(
        market.page_data(conn, "car", now=NOW, watch="civic", band=5)
    )[0]
    assert "austin" in text  # where it is, from the search page
    assert "3d" in text  # the seller's clock, not ours
    assert "\u2193 $500" in text  # what it fell by


def test_a_long_location_never_pushes_the_drop_off_the_card(conn):
    add(conn, "c1", "2012 Honda Civic LX", 4000, miles=100000, year=2012, posted_at=ts(48))
    conn.execute(
        "UPDATE listings SET location = ? WHERE listing_id = 'c1'",
        ("hercules, pinole, san pablo, el sobrante",),
    )
    conn.execute(
        "INSERT INTO listing_snapshots (listing_id, seen_at, price) VALUES (?,?,?)",
        ("c1", ts(72), 4500),
    )
    conn.commit()
    watch(conn, "civic", 12000)
    hit(conn, "c1", "civic")

    # $4,000 sits in the 2-4k band: edges are (low, high], so never a guess.
    lines = fact_lines(
        cards.car_list_card(
            market.page_data(
                conn, "car", now=NOW, watch="civic", band=market.band_of(4000, 2000)
            )
        )[0]
    )
    assert all(len(line) <= cards.CAR_LINE for line in lines)  # a phone, not a scroll
    assert any("\u2193 $500" in line for line in lines)  # the tail survived
    assert any("\u2026" in line for line in lines)  # the location paid for it


def test_an_uncapped_pool_can_reach_its_dearest_car(conn):
    """$12k used to be the ceiling: a $60k car was counted but unopenable."""
    add(conn, "cheap", "2005 Honda Civic", 6000, year=2005)
    add(conn, "dear", "2020 Chevrolet Corvette", 60900, year=2020)

    data = market.page_data(conn, "overview", now=NOW)  # no watch: no budget cap
    assert sum(count for _, count in data["bands"]) == 2  # both cars are in a band
    assert data["bands"][-1][0] == "60-62k"  # the top band reaches the dearest car

    rows = market.load_cohort(conn, now=NOW).rows
    assert market.top_band(rows, data["band_width"]) == 62000
    assert market.top_band([{"price": None}], 2000) is None
    top = len(data["bands"]) - 1  # the band whose button opens the $60k car
    assert market.band_of(60900, 2000) == top
    listed = market.page_data(conn, "car", now=NOW, band=top)["cars"]
    assert [car["listing_id"] for car in listed["items"]] == ["dear"]



def test_every_market_page_offers_a_way_home(conn):
    add(conn, "c1", "2012 Honda Civic", 6000, year=2012, miles=100000)
    watch(conn, "civic", 12000)
    hit(conn, "c1", "civic")

    _, scoped = cards.market_card(
        "overview", market.page_data(conn, "overview", now=NOW, watch="civic")
    )
    # Home lists every search, so it is the chooser and the way out at once.
    assert scoped["inline_keyboard"][-1][1]["callback_data"] == "hm:home"
    assert scoped["inline_keyboard"][-1][0]["callback_data"] == "wk:home"

    _, unscoped = cards.market_card("overview", market.page_data(conn, "overview", now=NOW))
    assert unscoped["inline_keyboard"][-1][1]["callback_data"] == "hm:home"



# ---- flows: the price model follows the category, not the car -------------

FURNITURE_URL = "https://x.test/search?cat=fua&postal=78759&radius=50"


def test_a_furniture_watch_keeps_the_pool_a_car_watch_drops(conn):
    """The $500 bait floor is a car rule; furniture's median is $200."""
    cheap = (15, 40, 75, 120, 250, 480)
    for i, price in enumerate(cheap):
        add(conn, f"f{i}", f"lamp {i}", price, category="fua")
    watch(conn, "lamps", max_price=500, url=FURNITURE_URL)
    for i in range(len(cheap)):
        hit(conn, f"f{i}", "lamps")
    watch(conn, "cars", max_price=500)
    for i in range(len(cheap)):
        hit(conn, f"f{i}", "cars")

    furniture = market.load_cohort(conn, watch="lamps", now=NOW)
    assert furniture.flow is flows.FURNITURE
    assert furniture.in_budget == 6 and furniture.unique == 6

    cars = market.load_cohort(conn, watch="cars", now=NOW)
    assert cars.flow is flows.CARS
    assert cars.in_budget == 0  # every one of them is under the car floor


def test_a_zero_price_is_free_not_missing(conn):
    add(conn, "z1", "curb alert sofa", 0, category="fua")
    watch(conn, "free", max_price=500, url=FURNITURE_URL)
    hit(conn, "z1", "free")

    cohort = market.load_cohort(conn, watch="free", now=NOW)
    assert cohort.in_budget == 1
    assert market.price_summary(cohort.rows)["n"] == 1
    assert cards._money(0) == "free"
    assert cards._money(None) == "any"
    assert cards._k(0) == "$0"


def test_an_unpriced_listing_is_never_a_budget_match(conn):
    """No price at all is not a price of zero."""
    add(conn, "n1", "sofa, ask", None, category="fua")
    watch(conn, "free", max_price=500, url=FURNITURE_URL)
    hit(conn, "n1", "free")
    cohort = market.load_cohort(conn, watch="free", now=NOW)
    assert cohort.tracked == 1 and cohort.in_budget == 0


def test_bands_are_cut_for_the_flow_not_for_cars(conn):
    rows = [{"price": p} for p in (0, 10, 50, 90, 150, 480)]
    assert market.band_width_for(flows.FURNITURE, 500, rows) == 100
    bands = market.price_bands(rows, width=100, ceiling=500)
    assert [label for label, _ in bands] == [
        "\u2264$100", "$100-200", "$200-300", "$300-400", "$400-500"
    ]
    # $0 belongs to the first band, so the bars account for every priced row
    assert bands[0][1] == 4  # 0, 10, 50, 90
    assert sum(count for _, count in bands) == len(rows)


def test_band_width_derives_from_the_budget_when_there_is_one(conn):
    rows = [{"price": p} for p in (10, 50, 725, 5495)]
    # The watch's own cap keeps the width stable between polls, so a band
    # index in a callback keeps meaning the same prices.
    assert market.band_width_for(flows.FURNITURE, 500, rows) == 100
    assert market.band_width_for(flows.FURNITURE, 2000, rows) == 500
    # No budget at all: fall back to the pool's own spread.
    # p90 is 5,495 here, so an unbudgeted furniture pool cuts at 1,000.
    assert market.band_width_for(flows.FURNITURE, None, rows) == 1000


def test_car_bands_are_byte_identical(conn):
    rows = [{"price": p} for p in (1500, 2500, 3900)]
    assert market.band_width_for(flows.CARS, 12000, rows) == 2000
    bands = market.price_bands(rows, width=2000, ceiling=6000)
    assert [label for label, _ in bands] == ["\u22642k", "2-4k", "4-6k"]
    # 1,500 lands in "≤2k"; 2,500 and 3,900 in "2-4k"; none in "4-6k"
    assert [count for _, count in bands] == [1, 2, 0]


def test_a_furniture_item_finds_its_own_band_on_the_way_back(conn):
    add(conn, "d1", "solid oak desk", 150, category="fua")
    watch(conn, "furn", max_price=500, url=FURNITURE_URL)
    hit(conn, "d1", "furn")
    detail = market.car_detail(conn, "d1", now=NOW, watch="furn")
    assert detail["band_width"] == 100
    assert detail["band"] == 1  # $100-200
    assert detail["flow"] is flows.FURNITURE


# ---- flows: the dashboard offers the pages a flow actually has -------------


def furniture_watch(conn, name="furn", prices=(20, 60, 150, 300, 480)):
    for i, price in enumerate(prices):
        add(conn, f"f{i}", f"chair {i}", price, category="fua")
    watch(conn, name, max_price=500, url=FURNITURE_URL)
    for i in range(len(prices)):
        hit(conn, f"f{i}", name)
    return market.page_data(conn, "overview", watch=name, now=NOW)


def texts(markup):
    return [b["text"] for row in markup["inline_keyboard"] for b in row]


def calls(markup):
    return [b["callback_data"] for row in markup["inline_keyboard"] for b in row if "callback_data" in b]


def test_a_furniture_market_offers_three_pages_and_no_car_views(conn):
    data = furniture_watch(conn)
    assert data["cohort"].flow is flows.FURNITURE
    _, markup = cards.market_card("overview", data)
    buttons = calls(markup)
    assert "mk:furn:overview" in buttons
    assert any(t.startswith("1/3") for t in texts(markup))
    for gone in ("years", "makes", "value", "price"):
        assert f"mk:furn:{gone}" not in buttons, gone


def test_a_car_market_still_offers_all_six_pages(conn):
    add(conn, "c1", "2012 Honda Civic LX", 6000, miles=100000, year=2012)
    watch(conn, "civic", max_price=12000, max_miles=140000)  # url path says /search/cta
    hit(conn, "c1", "civic")
    data = market.page_data(conn, "overview", watch="civic", now=NOW)
    assert data["cohort"].flow is flows.CARS
    assert cards.pages_for(data["cohort"].flow) == cards.MARKET_PAGES
    _, markup = cards.market_card("overview", data)
    assert any(t.startswith("1/6") for t in texts(markup))
    # The nav cycles: one step each way from Overview is Value and Price.
    assert "mk:civic:value" in calls(markup)
    assert "mk:civic:price" in calls(markup)


def test_asking_a_furniture_watch_for_years_lands_on_its_own_first_page(conn):
    """A stale callback must not crash or render a box of unknown years."""
    data = market.page_data(conn, "years", watch="furn", now=NOW)
    data = furniture_watch(conn)  # rows for the same watch
    data["page"] = "years"
    text, markup = cards.market_card("years", data)
    assert "Years" not in text.split("\n")[1]
    assert any(t.startswith("1/3") for t in texts(markup))


def test_the_items_page_lists_the_flow_and_can_refresh_itself(conn):
    furniture_watch(conn)
    data = market.page_data(conn, "items", watch="furn", now=NOW)
    text, markup = cards.market_card("items", data)
    assert "Items \u00b7" in text
    assert "Cars \u00b7" not in text
    buttons = calls(markup)
    assert any(cb.startswith("cr:furn:") for cb in buttons)
    assert "hm:home" in buttons and "wk:home" in buttons


def test_an_item_card_never_prints_a_car_field_it_does_not_have(conn):
    """A chair has no odometer and no model year, so it says neither."""
    furniture_watch(conn)
    text = cards.market_card(
        "items", market.page_data(conn, "items", watch="furn", now=NOW)
    )[0]
    assert "mi n/a" not in text and "yr n/a" not in text
    assert "$20" in text and "$480" in text  # exact prices, still dollars
    assert all(len(line) <= cards.CAR_LINE for line in fact_lines(text))


def test_the_list_refresh_keeps_its_band_and_page(conn):
    """Tapping the count re-renders this screen, not the unfiltered list."""
    furniture_watch(conn)
    data = market.page_data(conn, "items", watch="furn", band=1, index=0, now=NOW)
    _, markup = cards.market_card("items", data)
    refresh = [cb for cb in calls(markup) if cb.startswith("cr:furn:b")]
    assert refresh, calls(markup)


def test_a_car_list_still_says_cars(conn):
    add(conn, "c1", "2012 Honda Civic LX", 6000, miles=100000, year=2012)
    watch(conn, "civic", max_price=12000, max_miles=140000)
    hit(conn, "c1", "civic")
    data = market.page_data(conn, "items", watch="civic", now=NOW)
    text, markup = cards.market_card("items", data)
    assert "Cars \u00b7" in text
    assert "1 cars" in texts(markup)  # the count button re-renders this screen


# ---- flows: one listing's page says what that category actually has --------


def test_a_furniture_item_page_shows_furniture_facts_and_no_car_fields(conn):
    add(conn, "d1", "mid century walnut credenza", 0, category="fua")
    conn.execute(
        "UPDATE listings SET attrs = ? WHERE listing_id = 'd1'",
        ('{"condition": "excellent", "sale_size": "72 x 20 x 30",'
         ' "sale_manufacturer": "knoll", "auto_vin": "1HGCM"}',),
    )
    conn.commit()
    watch(conn, "furn", max_price=500, url=FURNITURE_URL)
    hit(conn, "d1", "furn")

    detail = market.car_detail(conn, "d1", now=NOW, watch="furn")
    text, markup = cards.car_card(detail, "furn")
    assert text.startswith(flows.FURNITURE.emoji)
    assert "condition" in text and "excellent" in text
    assert "size" in text and "72 x 20 x 30" in text
    assert "make" in text and "knoll" in text
    assert "vin" not in text  # a car attribute on a listing that is not a car
    for car_field in ("miles", "year", "title"):
        assert car_field not in text, car_field
    assert "free" in text  # a $0 listing, rendered honestly
    assert any("Back to items" in b["text"] for r in markup["inline_keyboard"] for b in r)


def test_a_car_item_page_still_shows_every_car_field(conn):
    add(
        conn, "c1", "2012 Honda Civic LX", 5000,
        miles=100000, year=2012, title_status="clean", category="cta",
    )
    watch(conn, "civic", max_price=12000)
    hit(conn, "c1", "civic")
    detail = market.car_detail(conn, "c1", now=NOW, watch="civic")
    text, markup = cards.car_card(detail, "civic")
    assert text.startswith(flows.CARS.emoji)
    assert "100,000 mi" in text and "2012" in text and "clean" in text
    assert any("Back to cars" in b["text"] for r in markup["inline_keyboard"] for b in r)


def test_an_alert_for_furniture_has_no_mileage_line(conn):
    add(conn, "d1", "oak dining table", 40, category="fua")
    listing = store.get_listing(conn, "d1")

    furn_text, _ = cards.alert_card(listing, "furn", flow=flows.FURNITURE)
    assert furn_text.startswith(flows.FURNITURE.emoji)
    assert "mileage" not in furn_text and "mi " not in furn_text

    car_text, _ = cards.alert_card(listing, "civic")
    assert car_text.startswith(flows.CARS.emoji)
    assert "mileage n/a" in car_text


def poll_health(conn, watch_name, result_count, hours_ago=0.1):
    conn.execute(
        "INSERT INTO poll_health (watch_name, ts, ok, result_count) VALUES (?,?,?,?)",
        (watch_name, ts(hours_ago), 1, result_count),
    )
    conn.commit()


def test_a_pool_at_craigslist_cap_says_it_is_a_window(conn):
    """~360 rows is the page size, not the market (measured 2026-12-03)."""
    furniture_watch(conn)
    poll_health(conn, "furn", 356)
    data = market.page_data(conn, "overview", watch="furn", now=NOW)
    text, _ = cards.market_card("overview", data)
    assert "window: 356 rows is Craigslist's cap" in text


def test_a_small_pool_is_not_labelled_a_window(conn):
    furniture_watch(conn)
    poll_health(conn, "furn", 9)
    data = market.page_data(conn, "overview", watch="furn", now=NOW)
    text, _ = cards.market_card("overview", data)
    assert "window:" not in text
