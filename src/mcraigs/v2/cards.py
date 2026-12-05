"""v2 cards: every Telegram message rendered as (text, markup dict).

Pure functions - no PTB imports, no network - so cards and buttons are
unit-testable. The UI layer merely sends what these return; callback data
stays under Telegram's 64-byte limit by construction.

Callback data is one flat namespace, split by `telegram_ui.on_callback` on its
first field. These grammars are the contract between the two files:

    hm:home|shortlist|add|paste     dashboard routes
    fl:<flow>                       flow picker (cars, furniture, ...)
    st:<name>:<price>:<miles>:<verb>[:<value>]
                                    setup card. A limit encodes "none" as "x",
                                    so the field count never changes. `verb` is
                                    p (price), m (miles), a (area), y (listed
                                    by: o/d/a), q (keywords), rn (rename) or
                                    go (create). A value of "c" on p/m/a means
                                    "ask me to type it instead".
    wk:home                         /watches dashboard
    wk:<name>:pause|resume|edit|drop
    mk:home|<page>                  market chooser, or an unscoped page
    mk:<name>:<page>                one page, scoped to one search
    cr:<name|->:<token>             one screen of cars; "-" is all searches and
                                    the token is "b2p1" (band 2, page 1) or "p3"
    cc:<name|->:<listing_id>        one car
    al:<listing_id>                 one row of an alert digest
    tg:<listing_id>:shortlist|unshortlist|hide|unhide

`st:` is the only variable-arity grammar, so it is split by hand; every other
namespace is length-checked before it is dispatched.
"""

from __future__ import annotations

import html
from dataclasses import dataclass
from datetime import datetime

from mcraigs.v2 import flows, market, scraper, store, watches
from mcraigs.v2.urlseed import Seed, purveyor_from_url

PRICE_PRESETS = (8000, 10000, 12000, 15000)
MILES_PRESETS = (100000, 120000, 150000)
RADIUS_PRESETS = (25, 50, 100)
NONE = "x"  # callback-data encoding for "no limit"


def price_choices(current: int | None) -> tuple[int, int]:
    """Lower/higher around the current cap: ±$2,000, floor $500."""
    if current is None:
        return 8000, 12000
    return max(500, current - 2000), current + 2000


def miles_choices(current: int | None) -> tuple[int, int]:
    """Lower/higher around the current ceiling: ±20k, floor 10k."""
    if current is None:
        return 100000, 140000
    return max(10000, current - 20000), current + 20000


def radius_choices(current: int | None) -> tuple[int, int]:
    """Lower/higher around the current radius: ±25 mi, floor 5."""
    if current is None:
        return 25, 50
    return max(5, current - 25), current + 25


def _money(value: int | None) -> str:
    """'$8,500', or 'free' for a real $0 - None means no ceiling at all."""
    if value is None:
        return "any"
    if value == 0:
        return "free"  # a real $0 listing, not an absent one
    return f"${value:,}"


def _miles(value: int | None) -> str:
    """'120k mi', or 'any miles' when the watch has no mileage ceiling."""
    return f"{value // 1000}k mi" if value else "any miles"


def _encode(value: int | None) -> str:
    """Callback-safe limit: `NONE` stands in for None, so fields never vanish."""
    return str(value) if value else NONE


def _decode(value: str) -> int | None:
    """Inverse of `_encode`: `NONE` back to None, anything else parsed as int."""
    return None if value == NONE else int(value)


@dataclass(frozen=True)
class SetupTap:
    """One tap on the setup card, decoded from its `st:` callback data.

    `price` and `miles` are the limits as drawn on that card; `value` is the
    extra field the verb needs - a preset amount, "c" for "ask me to type it",
    or o/d/a for who may list. Decoding lives beside the grammar so the two
    cannot drift apart, and the UI layer never parses callback data itself.
    """

    name: str
    price: int | None
    miles: int | None
    verb: str
    value: str = ""


def parse_setup(parts: list[str]) -> SetupTap:
    """Decode `st:<name>:<price>:<miles>:<verb>[:<value>]` into a SetupTap.

    A payload too short to be a setup tap raises ValueError, exactly as the
    positional unpack this replaces did; Telegram only ever sends the buttons
    this module built, so that is a bug rather than input to handle.
    """
    _, name, price_raw, miles_raw, verb = parts[:5]
    return SetupTap(
        name=name,
        price=_decode(price_raw),
        miles=_decode(miles_raw),
        verb=verb,
        value=parts[5] if len(parts) > 5 else "",
    )


# The four exits every card can carry. They are built once so the emoji, the
# label and the callback data cannot drift between screens - a Home that says
# "hm:home" on one card and "hm:start" on another is a dead end.
def _home() -> dict:
    return {"text": "\U0001f3e0 Home", "callback_data": "hm:home"}


def _watches() -> dict:
    return {"text": "\U0001f4e1 Watches", "callback_data": "wk:home"}


def _shortlist() -> dict:
    return {"text": "\u2b50 Shortlist", "callback_data": "hm:shortlist"}


def _refresh(data: str) -> dict:
    """Re-render the card you are looking at; `data` is the route that redraws it."""
    return {"text": "\U0001f504 Refresh", "callback_data": data}


def home_only() -> dict:
    """The one button a plain-text card needs so it is never a dead end."""
    return {"inline_keyboard": [[_home()]]}


def _stamp(moment: datetime | None = None) -> str:
    """When these numbers were read, with the date and the bot's own zone.

    A dashboard without a clock lies by omission: the counts are a snapshot,
    and nothing pushes a redraw when a poll lands. The zone is printed because
    "23:09" alone is not a fact - the container runs America/Chicago, so this
    reads CST or CDT depending on the season, and says which.
    """
    now = moment or datetime.now()
    # Always the bot's own zone: a UTC moment handed in here must not render as
    # UTC, or two cards on one screen would disagree about when "now" is.
    # Seconds, because a dashboard whose stamp only moves every minute cannot
    # answer the one question a Refresh button is asked: did that do anything?
    return f"as of {now.astimezone().strftime('%Y-%m-%d %H:%M:%S %Z')}"


