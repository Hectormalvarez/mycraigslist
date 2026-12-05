"""v2 market: turn the listing pool into cohorts, distributions and outliers.

Pure functions over a sqlite3 connection - no PTB, no network - so every view
can be tested against a seeded database. Nothing here is car-specific except
`parse_identity`, which reads make/model out of a title; every aggregate is
about price, supply, age and attribute-per-dollar, which is what lets the same
code serve a furniture or bike watch later.
"""

from __future__ import annotations

import json
import math
import re
import statistics
from dataclasses import dataclass
from datetime import datetime, timezone

from mcraigs.v2 import flows, store, urlseed

ACTIVE_HOURS = 48  # a row not seen by any poll in this window is stale
PRICE_FLOOR = 500  # legacy car floor; flows carry the per-category value
DUP_TITLE_CHARS = 32  # dedupe key = first N chars of a normalized title + price
MIN_VALUE_PRICE = 1500  # a "value" under this is usually parts or a down payment
TOO_GOOD = -0.35  # beyond this it is bait, a wreck, or a financing teaser
# Strong signals that a cheap price is explained, not lucky.
SHORTLIST_GUARD = (
    "salvage", "rebuilt", "flood", "lien",
    "parts only", "for parts", "parting out", "mechanic special",
    "dead", "blown", "not running", "doesn't run", "does not run",
    "no start", "won't start", "needs engine", "no engine", "needs work",
    "project car", "fixer", "as-is", "as is",
)

_TS_OFFSET_RE = re.compile(r"[+-]\d{4}$")
_YEAR_PREFIX_RE = re.compile(r"^\s*((?:19|20)\d{2}|\d{2})\s+")
_TOKEN_RE = re.compile(r"[A-Za-z][A-Za-z0-9-]*")

# Titles often open with sales chatter instead of a brand: "1 owner infiniti g35",
# "For sale This Classic Car Chevrolet impala". Skipping a few lead words is the
# difference between a real make and a bucket called OWNER or FOR.
LEAD_STOPWORDS = {
    "for", "sale", "this", "one", "two", "owner", "owners", "nice", "great",
    "clean", "classic", "car", "cars", "truck", "trucks", "suv", "van", "runs",
    "running", "low", "miles", "must", "see", "good", "excellent", "used",
}

# Craigslist titles spell brands several ways; one bucket per real brand.
MAKE_ALIASES = {
    "CHEVY": "CHEVROLET",
    "VW": "VOLKSWAGEN",
    "MERCEDES": "MERCEDES-BENZ",
    "ALFA": "ALFA ROMEO",
    "LAND": "LAND ROVER",
    "TOYOTA": "TOYOTA",
    "DODGE": "DODGE",
}


@dataclass(frozen=True)
class Cohort:
    """The filtered pool every view is computed over, with its own accounting.

    Counts travel with the rows so a page can always say what it excluded -
    the number that is missing is the number that misleads.
    """

    rows: list[dict]
    tracked: int
    active: int
    in_budget: int
    unique: int
    stubs: int
    duplicates: int
    max_price: int | None
    max_miles: int | None
    watch_name: str | None = None  # scope: one watch's search, or None for all
    query: str | None = None  # the human search behind that watch, when known
    # Which kind of thing this pool is: decides the price floor, the band width
    # and which pages make sense. Defaults to cars because that is what every
    # view was built for; a scoped cohort reads it off the watch's URL.
    flow: flows.Flow = flows.CARS


def parse_ts(value: str | None) -> datetime | None:
    """Parse Craigslist timestamps, including the `-0600` form SQLite rejects."""
    if not value:
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    if _TS_OFFSET_RE.search(text):  # -0600 -> -06:00
        text = text[:-2] + ":" + text[-2:]
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def hours_since(value: str | None, now: datetime) -> float | None:
    parsed = parse_ts(value)
    return None if parsed is None else (now - parsed).total_seconds() / 3600


