"""v2 cards: every Telegram message rendered as (text, markup dict).

Pure functions - no PTB imports, no network - so cards and buttons are
unit-testable. The UI layer merely sends what these return; callback data
stays under Telegram's 64-byte limit by construction.
"""

from __future__ import annotations

import html

from mcraigs.v2 import store, watches
from mcraigs.v2.urlseed import Seed

PRICE_PRESETS = (8000, 10000, 12000, 15000)
MILES_PRESETS = (100000, 120000, 150000)
RADIUS_PRESETS = (25, 50, 100)
NONE = "x"  # callback-data encoding for "no limit"


def _pair(low: int, high: int) -> tuple[int, int]:
    return low, high


def price_choices(current: int | None) -> tuple[int, int]:
    """Lower/higher around the current cap: ±$2,000, floor $500."""
    if current is None:
        return _pair(8000, 12000)
    return max(500, current - 2000), current + 2000


def miles_choices(current: int | None) -> tuple[int, int]:
    """Lower/higher around the current ceiling: ±20k, floor 10k."""
    if current is None:
        return _pair(100000, 140000)
    return max(10000, current - 20000), current + 20000


def radius_choices(current: int | None) -> tuple[int, int]:
    """Lower/higher around the current radius: ±25 mi, floor 5."""
    if current is None:
        return _pair(25, 50)
    return max(5, current - 25), current + 25


def _money(value: int | None) -> str:
    return f"${value:,}" if value else "any"


def _miles(value: int | None) -> str:
    return f"{value // 1000}k mi" if value else "any miles"


def _encode(value: int | None) -> str:
    return str(value) if value else NONE


def _decode(value: str) -> int | None:
    return None if value == NONE else int(value)


def startup_card(watch_count: int) -> str:
    noun = "watch" if watch_count == 1 else "watches"
    return (
        "\U0001f7e2 mycraigslist online\n"
        f"{watch_count} active {noun} \u00b7 paste a Craigslist search URL"
        " anytime to create a watch"
    )