def setup_card(seed: Seed, max_price: int | None, max_miles: int | None) -> tuple[str, dict]:
    """The paste-a-URL confirmation: budgets as presets, then activate."""
    flow = flows.for_url(seed.url)
    purveyor = purveyor_from_url(seed.url)
    listed = purveyor or "anyone"
    area_bits = []
    if seed.postal:
        area_bits.append(seed.postal)
    if seed.radius_miles:
        area_bits.append(f"within {seed.radius_miles} mi")
    area = f"\u2022 Area: {', '.join(area_bits)}\n" if area_bits else ""
    budget = f"\u2264{_money(max_price)}"
    if not flow.money_only:
        budget += f" \u00b7 \u2264{_miles(max_miles)}"
    listed_line = "" if flow.money_only else f"\u2022 Listed by: {listed}\n"
    text = (
        "\U0001f50d New watch detected\n"
        f"\u2022 Type: {flow.emoji} {flow.label}\n"
        f"\u2022 Keywords: {html.escape(seed.query)}\n"
        f"{area}"
        f"\u2022 Name: {seed.suggested_name}\n"
        f"\u2022 Budget: {budget}\n"
        f"{listed_line}"
        "Tap to set limits or activate:"
    )
    prefix = f"st:{seed.suggested_name}:{_encode(max_price)}:{_encode(max_miles)}"
    low_price, high_price = price_choices(max_price)
    price_row = [
        {"text": f"\U0001f4b0 {_money(low_price)}", "callback_data": f"{prefix}:p:{low_price}"},
        {"text": f"\U0001f4b0 {_money(high_price)}", "callback_data": f"{prefix}:p:{high_price}"},
        {"text": "\u270f\ufe0f Other $", "callback_data": f"{prefix}:p:c"},
    ]
    low_miles, high_miles = miles_choices(max_miles)
    miles_row = [
        {"text": f"\U0001f6e3\ufe0f {_miles(low_miles)}", "callback_data": f"{prefix}:m:{low_miles}"},
        {"text": f"\U0001f6e3\ufe0f {_miles(high_miles)}", "callback_data": f"{prefix}:m:{high_miles}"},
        {"text": "\u270f\ufe0f Other mi", "callback_data": f"{prefix}:m:c"},
    ]
    low_radius, high_radius = radius_choices(seed.radius_miles)
    area_row = [
        {"text": f"r {low_radius} mi", "callback_data": f"{prefix}:a:{low_radius}"},
        {"text": f"r {high_radius} mi", "callback_data": f"{prefix}:a:{high_radius}"},
        {"text": "\u270f\ufe0f Area", "callback_data": f"{prefix}:a:c"},
    ]

    def listed_button(label: str, token: str, active: bool) -> dict:
        return {
            "text": f"{label} \u2713" if active else label,
            "callback_data": f"{prefix}:y:{token}",
        }

    listed_row = [
        listed_button("\U0001f464 Owner", "o", purveyor == "owner"),
        listed_button("\U0001f3ea Dealer", "d", purveyor == "dealer"),
        listed_button("\U0001f465 Anyone", "a", purveyor is None),
    ]
    rows = [price_row]
    if not flow.money_only:  # mileage is a budget field only where it exists
        rows.append(miles_row)
    rows.append(area_row)
    if flow.dealer_variants:  # a by-owner category has no dealer half to pick
        rows.append(listed_row)
    rows.append(
        [
            {"text": "\u2705 Start Watching", "callback_data": f"{prefix}:go"},
            {"text": "\U0001f50e Keywords", "callback_data": f"{prefix}:q:c"},
            {"text": "\u270f\ufe0f Rename", "callback_data": f"{prefix}:rn"},
        ]
    )
    # A pasted URL you did not mean to paste needs a way out that does not
    # involve creating a watch.
    rows.append([_home()])
    return text, {"inline_keyboard": rows}


FLOW_EXAMPLES = {
    "cars": "honda odyssey",
    "furniture": "walnut credenza",
    "anything": "cast iron pan",
}


def flow_picker_card() -> tuple[str, dict]:
    """Pick a kind of thing to watch - not a category code, not a URL."""
    lines = [
        "\U0001f195 New search",
        "What are you watching? Pick a kind and I will ask for the words.",
    ]
    rows = [
        [{"text": f"{flow.emoji} {flow.label}", "callback_data": f"fl:{flow.key}"}]
        for flow in flows.FLOWS
    ]
    rows.append(
        [{"text": "\U0001f4ce Paste a URL instead", "callback_data": "hm:paste"}]
    )
    rows.append([_home()])
    return "\n".join(lines), {"inline_keyboard": rows}


def keywords_prompt_card(flow, reminder: bool = False) -> tuple[str, dict]:
    """Ask for the words this flow needs before a watch can exist."""
    if reminder:
        body = (
            f"That one needs words. All of Craigslist's {flow.plural} is the "
            "newest ~357 items city-wide - not a market, and too much to alert on."
        )
    else:
        body = f"Send the words to search for, like {FLOW_EXAMPLES.get(flow.key, 'walnut credenza')}."
        if not flow.keywords_required:
            body += "\nSend - to watch the whole category instead."
    return (
        f"\U0001f50d {flow.label}\n{body}",
        {"inline_keyboard": [[_home()]]},
    )


def _watch_title(watch: watches.Watch, stats: dict) -> str:
    """'• civic — honda civic · owner': the line that names one search.

    The pause mark and the purveyor filter live here so both dashboards say
    them the same way, and the search's own words win over its slug - `civic`
    on its own says nothing about what is being hunted.
    """
    state = " \u23f8" if watch.paused else ""
    keywords = stats.get("keywords") or "any car"
    listed = f" \u00b7 {stats['purveyor']}" if stats.get("purveyor") else ""
    return f"\u2022 {watch.name}{state} \u2014 {keywords}{listed}"