def parse_identity(title: str) -> tuple[str, str]:
    """(make, model) from a free-text title, with the aliases merged.

    Titles are all the list page gives us; the detail capture adds a canonical
    `makemodel` attribute, but this keeps the market view independent of
    whether a row has been enriched yet.
    """
    text = _YEAR_PREFIX_RE.sub("", (title or "").strip())
    tokens = _TOKEN_RE.findall(text)
    index = 0
    while index < len(tokens) and tokens[index].lower() in LEAD_STOPWORDS:
        index += 1  # skip "for sale", "1 owner", "clean" ...
    if index >= len(tokens):
        return "", ""
    make = MAKE_ALIASES.get(tokens[index].upper(), tokens[index].upper())
    model = tokens[index + 1].upper() if len(tokens) > index + 1 else ""
    if make == "MERCEDES-BENZ" and model == "BENZ":
        model = tokens[2].upper() if len(tokens) > 2 else ""
    elif make in ("ALFA ROMEO", "LAND ROVER") and model in ("ROMEO", "ROVER"):
        model = tokens[2].upper() if len(tokens) > 2 else ""
    return make, model


def active_caps(conn) -> tuple[int | None, int | None]:
    """Union of the paused=0 watches' limits: in budget means 'fits some watch'."""
    rows = conn.execute(
        "SELECT max_price, max_miles FROM watches WHERE paused = 0"
    ).fetchall()
    prices = [row[0] for row in rows if row[0] is not None]
    miles = [row[1] for row in rows if row[1] is not None]
    return (max(prices) if prices else None, max(miles) if miles else None)


def watch_label(conn, name: str) -> str | None:
    """The human search a watch stands for: 'honda civic', not 'honda-civic'.

    Read back out of the stored URL so the header names the same query the
    owner pasted. Falls back to the watch name when the URL carries no query,
    and returns None when the watch is gone - a dropped watch must not relabel
    an old page.
    """
    row = conn.execute("SELECT url FROM watches WHERE name = ?", (name,)).fetchone()
    if row is None:
        return None
    seed = urlseed.find_seed(row["url"], set())
    return seed.query if seed and seed.query else name


def _watch_caps(conn, name: str) -> tuple[int | None, int | None]:
    """One watch's own limits - a paused watch still has a budget to analyse."""
    row = conn.execute(
        "SELECT max_price, max_miles FROM watches WHERE name = ?", (name,)
    ).fetchone()
    return (row[0], row[1]) if row else (None, None)


def _watch_flow(conn, name: str | None) -> flows.Flow:
    """The flow this watch targets, read from its stored URL's `cat`.

    A dropped watch (or one whose URL carries no category) analyses as cars:
    that is what every view here was built for, and guessing a category from
    the listings would relabel old rows the moment the owner edits a search.
    """
    if not name:
        return flows.CARS
    row = conn.execute("SELECT url FROM watches WHERE name = ?", (name,)).fetchone()
    return flows.for_url(row["url"]) if row else flows.CARS


def search_since(conn, watch: str) -> str | None:
    """When this search last started asking something different.

    A keyword edit changes what the watch returns, but `watch_hits` is
    deliberately never pruned - so without this boundary the market keeps
    showing the pool of the query the owner just replaced, for up to 48 hours,
    which reads as "the edit did nothing". Hits before this moment came from a
    query the watch no longer asks: they stay in the database for analysis and
    simply stop counting as what this search sees now.

    Budget and rename changes do not move it: the search still returns the same
    cars, only the filter on them changed. Changing who may list (owner /
    dealer) does move it - Craigslist filters it server-side, so it returns a
    different set of cars.
    """
    row = conn.execute(
        "SELECT changed_at FROM watch_history"
        " WHERE watch_name = ? AND reason IN ('created', 'adopted', 'keywords', 'purveyor')"
        " ORDER BY id DESC LIMIT 1",
        (watch,),
    ).fetchone()
    return row[0] if row else None


