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
        f"\u2022 Query: {html.escape(seed.query)}{owner}\n"
        f"{area}"
        f"\u2022 Name: {seed.suggested_name}\n"
        f"\u2022 Budget: \u2264{_money(max_price)} \u00b7 \u2264{_miles(max_miles)}\n"
        "Tap to set limits or activate:"
    )
    prefix = f"st:{seed.suggested_name}:{_encode(max_price)}:{_encode(max_miles)}"
    price_row = [
        {
            "text": ("\u2713 " if p == max_price else "") + f"\U0001f4b0 {_money(p)}",
            "callback_data": f"{prefix}:p:{_encode(p)}",
        }
        for p in PRICE_PRESETS
    ]
    price_row.append({"text": "\u270f\ufe0f Other $", "callback_data": f"{prefix}:p:c"})
    miles_row = [
        {
            "text": ("\u2713 " if m == max_miles else "") + f"\U0001f6e3\ufe0f {_miles(m)}",
            "callback_data": f"{prefix}:m:{_encode(m)}",
        }
        for m in MILES_PRESETS
    ]
    miles_row.append({"text": "\u270f\ufe0f Other mi", "callback_data": f"{prefix}:m:c"})
    area_row = [
        {
            "text": ("\u2713 " if seed.radius_miles == r else "") + f"r {r} mi",
            "callback_data": f"{prefix}:a:{r}",
        }
        for r in RADIUS_PRESETS
    ]
    area_row.append({"text": "\u270f\ufe0f Area", "callback_data": f"{prefix}:a:c"})
    return text, {
        "inline_keyboard": [
            price_row,
            miles_row,
            area_row,
            [
                {"text": "\u2705 Start Watching", "callback_data": f"{prefix}:go"},
                {"text": "\u270f\ufe0f Rename", "callback_data": f"{prefix}:rn"},
            ],
        ]
    }


def watches_card(
    items: list[tuple[watches.Watch, int]], next_poll_minutes: int | None = None
) -> tuple[str, dict]:
    """The /watches dashboard: name, budget, seen count, per-watch buttons."""
    count = len(items)
    paused = sum(1 for watch, _ in items if watch.paused)
    header = f"Active watches ({count}/{watches.MAX_WATCHES})"
    if paused:
        header += f" \u00b7 {paused} paused"
    if next_poll_minutes is not None:
        header += f" \u00b7 next poll in ~{next_poll_minutes}m"
    lines = [f"\U0001f4e1 {header}"]
    rows: list[list[dict]] = []
    for watch, seen in items:
        state = " \u23f8" if watch.paused else ""
        lines.append(
            f"\u2022 {watch.name}{state} \u2014 \u2264{_money(watch.max_price)}"
            f" / {_miles(watch.max_miles)} \u00b7 {seen} seen"
        )
        toggle = "Resume" if watch.paused else "Pause"
        action = "resume" if watch.paused else "pause"
        rows.append(
            [
                {"text": toggle, "callback_data": f"wk:{watch.name}:{action}"},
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
        "\u2022 /shortlist - your saved cars"
    )