def _watch_limits(watch: watches.Watch, stats: dict) -> str:
    """'   ≤$12,000 / 140k mi · 7 in budget': the indented budget line.

    Indented because it describes the search above it; callers append whichever
    extra counts that dashboard is about.
    """
    return (
        f"   \u2264{_money(watch.max_price)} / {_miles(watch.max_miles)}"
        f" \u00b7 {stats.get('in_budget', 0)} in budget"
    )


def watches_card(
    items: list[tuple[watches.Watch, dict]],
    next_poll_minutes: int | None = None,
    updated_at: datetime | None = None,
) -> tuple[str, dict]:
    """The /watches dashboard: budget, live counts, per-watch buttons."""
    count = len(items)
    paused = sum(1 for watch, _ in items if watch.paused)
    header = f"Active watches ({count}/{watches.MAX_WATCHES})"
    if paused:
        header += f" \u00b7 {paused} paused"
    if next_poll_minutes is not None:
        header += f" \u00b7 next poll in ~{next_poll_minutes}m"
    lines = [f"\U0001f4e1 {header}"]
    if scraper.is_crowded(count):
        # The cap is not about politeness alone: past a handful of searches the
        # cadence stretches, and a slow poll with no explanation reads as broken.
        lines.append(
            f"\u23f1 {count} searches \u00b7 each waits ~{next_poll_minutes}m"
            " (one request budget, shared)"
        )
    rows: list[list[dict]] = []
    for watch, stats in items:
        lines.append(_watch_title(watch, stats))
        footer = _watch_limits(watch, stats)
        footer += (
            f" \u00b7 {stats.get('active', 0)} active"
            f" \u00b7 {stats.get('seen', 0)} seen"
        )
        if stats.get("last_poll_age") is not None:
            footer += f" \u00b7 poll {_age_label(stats['last_poll_age'])}"
        lines.append(footer)
        toggle = "Resume" if watch.paused else "Pause"
        action = "resume" if watch.paused else "pause"
        # The name goes in the button, not just in the text above it: with two
        # searches the rows are indistinguishable otherwise, and a tap is a
        # commitment. Its own row keeps the label readable on a phone.
        rows.append(
            [
                {
                    "text": f"\U0001f4ca {watch.name} \u00b7 {stats.get('in_budget', 0)} in budget",
                    "callback_data": f"mk:{watch.name}:overview",
                }
            ]
        )
        rows.append(
            [
                {"text": f"\u23f8 {toggle}", "callback_data": f"wk:{watch.name}:{action}"},
                {"text": "\u270f\ufe0f Edit limits", "callback_data": f"wk:{watch.name}:edit"},
                {"text": "\U0001f5d1 Drop", "callback_data": f"wk:{watch.name}:drop"},
            ]
        )
    if not items:
        lines.append("No watches yet - paste a Craigslist search URL to create one.")
    lines.append(_stamp(updated_at))
    # Both exits on every dashboard: home is where a search is chosen, refresh
    # re-reads the counts this card can only show as they were when drawn.
    rows.append([_home(), _refresh("wk:home")])
    return "\n".join(lines), {"inline_keyboard": rows}


def home_card(
    items: list[tuple[watches.Watch, dict]], stats: dict, updated_at: datetime | None = None
) -> tuple[str, dict]:
    """The screen the bot opens on: what is being watched, and the ways in.

    Every other surface is one tap from here, which is what makes it a home
    page rather than another report.
    """
    in_budget = sum(pair[1].get("in_budget", 0) for pair in items)
    lines = [
        "\U0001f3e0 mycraigslist",
        " \u00b7 ".join(
            [
                f"{in_budget} in budget",
                f"{stats.get('added_today', 0)} added today",
                f"{stats.get('shortlisted', 0)} shortlisted",
            ]
        ),
    ]
    noun = "watch" if len(items) == 1 else "watches"
    footer = f"{len(items)} {noun}"
    if stats.get("last_poll_age") is not None:
        footer += f" \u00b7 poll {_age_label(stats['last_poll_age'])}"
    if stats.get("last_poll_ok") is False:
        footer += " \u00b7 last poll failed"
    lines.append(footer)
    if scraper.is_crowded(len(items)):
        lines.append(
            f"\u23f1 {len(items)} searches \u00b7 polls every "
            f"{scraper.poll_interval_minutes(12, len(items))}m while they share"
            " one request budget"
        )
    for watch, watch_stats in items:
        lines.append(_watch_title(watch, watch_stats))
        lines.append(
            _watch_limits(watch, watch_stats)
            + f" \u00b7 {watch_stats.get('active', 0)} active"
        )
    if not items:
        lines.append("No searches yet \u2014 paste a Craigslist search URL to start one.")
    lines.append(_stamp(updated_at))
    rows: list[list[dict]] = []
    if len(items) == 1:
        name = items[0][0].name
        rows.append(
            [
                {"text": "\U0001f4ca Market", "callback_data": f"mk:{name}:overview"},
                _shortlist(),
            ]
        )
    else:
        # One shortcut per search: the market is per-search, so home is where
        # you choose. Three fit on a phone without scrolling.
        for watch, _ in items[:3]:
            rows.append(
                [
                    {
                        "text": f"\U0001f4ca {watch.name}",
                        "callback_data": f"mk:{watch.name}:overview",
                    }
                ]
            )
        rows.append([_shortlist()])
    rows.append(
        [
            _watches(),
            {"text": "\u2795 Add search", "callback_data": "hm:add"},
            _refresh("hm:home"),
        ]
    )
    return "\n".join(lines), {"inline_keyboard": rows}