def setup_card(seed: Seed, max_price: int | None, max_miles: int | None) -> tuple[str, dict]:
    """The paste-a-URL confirmation: budgets as presets, then activate."""
    owner = " (owner only)" if seed.owner_only else ""
    area_bits = []
    if seed.postal:
        area_bits.append(seed.postal)
    if seed.radius_miles:
        area_bits.append(f"within {seed.radius_miles} mi")
    area = f"\u2022 Area: {', '.join(area_bits)}\n" if area_bits else ""
    text = (
        "\U0001f50d New watch detected\n"
        f"\u2022 Keywords: {html.escape(seed.query)}{owner}\n"
        f"{area}"
        f"\u2022 Name: {seed.suggested_name}\n"
        f"\u2022 Budget: \u2264{_money(max_price)} \u00b7 \u2264{_miles(max_miles)}\n"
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
    return text, {
        "inline_keyboard": [
            price_row,
            miles_row,
            area_row,
            [
                {"text": "\u2705 Start Watching", "callback_data": f"{prefix}:go"},
                {"text": "\U0001f50e Keywords", "callback_data": f"{prefix}:q:c"},
                {"text": "\u270f\ufe0f Rename", "callback_data": f"{prefix}:rn"},
            ],
        ]
    }


def watches_card(
    items: list[tuple[watches.Watch, dict]], next_poll_minutes: int | None = None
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
    rows: list[list[dict]] = []
    for watch, stats in items:
        state = " \u23f8" if watch.paused else ""
        lines.append(
            f"\u2022 {watch.name}{state} \u2014 \u2264{_money(watch.max_price)}"
            f" / {_miles(watch.max_miles)} \u00b7 {stats.get('seen', 0)} seen"
        )
        lines.append(
            f"   {stats.get('in_budget', 0)} in budget \u00b7 {stats.get('active', 0)} active"
        )
        toggle = "Resume" if watch.paused else "Pause"
        action = "resume" if watch.paused else "pause"
        rows.append(
            [
                {"text": toggle, "callback_data": f"wk:{watch.name}:{action}"},
                {
                    "text": "\U0001f4ca Market",
                    "callback_data": f"mk:{watch.name}:overview",
                },
                {"text": "Edit Limits", "callback_data": f"wk:{watch.name}:edit"},
                {"text": "Drop", "callback_data": f"wk:{watch.name}:drop"},
            ]
        )
    if not items:
        lines.append("No watches yet - paste a Craigslist search URL to create one.")
    return "\n".join(lines), {"inline_keyboard": rows}


def alert_card(listing: dict, watch_name: str, prev_price: int | None = None) -> tuple[str, dict]:
    """Photo-first deal card (the caller sends the photo when one exists)."""
    title = html.escape((listing.get("title") or "Untitled listing")[:200])
    price = listing.get("price")
    line = (
        f"\U0001f697 {title} \u2014 ${price:,}"
        if price
        else f"\U0001f697 {title}"
    )
    miles = listing.get("miles")
    facts = [f"{miles:,} mi" if miles else "mileage n/a"]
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
            ]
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
        lines.append(
            f"\u2022 {html.escape((listing['title'] or '')[:70])}{price}\n  {listing.get('url', '')}"
        )
    return "\n".join(lines)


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
MARKET_TITLES = {
    "overview": "Overview",
    "price": "Price",
    "years": "Years",
    "makes": "Makes",
    "age": "Age",
    "value": "Value",
}
# Keep the make column narrow enough for a phone; the full name stays in the data.
MAKE_LABELS = {
    "VOLKSWAGEN": "VW",
    "CHEVROLET": "CHEVY",
    "MERCEDES-BENZ": "MERC",
    "MITSUBISHI": "MITSU",
    "OLDSMOBILE": "OLDS",
}


def _k(value: int | None) -> str:
    if value is None:
        return "-"
    if value >= 1000:
        return f"${value / 1000:.1f}k".replace(".0k", "k")
    return f"${value}"


def _bar(count: int, top: int, width: int = 10) -> str:
    if top <= 0:
        return "\u2591" * width
    filled = max(0, min(width, round(width * count / top)))
    return "\u2588" * filled + "\u2591" * (width - filled)


def _nav(page: str, watch: str | None = None) -> dict:
    """◀ title ▶ row; the watch rides along so a page tap stays in its scope."""
    index = MARKET_PAGES.index(page)
    previous = MARKET_PAGES[(index - 1) % len(MARKET_PAGES)]
    following = MARKET_PAGES[(index + 1) % len(MARKET_PAGES)]
    prefix = f"mk:{watch}" if watch else "mk"
    rows = [
        [
            {"text": "\u25c0", "callback_data": f"{prefix}:{previous}"},
            {
                "text": f"{index + 1}/{len(MARKET_PAGES)} \u00b7 {MARKET_TITLES[page]}",
                "callback_data": f"{prefix}:overview",
            },
            {"text": "\u25b6", "callback_data": f"{prefix}:{following}"},
        ]
    ]
    if watch:  # a scoped page is a dead end without a way back to the chooser
        rows.append(
            [{"text": "\U0001f504 Switch search", "callback_data": "mk:home"}]
        )
    return {"inline_keyboard": rows}


def _scope_label(cohort) -> str:
    """Which search this page covers; escaped because the header is HTML."""
    label = cohort.query or cohort.watch_name or "all searches"
    return html.escape(label[:18])


def _header(page: str, data: dict) -> str:
    cohort = data["cohort"]
    cap = _k(cohort.max_price) if cohort.max_price else "any price"
    return (
        f"\U0001f4ca Market \u00b7 {_scope_label(cohort)} \u00b7 \u2264{cap}\n"
        f"{MARKET_TITLES[page]} \u00b7 {cohort.in_budget} in budget"
        f" \u00b7 {cohort.active} active \u00b7 {cohort.unique} unique"
    )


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
    lines += [
        "",
        f"miles {health['miles']}/{health['n']} \u00b7 date {health['posted']}",
        f"dups {cohort.duplicates} \u00b7 excluded {cohort.stubs}",
        f"flags {health['flagged']} \u00b7 tracked {cohort.tracked}",
    ]
    text = _header("overview", data) + "\n<pre>" + "\n".join(lines) + "</pre>"
    return text, _nav("overview", cohort.watch_name)


def market_price(data: dict) -> tuple[str, dict]:
    summary, bands = data["summary"], data["bands"]
    top = max((count for _, count in bands), default=0)
    lines = [
        f"{label:<7}{_bar(count, top)} {count:>3}" for label, count in bands
    ]
    lines += ["", f"n {summary['n']} \u00b7 med {_k(summary['median'])}"]
    if summary["miles_median"]:
        lines.append(f"miles med {summary['miles_median']:,}")
    lines.append(f"miles known {summary['miles_n']}/{summary['n']}")
    text = _header("price", data) + "\n<pre>" + "\n".join(lines) + "</pre>"
    return text, _nav("price", data["cohort"].watch_name)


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
    text = _header("years", data) + "\n<pre>" + "\n".join(lines) + "</pre>"
    return text, _nav("years", data["cohort"].watch_name)


def market_empty(data: dict) -> tuple[str, dict]:
    cohort = data["cohort"]
    if cohort.watch_name:
        return (
            f"\U0001f4ca {_scope_label(cohort)} \u00b7 no results yet\n"
            f"{cohort.tracked} seen \u00b7 {cohort.active} active"
            f" \u00b7 {cohort.in_budget} in budget.\n"
            "The first poll runs within a minute; a few minutes after that there"
            " is a market.",
            _nav("overview", cohort.watch_name),
        )
    return (
        "\U0001f4ca Not enough data yet\n"
        f"{cohort.active} active, {cohort.in_budget} in budget.\n"
        "Paste a search URL and let a few polls run.",
        _nav("overview", cohort.watch_name),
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
    text = _header("makes", data) + "\n<pre>" + "\n".join(lines) + "</pre>"
    return text, _nav("makes", data["cohort"].watch_name)


def market_age(data: dict) -> tuple[str, dict]:
    age = data["age"]
    top = max((count for _, count in age["buckets"]), default=0)
    lines = [
        f"{label:<6}{_bar(count, top)}{count:>4}" for label, count in age["buckets"]
    ]
    lines.append("")
    if age["median_days"] is not None:
        lines.append(f"median {age['median_days']}d \u00b7 p90 {age['p90_days']}d")
    else:
        lines.append("no dates yet")
    lines.append(f">21 days: {age['older_than_21']}")
    lines.append(f"dated {age['coverage']}/{age['n']}")
    if age["posted"] < age["coverage"]:
        lines.append("first-seen fills gaps")
    text = _header("age", data) + "\n<pre>" + "\n".join(lines) + "</pre>"
    return text, _nav("age", data["cohort"].watch_name)


def market_value(data: dict) -> tuple[str, dict]:
    picks = data["value"]
    if not picks:
        return (
            _header("value", data)
            + "\n<pre>No car is far enough under\nits comparables to call it\na value. Thin comps are\nsuppressed, not guessed.</pre>",
            _nav("value", data["cohort"].watch_name),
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
    text = _header("value", data) + "\n<pre>" + "\n".join(lines) + "</pre>"
    markup = _nav("value", data["cohort"].watch_name)
    markup["inline_keyboard"].append(links[:8])
    return text, markup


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
    if page not in MARKET_RENDERERS:
        page = "overview"
    if not data["cohort"].rows:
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
        lines.append(
            f"\u2022 {watch.name} \u2014 \u2264{_money(watch.max_price)}"
            f" / {_miles(watch.max_miles)} \u00b7 {stats.get('in_budget', 0)} in budget"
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
    return "\n".join(lines), {"inline_keyboard": rows}