def load_cohort(
    conn,
    max_price: int | None = None,
    max_miles: int | None = None,
    now: datetime | None = None,
    active_hours: int = ACTIVE_HOURS,
    watch: str | None = None,
    flow: flows.Flow | None = None,
) -> Cohort:
    """Tracked -> active -> in budget -> deduped, counting every drop-out.

    With `watch`, the ladder runs over the rows that search returned and that
    watch's own limits, so "the pool right now" means the market this search
    sees rather than every listing any watch ever stored. Recency is then the
    hit clock (`watch_hits.last_hit_at`) - when this search last returned the
    car - not `last_seen`, which every other watch's poll also refreshes. The
    pool also starts at `search_since`: hits recorded for a query this watch no
    longer asks are kept, but they are not what it is watching now.
    """
    now = now or datetime.now(timezone.utc)
    flow = flow or _watch_flow(conn, watch)
    if watch is None:
        if max_price is None and max_miles is None:
            max_price, max_miles = active_caps(conn)
        rows = [
            dict(row)
            for row in conn.execute(
                "SELECT listing_id, title, price, miles, location, year, posted_at,"
                " first_seen, last_seen, url, seller_type, title_status, category,"
                " removed_at"
                " FROM listings"
            )
        ]
        clock = "last_seen"
    else:
        if max_price is None and max_miles is None:
            max_price, max_miles = _watch_caps(conn, watch)
        since = search_since(conn, watch)
        rows = [
            dict(row)
            for row in conn.execute(
                "SELECT l.listing_id, l.title, l.price, l.miles, l.location, l.year,"
                " l.posted_at, l.first_seen, l.last_seen, l.url, l.seller_type,"
                " l.title_status, l.category, l.removed_at, h.last_hit_at"
                " FROM watch_hits h JOIN listings l ON l.listing_id = h.listing_id"
                " WHERE h.watch_name = ?"
                + (" AND h.last_hit_at >= ?" if since else ""),
                (watch, since) if since else (watch,),
            )
        ]
        clock = "last_hit_at"
    tracked = len(rows)

    active_rows = [
        row
        for row in rows
        if row["removed_at"] is None
        and (hours_since(row[clock], now) or 0) <= active_hours
    ]

    def in_budget(row: dict) -> bool:
        price = row["price"]
        # No price is not a price of zero: a listing whose price never parsed
        # cannot be judged against a budget. A real $0 listing is a real
        # listing wherever the flow's floor allows it (furniture, free stuff) -
        # and `$0` is real Craigslist markup, seen on 3 of 355 live furniture
        # rows. Cars keep their $500 bait floor.
        if price is None or price < flow.price_floor:
            return False
        if max_price is not None and price > max_price:
            return False
        if max_miles is not None and row["miles"] is not None and row["miles"] > max_miles:
            return False
        return True

    budget_rows = [row for row in active_rows if in_budget(row)]

    seen: dict[tuple, dict] = {}
    for row in sorted(budget_rows, key=lambda r: r[clock] or ""):
        norm = re.sub(r"[^a-z0-9]", "", (row["title"] or "").lower())[:DUP_TITLE_CHARS]
        seen[(norm, row["price"])] = row  # later hit wins

    unique_rows = list(seen.values())

    return Cohort(
        rows=unique_rows,
        tracked=tracked,
        active=len(active_rows),
        in_budget=len(budget_rows),
        unique=len(unique_rows),
        stubs=len(active_rows) - len(budget_rows),
        duplicates=len(budget_rows) - len(unique_rows),
        max_price=max_price,
        max_miles=max_miles,
        watch_name=watch,
        query=watch_label(conn, watch) if watch else None,
        flow=flow,
    )


def _pct(sorted_values: list[int], q: float) -> int | None:
    if not sorted_values:
        return None
    index = min(len(sorted_values) - 1, max(0, round(q * (len(sorted_values) - 1))))
    return sorted_values[index]


def price_summary(rows: list[dict]) -> dict:
    # `is not None`, not truthiness: a $0 listing is a priced listing.
    prices = sorted(row["price"] for row in rows if row["price"] is not None)
    miles = sorted(row["miles"] for row in rows if row["miles"])
    return {
        "n": len(prices),
        "p25": _pct(prices, 0.25),
        "median": int(statistics.median(prices)) if prices else None,
        "p75": _pct(prices, 0.75),
        "miles_n": len(miles),
        "miles_median": int(statistics.median(miles)) if miles else None,
    }


def _band_text(low: int, high: int, width: int) -> str:
    """'≤2k' / '2-4k' for car-scale widths, '$≤100' / '$100-200' below $1k.

    Furniture's p90 is $725, so a $2,000 band would be one band - every label
    would read '≤2k' and divide nothing. Widths under a thousand print dollars
    because `// 1000` would render them all as '0k'.
    """
    if width >= 1000:
        return f"\u2264{high // 1000}k" if low == 0 else f"{low // 1000}-{high // 1000}k"
    return f"\u2264${high:,}" if low == 0 else f"${low:,}-{high:,}"


def price_bands(rows: list[dict], width: int = 2000, ceiling: int | None = None):
    """(label, count) for fixed-width price bands, top band open-ended."""
    prices = [row["price"] for row in rows if row["price"] is not None]
    top = ceiling or (max(prices) if prices else width)
    bands: list[tuple[str, int]] = []
    start = 0
    while start < top:
        end = start + width
        if start == 0:
            # The first band owns $0 too: "≤2k" reads as "$0 to $2k", and a
            # free listing that in_budget kept must not vanish from its chart.
            count = sum(1 for price in prices if price <= end)
        else:
            count = sum(1 for price in prices if start < price <= end)
        bands.append((_band_text(start, end, width), count))
        start = end
    return bands