def alert_digest_card(entries: list[dict]) -> tuple[str, dict]:
    """One card for a burst of new cars: newest first, one button each.

    A cycle can surface several cars at once. One card per car would bury the
    chat, so the burst becomes one card whose buttons open each car's own card
    in place - triage stays reachable for every car, not just the last.
    """
    lines = [f"\U0001f697 {len(entries)} new cars"]
    rows: list[list[dict]] = []
    for index, entry in enumerate(entries[:5], start=1):
        title = (entry.get("title") or "Untitled listing")[:40]
        price = f" \u2014 ${entry['price']:,}" if entry.get("price") else ""
        where = f" \u00b7 {entry['watch']}" if entry.get("watch") else ""
        lines.append(f"{index}. {title}{price}{where}")
        label = title[:24] + ("\u2026" if len(title) > 24 else "")
        rows.append(
            [
                {
                    "text": f"{index} \u00b7 {label}{price}",
                    "callback_data": f"al:{entry['listing_id']}",
                }
            ]
        )
    if len(entries) > 5:
        lines.append(f"\u2026 and {len(entries) - 5} more in the market")
    rows.append([_home()])
    return "\n".join(lines), {"inline_keyboard": rows}


def alert_card(
    listing: dict,
    watch_name: str,
    prev_price: int | None = None,
    flow=None,
) -> tuple[str, dict]:
    """Photo-first deal card (the caller sends the photo when one exists)."""
    flow = flow or flows.CARS
    title = html.escape((listing.get("title") or "Untitled listing")[:200])
    price = listing.get("price")
    line = f"{flow.emoji} {title}"
    if price is not None:
        line += f" \u2014 {_money(price)}"
    miles = listing.get("miles")
    facts = [] if flow.money_only else [f"{miles:,} mi" if miles else "mileage n/a"]
    if prev_price and price and prev_price > price:
        facts.append(f"\U0001f4c9 -${prev_price - price:,} drop")
    facts.append(f"\U0001f4cd {html.escape((listing.get('location') or 'area n/a')[:80])}")
    seller = listing.get("seller_type")
    if seller:
        facts.append(f"\U0001f464 {seller}")
    facts.append(f"\U0001f3f7\ufe0f {watch_name}")
    text = line + "\n" + " \u00b7 ".join(facts)
    lid = str(listing.get("listing_id", ""))
    return text, {
        "inline_keyboard": [
            [
                {"text": "\U0001f517 Open Listing", "url": listing.get("url") or "https://craigslist.org"},
                {"text": "\u2b50 Shortlist", "callback_data": f"tg:{lid}:shortlist"},
                {"text": "\U0001f648 Hide", "callback_data": f"tg:{lid}:hide"},
            ],
            [_home()],
        ]
    }


def triage_confirmed(markup: dict, listing_id: str, status: str) -> dict:
    """Same card, edited in place: the tapped button shows its outcome."""
    rows = []
    for row in markup.get("inline_keyboard", []):
        new_row = []
        for button in row:
            data = button.get("callback_data", "")
            if data == f"tg:{listing_id}:shortlist":
                new_row.append(
                    {"text": "\u2b50 Shortlisted \u2713", "callback_data": f"tg:{listing_id}:unshortlist"}
                )
            elif data == f"tg:{listing_id}:hide":
                new_row.append(
                    {"text": "\U0001f648 Hidden \u2713", "callback_data": f"tg:{listing_id}:unhide"}
                )
            elif data == f"tg:{listing_id}:unshortlist" and status == store.STATUS_SHORTLISTED:
                new_row.append(button)
            elif data == f"tg:{listing_id}:unshortlist":
                new_row.append({"text": "\u2b50 Shortlist", "callback_data": f"tg:{listing_id}:shortlist"})
            elif data == f"tg:{listing_id}:unhide":
                new_row.append({"text": "\U0001f648 Hide", "callback_data": f"tg:{listing_id}:hide"})
            else:
                new_row.append(button)
        rows.append(new_row)
    return {"inline_keyboard": rows}


def shortlist_card(rows: list[dict]) -> str:
    if not rows:
        return "\u2b50 Shortlist is empty - tap Shortlist on an alert card to save a car."
    lines = [f"\u2b50 Shortlisted ({len(rows)}):"]
    for listing in rows[:10]:
        price = f" ${listing['price']:,}" if listing.get("price") else ""
        gone = listing.get("removed_at")
        # A saved car whose post 404s keeps its row: the record is the point.
        # The marker is what stops an owner driving to look at a car that sold.
        mark = f"\n  \u274c no longer listed ({gone[:10]})" if gone else ""
        lines.append(
            f"\u2022 {html.escape((listing['title'] or '')[:70])}{price}{mark}\n"
            f"  {listing.get('url', '')}"
        )
    return "\n".join(lines)


def gone_card(listing: dict) -> tuple[str, dict]:
    """The one message the shortlist earns: a saved car left Craigslist."""
    title = html.escape((listing.get("title") or "A shortlisted car")[:120])
    price = f" \u2014 ${listing['price']:,}" if listing.get("price") else ""
    text = (
        f"\u274c <b>No longer listed</b>\n{title}{price}\n"
        "The post answers 404, so it sold, expired or was pulled. "
        "Nothing was deleted - the car stays in your records and on the shortlist."
    )
    markup = {
        "inline_keyboard": [
            [_shortlist()],
            [_home()],
        ]
    }
    return text, markup


def usage_card() -> str:
    return (
        "I understand:\n"
        "\u2022 a pasted Craigslist search URL - creates a watch\n"
        "\u2022 /watches - dashboard with pause/edit/drop\n"
        "\u2022 /market - one search's pool: prices, makes, deals\n"
        "\u2022 /shortlist - your saved cars"
    )


# ---- /market -------------------------------------------------------------
#
# Telegram renders proportional text by default; these pages put every table
# inside <pre> so columns line up in a monospace block, and keep each line to
# ~34 characters so it fits a phone without horizontal scrolling.

MARKET_PAGES = ("overview", "price", "years", "makes", "age", "value")
# Cars live in their own callback namespace: a car list carries a band + page
# token and a car carries a listing id, and `mk:` has no room for either once
# a 32-char watch name is in it. "-" means the unscoped pool.
CAR_LIST = "cr"
CAR_ONE = "cc"
NO_WATCH = "-"
MARKET_TITLES = {
    "overview": "Overview",
    "price": "Price",
    "years": "Years",
    "makes": "Makes",
    "age": "Age",
    "value": "Value",
    "items": "Items",
}


