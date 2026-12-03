"""v2 flows: what a watch is watching, in one registry (ADR-016).

A watch is a saved Craigslist search. Which *kind* of thing that search is
about decides everything above the scraper: whether mileage is a budget field,
what "too cheap to be real" means, which dashboard pages make sense, and what
the bot calls the things it found.

The scraper needed no changes to serve other categories. Measured against the
live site on 2026-12-03: `li.cl-static-search-result` and `div.attr` are the
same markup in every category, and `posted_at` parses on furniture and bikes
exactly as it does on cars. What was car-shaped was every constant downstream:

* ``market.PRICE_FLOOR = 500`` drops 79% of the furniture pool and 92% of the
  all-for-sale pool (their medians are $200 and $20; cars are $8,850).
* ``price_bands(width=2000)`` puts an entire furniture market in one band -
  its p90 is $725.
* ``parse_identity`` reads make/model out of a title, which is a car title.
* ``CAR_ATTR_FIELDS`` knows five car attributes and silently drops
  ``condition``, ``sale_size`` and ``sale_manufacturer``.

So a flow carries those facts, and nothing else needs to know the category.
Adding one later is an entry here plus a test, never a new code path.
"""

from __future__ import annotations

from dataclasses import dataclass

from mcraigs.v2 import urlseed


@dataclass(frozen=True)
class Flow:
    """One kind of watch: its category, its budgets, its pages, its nouns."""

    key: str  # stable slug: callbacks, config, tests
    label: str  # what the picker button says
    emoji: str
    noun: str  # one of them: "car", "item"
    plural: str  # the list: "cars", "items"
    codes: tuple[str, ...] = ()  # Craigslist `cat` codes that imply this flow
    price_floor: int = 0  # below this a price is bait or a typo, not a market
    band_width: int | None = None  # None: derive from the cohort's own spread
    budget_fields: tuple[str, ...] = ("price",)  # ("price", "miles") for cars
    pages: tuple[str, ...] = ("overview", "age", "items")  # dashboard nav, in order
    attr_labels: tuple[tuple[str, str], ...] = ()  # (attr key, short label)
    price_ladder: tuple[int, ...] = ()  # setup-card presets, cheapest first
    keywords_required: bool = False  # refuse a watch that filters nothing
    # Cars list five attributes because those are the five worth a line.
    # Other categories have keys we cannot enumerate ahead of time, so
    # they show whatever the detail page actually carried.
    discover_attrs: bool = True
    dealer_variants: bool = False  # does this category have dealer listings?

    @property
    def money_only(self) -> bool:
        """True when mileage is meaningless here, so no card may show it."""
        return "miles" not in self.budget_fields


CARS = Flow(
    key="cars",
    label="Cars",
    emoji="\U0001f697",
    noun="car",
    plural="cars",
    codes=("cta", "ctd"),
    # $500 is the down-payment bait floor: 1 of 329 live cars sits under it,
    # so keeping the pool clean costs nothing.
    price_floor=500,
    # Explicit, not derived: 2,000 is what this dashboard has always cut with,
    # and re-cutting it would move every band the owner knows.
    band_width=2000,
    budget_fields=("price", "miles"),
    pages=("overview", "price", "years", "makes", "age", "value"),
    attr_labels=(
        ("auto_bodytype", "body"),
        ("auto_transmission", "trans"),
        ("auto_drivetrain", "drive"),
        ("auto_fuel_type", "fuel"),
        ("auto_cylinders", "cyl"),
    ),
    price_ladder=(8000, 10000, 12000, 15000),
    dealer_variants=True,
    discover_attrs=False,  # the five above are the whole car card
)

FURNITURE = Flow(
    key="furniture",
    label="Furniture",
    emoji="\U0001fa91",
    noun="item",
    plural="items",
    codes=("fua", "fud"),
    # No bait floor: a $15 drawer pull is a real listing, not a financing
    # teaser. 247 of 314 live furniture prices are under $500.
    price_floor=0,
    attr_labels=(
        ("condition", "condition"),
        ("sale_manufacturer", "make"),
        ("sale_model", "model"),
        ("sale_size", "size"),
    ),
    price_ladder=(200, 500, 1000, 2000),
    # `fua` is furniture *by owner*; Craigslist filters sellers inside a
    # category, it cannot add them. Dealers live in `fud` - a different
    # search, so there is nothing for this toggle to switch.
    dealer_variants=False,
)

# The general "For Sale" category. Deliberately keyword-required: unfiltered it
# is the newest ~357 items city-wide, which is neither a market (it contains 2
# of the 347 cars we track) nor a usable alert stream (median price $20).
ANYTHING = Flow(
    key="anything",
    label="Anything for sale",
    emoji="\U0001f195",
    noun="item",
    plural="items",
    codes=("sss",),
    price_floor=0,
    attr_labels=(
        ("condition", "condition"),
        ("sale_manufacturer", "make"),
        ("sale_model", "model"),
        ("sale_size", "size"),
    ),
    price_ladder=(50, 100, 250, 500),
    keywords_required=True,
)

# Anything not (yet) built out: honest about what it does not know. A bike
# watch lands here and still works - price bands, age, item pages - it just
# carries no car assumptions and no category-specific page set.
GENERIC = Flow(
    key="general",
    label="Anything else",
    emoji="\U0001f4cb",
    noun="item",
    plural="items",
    price_floor=0,
)

FLOWS: tuple[Flow, ...] = (CARS, FURNITURE, ANYTHING)

_BY_KEY: dict[str, Flow] = {flow.key: flow for flow in FLOWS}
_BY_CODE: dict[str, Flow] = {code: flow for flow in FLOWS for code in flow.codes}


def by_key(key: str | None) -> Flow | None:
    """The flow a picker or callback names, or None when the key is unknown."""
    return _BY_KEY.get((key or "").strip().lower())


def for_code(code: str | None) -> Flow:
    """The flow a Craigslist category code belongs to; GENERIC when unknown.

    Never raises and never guesses a car: an unbuilt category degrades to the
    profile that claims nothing, which is the point of having one at all.
    """
    return _BY_CODE.get((code or "").strip().lower(), GENERIC)


def for_url(url: str | None) -> Flow:
    """The flow a watch URL targets, read from its `cat` code."""
    return for_code(urlseed.category_from_url(url or ""))