BANDS_TARGET = 6  # six bars fill a phone screen without scrolling


def _nice_step(value: float) -> int:
    """Round up to 1, 2 or 5 x 10^n - a width whose sums a person can do."""
    if value <= 0:
        return 1
    magnitude = 10 ** int(math.floor(math.log10(value)))
    for factor in (1, 2, 5, 10):
        if value <= factor * magnitude:
            return int(factor * magnitude)
    return int(10 * magnitude)


def band_width_for(flow: flows.Flow, max_price: int | None, rows: list[dict]) -> int:
    """How wide this flow's price bands are.

    A car flow names its own width (2,000) because that is what its dashboard
    has always cut with, and re-cutting it would move every band the owner
    knows - including the band index a callback is already carrying. Everything
    else derives one: six bands across the watch's own budget when it has one -
    which is stable between polls - and across the pool's p90 when it does not.
    """
    if flow.band_width:
        return flow.band_width
    if max_price:
        return _nice_step(max_price / BANDS_TARGET)
    priced = sorted(row["price"] for row in rows if row["price"] is not None)
    return _nice_step((_pct(priced, 0.9) or 100) / BANDS_TARGET)


def top_band(rows: list[dict], width: int) -> int | None:
    """Top of the band the dearest car falls in; None when nothing is priced.

    The ceiling a chart cuts to. A capped watch cuts at its own budget; an
    uncapped pool used to cut at a hardcoded $12k, which left every dearer car
    counted in "in budget" yet present in no band - so no tap could open it.
    """
    prices = [row["price"] for row in rows if row["price"]]
    if not prices:
        return None
    return -(-max(prices) // width) * width


# ---- cars: the pool as individual listings, not as a distribution ----------
#
# Every page above answers "how many". These answer "which ones", which is the
# only way from a bar in a chart to a car. Band edges are the same integers
# `price_bands` sums over, so a tapped band can never show a car its own count
# did not include.

CARS_PER_PAGE = 8  # one screen of numbers on a phone


def band_label(index: int, width: int = 2000) -> str:
    return _band_text(index * width, (index + 1) * width, width)


def band_of(price: int | None, width: int = 2000) -> int | None:
    """The band a price lands in - how a car page finds its way back."""
    if not price or price <= 0:
        return None
    return max(0, -(-price // width) - 1)


def in_band(price: int | None, index: int, width: int = 2000) -> bool:
    return price is not None and index * width < price <= (index + 1) * width


def _cars_in_band(rows: list[dict], band: int | None, width: int = 2000) -> list[dict]:
    """Members of one band, newest first.

    Newest first is deliberate: ordering by discount would put the most
    suspicious car in the first slot of every screen (bait discounts deepest),
    and an ordering the owner cannot trust poisons the whole page.
    """
    selected = [
        row for row in rows if band is None or in_band(row["price"], band, width)
    ]
    selected.sort(
        key=lambda row: (
            row.get("posted_at") or row.get("last_seen") or "",
            row.get("listing_id") or "",
        ),
        reverse=True,
    )
    return selected


def cars_page(
    rows: list[dict],
    band: int | None = None,
    index: int = 0,
    per_page: int = CARS_PER_PAGE,
    width: int = 2000,
) -> dict:
    """One page of cars: the items, where they sit in the list, how long it is."""
    selected = _cars_in_band(rows, band, width)
    pages = max(1, -(-len(selected) // per_page))
    index = max(0, min(index, pages - 1))
    start = index * per_page
    return {
        "items": selected[start : start + per_page],
        "index": index,
        "pages": pages,
        "total": len(selected),
        "band": band,
        "label": band_label(band, width) if band is not None else "all prices",
    }


def _with_card_facts(conn, items: list[dict], now: datetime) -> list[dict]:
    """Attach the two facts a card shows but a cohort row does not carry.

    The price drop lives in `listing_snapshots` and the age is a subtraction,
    so both are computed for the eight rows on screen only - one batched query
    for the whole screen, never one per card. A missing drop stays absent
    rather than becoming 0: "never dropped" and "not looked up" are different
    facts, and only the card decides how to say so.
    """
    previous = store.prev_prices(conn, [row["listing_id"] for row in items])
    return [
        {
            **row,
            "prev_price": previous.get(row["listing_id"]),
            "age_hours": hours_since(row["posted_at"], now),
        }
        for row in items
    ]


def parse_car_token(token: str | None) -> tuple[int | None, int]:
    """'b2p1' -> (band 2, page 1); 'p3' -> (None, 3); junk -> (None, 0).

    Band and page ride together in one callback token because Telegram caps
    callback data at 64 bytes and the watch name already takes 32 of them.
    """
    match = re.fullmatch(r"(?:b(\d+))?(?:p(\d+))?", token or "")
    if not match:
        return None, 0
    band = int(match.group(1)) if match.group(1) else None
    return band, int(match.group(2) or 0)


def car_token(band: int | None, index: int) -> str:
    return f"b{band}p{index}" if band is not None else f"p{index}"


# Attributes worth one line on a car page; the rest stays in `attrs` for SQL.
CAR_ATTR_FIELDS = (
    ("auto_bodytype", "body"),
    ("auto_transmission", "trans"),
    ("auto_drivetrain", "drive"),
    ("auto_fuel_type", "fuel"),
    ("auto_cylinders", "cyl"),
)


# Keys Craigslist uses across categories, with the label a phone can show.
# Anything not listed here falls back to the last word of the key.
ATTR_LABELS = {
    "condition": "condition",
    "sale_manufacturer": "make",
    "sale_model": "model",
    "sale_size": "size",
    "auto_miles": "odometer",
    "auto_title_status": "title",
    "auto_paint": "paint",
    "auto_vin": "vin",
    "auto_engine": "engine",
    "makemodel": "model",
}


def _attr_facts(
    attrs_json: str | None, flow: flows.Flow | None = None
) -> list[tuple[str, str]]:
    """(label, value) pairs from the stored attrs JSON; never raises on junk.

    Which keys appear depends on the category: a car page carries `auto_*`, a
    furniture page carries `sale_*` and `condition`. The flow names the labels
    it wants; where it has no opinion and the flow asks to discover (everything
    but cars), whatever the page carried is shown, so a category we have not
    seen yet still reads sensibly.
    """
    if not attrs_json:
        return []
    try:
        attrs = json.loads(attrs_json)
    except (TypeError, ValueError):
        return []
    if not isinstance(attrs, dict):
        return []
    flow = flow or flows.CARS
    facts: list[tuple[str, str]] = []
    seen: set[str] = set()
    for key, label in flow.attr_labels:
        if attrs.get(key):
            facts.append((label, str(attrs[key])[:18]))
            seen.add(key)
    if flow.discover_attrs:
        for key in sorted(attrs):
            if key in seen or not attrs[key]:
                continue
            if flow.money_only and key.startswith("auto_"):
                continue  # a car attribute on a listing that is not a car
            label = ATTR_LABELS.get(key) or key.rsplit("_", 1)[-1][:9]
            facts.append((label, str(attrs[key])[:18]))
    return facts[:8]


def car_detail(
    conn, listing_id: str, now: datetime | None = None, watch: str | None = None
) -> dict | None:
    """Everything one car page shows, including the way back to its band.

    `page` is the position of this car inside its own band list, so Back
    returns to the screen it was tapped on - derived from the data rather than
    carried through a callback that has no room left for it.
    """
    listing = store.get_listing(conn, listing_id)
    if listing is None:
        return None
    now = now or datetime.now(timezone.utc)
    posted = listing.get("posted_at")
    hours = hours_since(posted or listing.get("first_seen"), now)
    detail = dict(listing)
    detail["days"] = max(0, int(hours // 24)) if hours is not None else None
    # Which clock the age came from. `first_seen` is when *we* first saw the
    # listing, not when the seller posted it - 276 rows have no posted date, and
    # calling that "listed 0d ago" tells the owner a nine-day-old car is new.
    detail["days_source"] = "posted" if posted else ("seen" if hours is not None else None)
    detail["prev_price"] = store.prev_price(conn, listing_id)
    # Which searches returned this car - the link back from a car to the search
    # that found it, and the reason a Shortlist entry is not an orphan.
    detail["found_by"] = [
        row[0]
        for row in conn.execute(
            "SELECT watch_name FROM watch_hits WHERE listing_id = ?"
            " ORDER BY watch_name",
            (listing_id,),
        )
    ]
    # Which band this belongs to, and where inside it - both derived from the
    # same pool and width the list page used, so Back lands on the same screen.
    cohort = load_cohort(conn, now=now, watch=watch)
    width = band_width_for(cohort.flow, cohort.max_price, cohort.rows)
    band = band_of(listing.get("price"), width)
    detail["flow"] = cohort.flow
    detail["facts"] = _attr_facts(listing.get("attrs"), cohort.flow)
    detail["band"] = band
    detail["band_width"] = width
    detail["page"] = 0
    if band is not None:
        for position, sibling in enumerate(_cars_in_band(cohort.rows, band, width)):
            if sibling["listing_id"] == listing_id:
                detail["page"] = position // CARS_PER_PAGE
                break
    return detail


def year_profile(rows: list[dict], min_n: int = 3) -> dict:
    """Median price per model year; thin years are folded, never smoothed away."""
    groups: dict[int, list[int]] = {}
    for row in rows:
        if row["year"] and row["price"]:
            groups.setdefault(int(row["year"]), []).append(row["price"])
    solid = [
        {
            "year": year,
            "n": len(prices),
            "median": int(statistics.median(prices)),
            "p25": _pct(sorted(prices), 0.25),
            "p75": _pct(sorted(prices), 0.75),
        }
        for year, prices in sorted(groups.items())
        if len(prices) >= min_n
    ]
    folded = sum(len(prices) for y, prices in groups.items() if len(prices) < min_n)
    return {
        "years": solid,
        "folded": folded,
        "folded_years": sum(1 for prices in groups.values() if len(prices) < min_n),
    }


def make_profile(rows: list[dict], top: int = 10) -> dict:
    """Supply and price per make - the 'who is cheap this week' view."""
    groups: dict[str, dict] = {}
    for row in rows:
        make, model = parse_identity(row["title"])
        if not make:
            continue
        group = groups.setdefault(make, {"n": 0, "prices": [], "miles": [], "per_k": [], "models": {}})
        group["n"] += 1
        if row["price"]:
            group["prices"].append(row["price"])
            if row["miles"]:
                group["per_k"].append(row["price"] / row["miles"] * 1000)
        if row["miles"]:
            group["miles"].append(row["miles"])
        if model:
            group["models"][model] = group["models"].get(model, 0) + 1

    items = [
        {
            "make": make,
            "n": group["n"],
            "median": int(statistics.median(group["prices"])) if group["prices"] else None,
            "miles_n": len(group["miles"]),
            "miles_median": int(statistics.median(group["miles"])) if group["miles"] else None,
            "per_k": int(statistics.median(group["per_k"])) if group["per_k"] else None,
            "top_models": sorted(
                group["models"].items(), key=lambda kv: (-kv[1], kv[0])
            )[:3],
        }
        for make, group in groups.items()
    ]
    items.sort(key=lambda item: (-item["n"], item["make"]))
    return {"items": items[:top], "makes": len(items), "rows": len(rows)}


AGE_BUCKETS = (
    (0, 7, "0-7d"),
    (8, 14, "8-14d"),
    (15, 21, "15-21d"),
    (22, 30, "22-30d"),
    (31, 10**6, "31d+"),
)


def age_profile(rows: list[dict], now: datetime | None = None) -> dict:
    """How long cars sit, measured by the seller's posted date alone.

    `first_seen` is when *we* first saw a car, so a pool collected over two days
    reports every car as 0-2 days old however long it has actually been listed -
    the histogram then measures the watcher's uptime, not the market (on the
    live box: 109 of 180 in-budget cars were first seen today, and every one
    landed in the 0-7d bar). Ages come from `posted_at` only, and the rows
    without one are counted separately so the page states what it left out.
    """
    now = now or datetime.now(timezone.utc)
    ages: list[int] = []
    undated = 0
    for row in rows:
        hours = hours_since(row["posted_at"], now)
        if hours is None:
            undated += 1
            continue
        ages.append(max(0, int(hours // 24)))
    counts = {label: 0 for _, _, label in AGE_BUCKETS}
    for days in ages:
        for low, high, label in AGE_BUCKETS:
            if low <= days <= high:
                counts[label] += 1
                break
    ages.sort()
    return {
        "n": len(rows),
        "dated": len(ages),
        "undated": undated,
        "median_days": int(statistics.median(ages)) if ages else None,
        "p90_days": _pct(ages, 0.9),
        "older_than_21": sum(1 for days in ages if days > 21),
        "buckets": [(label, counts[label]) for _, _, label in AGE_BUCKETS],
    }


def _guarded(row: dict) -> bool:
    """True when a car is eligible to be called a value - not a wreck or parts."""
    text = f"{row.get('title') or ''} {row.get('title_status') or ''}".lower()
    return not any(flag in text for flag in SHORTLIST_GUARD)


def cheap_flags(rows: list[dict]) -> int:
    """Rows priced like bait/parts - counted so the dashboard can show them."""
    return sum(1 for row in rows if row["price"] and row["price"] < MIN_VALUE_PRICE)


def standouts(rows: list[dict], limit: int = 10, min_comps: int = 5) -> list[dict]:
    """Cars priced meaningfully below comparable ones - or nothing at all.

    Comparator ladder: same make/model, year ±2, mileage ±40k (needs >=5 comps);
    else same make, year ±2 (needs >=8). Three guards keep this honest:
    the pick needs a known mileage, it must clear MIN_VALUE_PRICE, and a residual
    below TOO_GOOD is treated as explained (wreck, salvage, bait) rather than
    lucky. Selling a $650 van as an 87%-off unicorn is how a deal finder loses
    its owner's trust on day one.
    """
    enriched = []
    for row in rows:
        if not row["price"] or not row["year"] or not row["miles"]:
            continue
        make, model = parse_identity(row["title"])
        if make:
            enriched.append({**row, "make": make, "model": model})

    by_make: dict[str, list[dict]] = {}
    by_model: dict[tuple[str, str], list[dict]] = {}
    for row in enriched:
        by_make.setdefault(row["make"], []).append(row)
        if row["model"]:
            by_model.setdefault((row["make"], row["model"]), []).append(row)

    results: list[dict] = []
    for target in enriched:
        if target["price"] < MIN_VALUE_PRICE or not _guarded(target):
            continue
        comps = [
            other
            for other in by_model.get((target["make"], target["model"]), [])
            if other is not target
            and abs(other["year"] - target["year"]) <= 2
            and abs(other["miles"] - target["miles"]) <= 40000
        ]
        basis = f"{target['make']} {target['model']} \u00b12y"
        model_basis = len(comps) >= min_comps
        if not model_basis:
            comps = [
                other
                for other in by_make.get(target["make"], [])
                if other is not target and abs(other["year"] - target["year"]) <= 2
            ]
            basis = f"{target['make']} \u00b12y"
        if len(comps) < (min_comps if model_basis else 8):
            continue
        prices = sorted(other["price"] for other in comps)
        median = statistics.median(prices)
        if median <= 0:
            continue
        residual = target["price"] / median - 1
        if residual > -0.10 or residual < TOO_GOOD:
            continue
        results.append(
            {
                **target,
                "comp_n": len(prices),
                "comp_median": int(median),
                "residual": residual,
                "basis": basis,
            }
        )
    results.sort(key=lambda item: item["residual"])
    return results[:limit]


def search_context(
    conn, watch: str, now: datetime | None = None
) -> dict:
    """One description of a search, shared by `/watches` and `/market`.

    Both surfaces must describe the same search the same way: what it asks for,
    what it costs, whether it is polling, and when it last changed. Whatever
    only one of them knows how to say is exactly where the two drift apart
    (ADR-010's lesson, applied to more than counts).
    """
    now = now or datetime.now(timezone.utc)
    row = conn.execute(
        "SELECT url, max_price, max_miles, paused, last_polled_at"
        " FROM watches WHERE name = ?",
        (watch,),
    ).fetchone()
    if row is None:
        return {}
    poll = conn.execute(
        "SELECT ts, ok, result_count FROM poll_health"
        " WHERE watch_name = ? ORDER BY id DESC LIMIT 1",
        (watch,),
    ).fetchone()
    change = conn.execute(
        "SELECT changed_at, reason FROM watch_history"
        " WHERE watch_name = ? ORDER BY id DESC LIMIT 1",
        (watch,),
    ).fetchone()
    return {
        "keywords": urlseed.keywords_from_url(row["url"]),
        "purveyor": urlseed.purveyor_from_url(row["url"]),
        "max_price": row["max_price"],
        "max_miles": row["max_miles"],
        "paused": bool(row["paused"]),
        "last_poll_age": hours_since(row["last_polled_at"], now),
        "poll_ok": None if poll is None else bool(poll["ok"]),
        # How big the last page was: at the cap, the pool is a window
        # onto a bigger market and every count on this screen inherits it.
        "result_count": None if poll is None else poll["result_count"],
        "changed_at": None if change is None else change["changed_at"],
        "changed_reason": None if change is None else change["reason"],
        "changed_age": None if change is None else hours_since(change["changed_at"], now),
    }


def watch_stats(conn, name: str, now: datetime | None = None) -> dict:
    """The numbers /watches and /market both show for one search.

    `seen` is the all-time hit count - the same quantity `store.count_for_watch`
    reports - while active/in-budget/unique come from the scoped cohort. One
    source means the dashboard and the market page can never disagree about
    what this search is holding, and `search_context` rides along so they also
    agree about what it is asking for.
    """
    cohort = load_cohort(conn, now=now, watch=name)
    stats = {
        "seen": cohort.tracked,
        "active": cohort.active,
        "in_budget": cohort.in_budget,
        "unique": cohort.unique,
        "max_price": cohort.max_price,
        "max_miles": cohort.max_miles,
    }
    stats.update(search_context(conn, name, now=now))
    return stats


def home_stats(conn, now: datetime | None = None) -> dict:
    """Counts for the home card: the whole store in four numbers.

    Read straight from the tables rather than from a cohort: home must stay
    cheap (it is the screen every session starts on) and must never depend on
    one watch being selected.
    """
    now = now or datetime.now(timezone.utc)
    shortlisted = conn.execute(
        "SELECT count(*) FROM listings WHERE status = ?", (store.STATUS_SHORTLISTED,)
    ).fetchone()[0]
    added_today = conn.execute(
        "SELECT count(*) FROM listings WHERE substr(first_seen, 1, 10) = ?",
        (now.date().isoformat(),),
    ).fetchone()[0]
    poll = conn.execute("SELECT ts, ok FROM poll_health ORDER BY id DESC LIMIT 1").fetchone()
    return {
        "shortlisted": shortlisted,
        "added_today": added_today,
        # Both None-safes: a fresh install has no polls and no listings yet.
        "last_poll_age": None if poll is None else hours_since(poll["ts"], now),
        "last_poll_ok": None if poll is None else bool(poll["ok"]),
    }


def page_data(
    conn,
    page: str = "overview",
    now: datetime | None = None,
    watch: str | None = None,
    band: int | None = None,
    index: int = 0,
) -> dict:
    """Everything one dashboard page needs, computed in a single pass.

    The UI layer stays thin: it asks for a page and renders what comes back,
    so a new page is a renderer here plus one entry in cards.MARKET_RENDERERS.
    `watch` scopes the whole page to one search's pool and budget; `band` +
    `index` narrow the cars page to one price band and one screen of it.
    """
    now = now or datetime.now(timezone.utc)
    cohort = load_cohort(conn, now=now, watch=watch)
    rows = cohort.rows
    # The page rides along: an empty page must still know which page it is, or
    # its nav claims to be page 1 and its refresh loads a different screen.
    payload: dict = {"cohort": cohort, "page": page}
    if watch is not None:
        payload["search"] = search_context(conn, watch, now=now)

    # One width for the whole page: the bars, the band buttons and the list a
    # band opens all have to cut at the same prices or a tap shows a count the
    # bar never claimed.
    width = band_width_for(cohort.flow, cohort.max_price, rows)
    payload["band_width"] = width

    # Charts and counts are computed for every page, not just Overview: a
    # callback naming a page this flow no longer has falls back to its first
    # page, and that renderer must find its data here instead of a KeyError.
    # A pool nothing caps still has to be reachable from its own chart: a
    # ceiling short of the dearest car leaves it counted in "in budget" while
    # no band button can open it.
    ceiling = cohort.max_price or (
        top_band(rows, width) if cohort.flow.band_width else None
    )
    payload["summary"] = price_summary(rows)
    payload["bands"] = price_bands(rows, width=width, ceiling=ceiling)
    payload["health"] = {
        "n": len(rows),
        "miles": sum(1 for row in rows if row["miles"]),
        "posted": sum(1 for row in rows if row["posted_at"]),
        "flagged": cheap_flags(rows),
    }

    if page in ("car", "items"):
        cars = cars_page(rows, band=band, index=index, width=width)
        # Only the eight rows on screen are decorated, in one query: the drop
        # and the age are what turns a row into a card.
        cars["items"] = _with_card_facts(conn, cars["items"], now)
        payload["cars"] = cars
    elif page == "years":
        payload["years"] = year_profile(rows)
    elif page == "makes":
        payload["makes"] = make_profile(rows)
    elif page == "age":
        payload["age"] = age_profile(rows, now)
    elif page == "value":
        payload["value"] = standouts(rows)
    return payload