def pages_for(flow=None) -> tuple[str, ...]:
    """The market pages this flow has, in order.

    A car pool has six views because each has something to say about a
    car. A furniture pool has three: "Years" would bucket every listing
    under unknown, and "Value" compares make/model residuals against
    comparables - a car question. `items` is the list itself, which every
    flow has and which is the only page that answers "which ones".
    """
    return tuple(flow.pages) if flow is not None else MARKET_PAGES
# Keep the make column narrow enough for a phone; the full name stays in the data.
MAKE_LABELS = {
    "VOLKSWAGEN": "VW",
    "CHEVROLET": "CHEVY",
    "MERCEDES-BENZ": "MERC",
    "MITSUBISHI": "MITSU",
    "OLDSMOBILE": "OLDS",
}


def _k(value: int | None) -> str:
    """Money compact enough for a table cell: $12k, $900, or '-' when unknown."""
    if value is None:
        return "-"
    if value >= 1000:
        return f"${value / 1000:.1f}k".replace(".0k", "k")
    return f"${value}"


def _bar(count: int, top: int, width: int = 10) -> str:
    """A filled bar `width` cells wide, scaled against the biggest bucket."""
    if top <= 0:
        return "\u2591" * width
    filled = max(0, min(width, round(width * count / top)))
    return "\u2588" * filled + "\u2591" * (width - filled)


def _age_label(hours: float | None) -> str:
    """'7m' / '2h' / '3d' - short enough for a one-line footer."""
    if hours is None:
        return "unknown"
    if hours < 1:
        return f"{max(1, int(hours * 60))}m"
    if hours < 48:
        return f"{int(hours)}h"
    return f"{int(hours // 24)}d"


def _nav(
    page: str, watch: str | None = None, pages: tuple[str, ...] | None = None
) -> dict:
    """◀ title ▶ row; the watch rides along so a page tap stays in its scope."""
    pages = pages or MARKET_PAGES
    if page not in pages:  # a flow without this view starts at its first
        page = pages[0]
    index = pages.index(page)
    previous = pages[(index - 1) % len(pages)]
    following = pages[(index + 1) % len(pages)]
    prefix = f"mk:{watch}" if watch else "mk"
    rows = [
        [
            {"text": "\u25c0", "callback_data": f"{prefix}:{previous}"},
            {
                "text": f"{index + 1}/{len(pages)} \u00b7 {MARKET_TITLES[page]}",
                "callback_data": f"{prefix}:overview",
            },
            {"text": "\u25b6", "callback_data": f"{prefix}:{following}"},
        ]
    ]
    # Every page carries both exits: home is where a search is chosen, watches
    # is where it is managed. Neither is a dead end for the other. The third
    # button re-renders *this* page, because a card is a snapshot. It is a bare
    # glyph to leave room for the other two labels on a phone.
    rows.append(
        [
            _watches(),
            _home(),
            {"text": "\U0001f504", "callback_data": f"{prefix}:{page}"},
        ]
    )
    return {"inline_keyboard": rows}


def _scope_label(cohort) -> str:
    """Which search this page covers; escaped because the header is HTML."""
    label = cohort.query or cohort.watch_name or "all searches"
    return html.escape(label[:18])


def _band_buttons(bands, watch: str | None) -> list[list[dict]]:
    """One button per non-empty price band: the tap that opens its cars.

    A band with zero cars gets no button - it would be a tap into an empty
    screen. Three per row keeps the labels readable on a phone.
    """
    base = f"{CAR_LIST}:{watch or NO_WATCH}"
    picks = [
        {"text": f"{label} \u00b7 {count}", "callback_data": f"{base}:b{index}"}
        for index, (label, count) in enumerate(bands)
        if count
    ]
    return [picks[start : start + 3] for start in range(0, len(picks), 3)]


def _with_bands(rows: list[list[dict]], bands, watch: str | None) -> list[list[dict]]:
    """Band buttons sit directly under the chart that drew them."""
    return rows[:1] + _band_buttons(bands, watch) + rows[1:]


def _header(page: str, data: dict) -> str:
    """The scope of this page: which search, what it costs, and its state.

    Both caps are named, because `in budget` is decided by both - a header that
    showed only the price cap while silently enforcing a mileage one was how
    "/market agrees with /watches" quietly stopped being true.
    """
    cohort = data["cohort"]
    search = data.get("search") or {}
    cap = _k(cohort.max_price) if cohort.max_price else "any price"
    miles = (
        f" / {_miles(cohort.max_miles)}"
        if cohort.max_miles and not cohort.flow.money_only
        else ""
    )
    listed = f" \u00b7 {search['purveyor']}" if search.get("purveyor") else ""
    text = (
        f"\U0001f4ca Market \u00b7 {_scope_label(cohort)}{listed} \u00b7 \u2264{cap}{miles}\n"
        f"{MARKET_TITLES[page]} \u00b7 {cohort.in_budget} in budget"
        f" \u00b7 {cohort.active} active \u00b7 {cohort.unique} unique"
        f" \u00b7 {_stamp()}"
    )
    notes: list[str] = []
    if search.get("paused"):
        notes.append("\u23f8 paused")
    if search.get("last_poll_age") is not None and search["last_poll_age"] > 0.5:
        notes.append(f"polled {_age_label(search['last_poll_age'])} ago")
    if search.get("changed_age") is not None and search["changed_age"] <= 48:
        notes.append(f"search changed {_age_label(search['changed_age'])} ago")
    if (search.get("result_count") or 0) >= scraper.LIST_WINDOW_CAP:
        # Craigslist serves one page of ~360 results and ignores `s=`, so a
        # search this large is a window onto a bigger market. Saying so is the
        # difference between "this is the market" and "this is what we can see".
        notes.append(
            f"window: {search['result_count']} rows is Craigslist's cap"
        )
    if notes:
        text += "\n" + " \u00b7 ".join(notes)
    return text


def _pre(header: str, lines: list[str]) -> str:
    """Header, then a monospace table, then nothing.

    Telegram renders proportional text by default; a chart or a column of
    prices only lines up inside <pre>. Every dynamic string in `lines` is
    already escaped by the caller, because <pre> is still HTML to Telegram.
    """
    return header + "\n<pre>" + "\n".join(lines) + "</pre>"


def _price_page(page: str, data: dict, lines: list[str]) -> tuple[str, dict]:
    """The two pages that draw price bands also carry a button per band.

    Sharing this keeps the band buttons glued to the chart that drew them: a
    band list without its buttons is a dead chart, and buttons without a chart
    are numbers with no scale.
    """
    cohort = data["cohort"]
    markup = _nav(page, cohort.watch_name, cohort.flow.pages)
    markup["inline_keyboard"] = _with_bands(
        markup["inline_keyboard"], data["bands"], cohort.watch_name
    )
    return _pre(_header(page, data), lines), markup


def market_overview(data: dict) -> tuple[str, dict]:
    cohort, summary, health = data["cohort"], data["summary"], data["health"]
    bands = data["bands"]
    top = max((count for _, count in bands), default=0)
    lines = [
        f"p25 {_k(summary['p25'])}  med {_k(summary['median'])}",
        f"p75 {_k(summary['p75'])}",
        "",
    ]
    for label, count in bands:
        lines.append(f"{label:<7}{_bar(count, top)} {count:>3}")
    # Mileage is a car fact: a furniture pool reports its dates and stops.
    if cohort.flow.money_only:
        coverage = f"date {health['posted']}/{health['n']}"
    else:
        coverage = (
            f"miles {health['miles']}/{health['n']} \u00b7 date {health['posted']}"
        )
    lines += [
        "",
        coverage,
        f"dups {cohort.duplicates} \u00b7 excluded {cohort.stubs}",
        f"flags {health['flagged']} \u00b7 tracked {cohort.tracked}",
    ]
    return _price_page("overview", data, lines)


def market_price(data: dict) -> tuple[str, dict]:
    summary, bands = data["summary"], data["bands"]
    top = max((count for _, count in bands), default=0)
    lines = [
        f"{label:<7}{_bar(count, top)} {count:>3}" for label, count in bands
    ]
    lines += ["", f"n {summary['n']} \u00b7 med {_k(summary['median'])}"]
    if not data["cohort"].flow.money_only:
        if summary["miles_median"]:
            lines.append(f"miles med {summary['miles_median']:,}")
        lines.append(f"miles known {summary['miles_n']}/{summary['n']}")
    return _price_page("price", data, lines)


def market_years(data: dict) -> tuple[str, dict]:
    profile = data["years"]
    years = profile["years"][-12:]
    if not years:
        return market_empty(data)
    lines = ["year   n  median", "-" * 16]
    for item in years:
        lines.append(f"{item['year']}  {item['n']:>2}  {_k(item['median']):>6}")
    if profile["folded"]:
        lines.append(f"+{profile['folded']} thin years")
    text = _pre(_header("years", data), lines)
    return text, _nav("years", data["cohort"].watch_name, data["cohort"].flow.pages)


def market_empty(data: dict) -> tuple[str, dict]:
    """An empty pool, on the page you asked for - not always page 1."""
    cohort = data["cohort"]
    page = data.get("page", "overview")
    if cohort.watch_name:
        return (
            f"\U0001f4ca {_scope_label(cohort)} \u00b7 no results yet\n"
            f"{cohort.tracked} seen \u00b7 {cohort.active} active"
            f" \u00b7 {cohort.in_budget} in budget.\n"
            "The first poll runs within a minute; a few minutes after that there"
            " is a market.",
            _nav(page, cohort.watch_name, cohort.flow.pages),
        )
    return (
        "\U0001f4ca Not enough data yet\n"
        f"{cohort.active} active, {cohort.in_budget} in budget.\n"
        "Paste a search URL and let a few polls run.",
        _nav(page, cohort.watch_name, cohort.flow.pages),
    )


def market_makes(data: dict) -> tuple[str, dict]:
    profile = data["makes"]
    items = profile["items"]
    if not items:
        return market_empty(data)
    top = max(item["n"] for item in items)
    lines = [
        f"{MAKE_LABELS.get(item['make'], item['make'])[:7]:<7}"
        f"{_bar(item['n'], top, 7)} {item['n']:>3} {_k(item['median'])}"
        for item in items
    ]
    leader = items[0]
    if leader["top_models"]:
        models = ", ".join(f"{name} {n}" for name, n in leader["top_models"])
        lines += ["", f"{leader['make'][:12]}: {models}"[:34]]
    text = _pre(_header("makes", data), lines)
    return text, _nav("makes", data["cohort"].watch_name, data["cohort"].flow.pages)


def market_age(data: dict) -> tuple[str, dict]:
    age = data["age"]
    top = max((count for _, count in age["buckets"]), default=0)
    lines = [
        f"{label:<7}{_bar(count, top)}{count:>4}" for label, count in age["buckets"]
    ]
    lines.append("")
    if age["median_days"] is None:
        lines.append("no posted dates yet")
    else:
        lines.append(f"median {age['median_days']}d \u00b7 p90 {age['p90_days']}d")
        lines.append(f">21 days: {age['older_than_21']}")
    lines.append(f"posted {age['dated']}/{age['n']}")
    if age["undated"]:
        # Never folded into the buckets: our clock is not the market's.
        lines.append(f"{age['undated']} no date \u00b7 open a car")
    text = _pre(_header("age", data), lines)
    return text, _nav("age", data["cohort"].watch_name, data["cohort"].flow.pages)


def market_value(data: dict) -> tuple[str, dict]:
    picks = data["value"]
    if not picks:
        return (
            _header("value", data)
            + "\n<pre>No car is far enough under\nits comparables to call it\na value. Thin comps are\nsuppressed, not guessed.</pre>",
            _nav("value", data["cohort"].watch_name, data["cohort"].flow.pages),
        )
    lines: list[str] = []
    links: list[dict] = []
    for index, pick in enumerate(picks, start=1):
        title = html.escape((pick["title"] or "")[:32])
        miles = f"{pick['miles'] // 1000}k" if pick["miles"] else "n/a"
        lines.append(f"{index}. {title}")
        lines.append(
            f"   {_k(pick['price'])} \u00b7 {miles} \u00b7 "
            f"{pick['residual'] * 100:.0f}% of {_k(pick['comp_median'])}"
        )
        links.append(
            {"text": str(index), "url": pick.get("url") or "https://craigslist.org"}
        )
    text = _pre(_header("value", data), lines)
    markup = _nav("value", data["cohort"].watch_name, data["cohort"].flow.pages)
    markup["inline_keyboard"].append(links[:8])
    return text, markup


# ---- cars: the same pool, one car at a time -------------------------------
#
# The band buttons on Overview and Price land here. A band tap is the only
# filter: with 40-60 cars per band a pager alone would be unusable, and a
# second filter dimension would need callback room that does not exist.


def _car_cb(watch: str | None, listing_id: str) -> str:
    """`cc:<watch>:<listing_id>` - 58 bytes at the 32-char name cap."""
    return f"{CAR_ONE}:{watch or NO_WATCH}:{listing_id}"


def _car_nav(
    cars: dict, watch: str | None, items: list[dict] | None = None, flow=None
) -> dict:
    """Pager, one button per car on this screen, then a way back."""
    base = f"{CAR_LIST}:{watch or NO_WATCH}"
    index, pages, band = cars["index"], cars["pages"], cars["band"]
    rows: list[list[dict]] = [
        [
            {
                "text": "\u25c0",
                "callback_data": f"{base}:{market.car_token(band, (index - 1) % pages)}",
            },
            # Re-renders this exact screen: a snapshot needs a refresh that
            # does not also reset the band and the page.
            {
                "text": f"{cars['total']} {(flow or flows.CARS).plural}",
                "callback_data": f"{base}:{market.car_token(band, index)}",
            },
            {
                "text": "\u25b6",
                "callback_data": f"{base}:{market.car_token(band, (index + 1) % pages)}",
            },
        ]
    ]
    if items:
        rows.append(
            [
                {"text": str(number), "callback_data": _car_cb(watch, car["listing_id"])}
                for number, car in enumerate(items, start=1)
            ]
        )
    # Both exits on every screen, the list included: a pager with no way home
    # is the dead end this bot keeps removing.
    rows.append(
        [
            {
                "text": "\U0001f4ca Overview",
                "callback_data": f"mk:{watch}:overview" if watch else "mk:overview",
            },
            _watches(),
            _home(),
        ]
    )
    return {"inline_keyboard": rows}


CAR_LINE = 34  # columns a phone shows inside <pre> before the text scrolls


def _short(text: str | None, limit: int) -> str:
    """Trim to `limit` characters with an ellipsis; never raises on None."""
    raw = (text or "").strip()
    return raw if len(raw) <= limit else raw[: limit - 1] + "\u2026"


def _facts_line(prefix: str, bits: list[str], limit: int = CAR_LINE) -> str:
    """One line of facts, trimmed to `limit` columns without losing the tail.

    Only the first bit is unbounded (a Craigslist location can run 40 chars),
    so when the line overflows it is the location that shrinks: the age and the
    drop after it are the facts a buyer scans for, and dropping them would make
    two cards from the same search show different data.
    """
    text = prefix + " \u00b7 ".join(bit for bit in bits if bit)
    if len(text) <= limit:
        return text
    head, rest = bits[0], [bit for bit in bits[1:] if bit]
    keep = limit - len(prefix) - sum(len(bit) + 3 for bit in rest) - 1
    if keep >= 4:
        return prefix + " \u00b7 ".join([head[: keep - 1] + "\u2026", *rest])
    return prefix + " \u00b7 ".join(rest)


def _car_facts(car: dict, flow=None) -> tuple[str, str]:
    """The two fact lines under a listing's name - the same shape on every card.

    A missing fact is *said*, not omitted: `mi n/a` is the difference between
    "we never read this page" and "this car has no odometer", and a card that
    silently loses a field reads as a different card from the one above it.
    Mileage and model year are car facts, so a furniture or bike flow drops the
    two fields instead of printing `n/a` twice (ADR-016's flow rule).
    Price keeps its dollars (`$1,195`, never `$1.2k`): two cars a few hundred
    apart must not look identically priced on a deal list.
    """
    flow = flow or flows.CARS
    price, miles, year = car.get("price"), car.get("miles"), car.get("year")
    facts = [_money(price) if price is not None else "price n/a"]
    if not flow.money_only:
        facts += [
            f"{miles // 1000}k mi" if miles else "mi n/a",
            str(year) if year else "yr n/a",
        ]
    extras = [_short(car.get("location"), 22)]
    hours = car.get("age_hours")
    if hours is not None:
        extras.append(_age_label(hours))
    previous = car.get("prev_price")
    if previous and price is not None and previous > price:
        extras.append(f"\u2193 {_money(previous - price)}")
    return _facts_line("   ", facts), _facts_line("   ", extras)


def car_list_card(data: dict) -> tuple[str, dict]:
    """The pool as individual cars: eight per screen, numbered, newest first."""
    cohort, cars = data["cohort"], data["cars"]
    watch, flow = cohort.watch_name, cohort.flow
    cap = _k(cohort.max_price) if cohort.max_price else "any price"
    head = (
        f"\U0001f4ca Market \u00b7 {_scope_label(cohort)} \u00b7 \u2264{cap}\n"
        f"{flow.plural.capitalize()} \u00b7 {cars['label']} \u00b7 {cars['total']} in budget"
    )
    if cars["pages"] > 1:
        head += f" \u00b7 page {cars['index'] + 1}/{cars['pages']}"
    if not cars["items"]:
        return (
            head + f"\nNo {flow.noun} sits in this band right now - pick another band.",
            _car_nav(cars, watch, flow=flow),
        )
    lines: list[str] = []
    for number, car in enumerate(cars["items"], start=1):
        # A name is what it is: 34 characters, the width this list has always
        # cut titles at, rather than a 31-char stub to pay for the "1. " prefix.
        lines.append(f"{number}. {html.escape(_short(car['title'], CAR_LINE))}")
        lines.extend(line for line in _car_facts(car, flow) if line.strip())
    text = _pre(head, lines)
    return text, _car_nav(cars, watch, cars["items"], flow)


def _car_specs(detail: dict, watch: str | None = None) -> list[tuple[str, str]]:
    """Label/value lines for one car; anything never captured reads 'unknown'."""

    def ago(days: int | None) -> str:
        return "today" if not days else f"{days}d ago"

    flow = detail.get("flow") or flows.CARS
    posted_date_known = detail.get("days_source") == "posted"
    days = detail.get("days")
    price = detail.get("price")
    specs = [("price", _money(price) if price is not None else "unknown")]
    if not flow.money_only:  # mileage and model year are car facts
        specs.append(
            ("miles", f"{detail['miles']:,} mi" if detail.get("miles") else "unknown")
        )
        specs.append(("year", str(detail["year"]) if detail.get("year") else "unknown"))
    # A listing we never enriched has no posted date; saying "listed 0d"
    # would be inventing one, so the two clocks are labelled separately.
    specs.append(("listed", ago(days) if posted_date_known else "unknown"))
    if not posted_date_known and days is not None:
        specs.append(("seen", ago(days)))
    specs.append(("seller", detail.get("seller_type") or "unknown"))
    if not flow.money_only:  # "title status" is a vehicle-title field
        specs.append(("title", detail.get("title_status") or "unknown"))
    removed = detail.get("removed_at")
    if removed:  # first line above the facts: the car is not for sale any more
        specs.insert(0, ("status", f"\u274c no longer listed {removed[:10]}"))
    specs += list(detail.get("facts") or [])
    found = ", ".join(detail.get("found_by") or [])
    # Provenance earns a line only when it says something the header does not:
    # outside a search, or when several searches returned the same car.
    if found and (watch is None or len(detail.get("found_by") or []) > 1):
        specs.append(("found", found[:24]))
    where = (detail.get("location") or "").strip()
    if len(where) >= 3:  # Craigslist returns "n" for a truncated region
        specs.append(("where", where[:22]))
    return specs


def car_card(detail: dict, watch: str | None = None) -> tuple[str, dict]:
    """One car in full: what the watcher stored, the triage verbs, and Back."""
    flow = detail.get("flow") or flows.CARS
    title = html.escape((detail.get("title") or "Untitled listing")[:200])
    price = detail.get("price")
    head = f"{flow.emoji} {title}"
    if price is not None:  # $0 is "free", not an absent price
        head += f" \u2014 {_money(price)}"
    prev = detail.get("prev_price")
    if prev and price and prev > price:
        head += f" \U0001f4c9 -${prev - price:,}"
    lines = [f"{label:<7}{html.escape(value)}" for label, value in _car_specs(detail, watch)]
    text = _pre(head, lines)
    token = market.car_token(detail.get("band"), detail.get("page") or 0)
    back = f"{CAR_LIST}:{watch or NO_WATCH}:{token}"
    rows: list[list[dict]] = [
        [
            {
                "text": "\U0001f517 Open",
                "url": detail.get("url") or "https://craigslist.org",
            },
            {
                "text": "\u2b50 Shortlist",
                "callback_data": f"tg:{detail['listing_id']}:shortlist",
            },
            {
                "text": "\U0001f648 Hide",
                "callback_data": f"tg:{detail['listing_id']}:hide",
            },
        ]
    ]
    if watch:  # the car came out of a search; one tap goes back into it
        rows.append(
            [
                {
                    "text": "\U0001f4ca This search",
                    "callback_data": f"mk:{watch}:overview",
                }
            ]
        )
    rows.append([{"text": f"\u25c0 Back to {flow.plural}", "callback_data": back}])
    return text, {"inline_keyboard": rows}


MARKET_RENDERERS = {
    "overview": market_overview,
    "price": market_price,
    "years": market_years,
    "makes": market_makes,
    "age": market_age,
    "value": market_value,
}


def market_card(page: str, data: dict) -> tuple[str, dict]:
    """One page of the market dashboard: (html text, inline keyboard)."""
    cohort = data["cohort"]
    if page == "items":  # the list is a page of its own, not a chart
        return car_list_card(data)
    pages = pages_for(cohort.flow)
    if page not in pages:  # a callback from a page this flow does not have
        page = pages[0] if pages[0] in MARKET_RENDERERS else "overview"
    if not cohort.rows:
        return market_empty(data)
    return MARKET_RENDERERS[page](data)


def market_watches_card(items: list[tuple[watches.Watch, dict]]) -> tuple[str, dict]:
    """The /market entry point when several searches exist: pick one.

    Sent as plain text (no <pre> tables, no parse mode): it only routes, so it
    has no reason to carry HTML.
    """
    lines = ["\U0001f4ca Market \u00b7 choose a search"]
    rows: list[list[dict]] = []
    for watch, stats in items:
        keywords = stats.get("keywords") or "any car"
        state = " \u23f8" if watch.paused or stats.get("paused") else ""
        lines.append(
            f"\u2022 {watch.name}{state} \u2014 {keywords}"
            f" \u00b7 \u2264{_money(watch.max_price)} / {_miles(watch.max_miles)}"
            f" \u00b7 {stats.get('in_budget', 0)} in budget"
        )
        rows.append(
            [
                {
                    "text": f"{watch.name} \u00b7 \u2264{_money(watch.max_price)}",
                    "callback_data": f"mk:{watch.name}:overview",
                }
            ]
        )
    if not items:
        lines.append("No watches yet - paste a Craigslist search URL to create one.")
    rows.append([_home()])
    return "\n".join(lines), {"inline_keyboard": rows}
