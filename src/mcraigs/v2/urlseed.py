"""v2 urlseed: turn a pasted Craigslist URL into watch material (ADR-008).

The URL is a seed, the database owns the rules: hardcoded budget params are
stripped on save (budgets are columns, editable by buttons), everything else
the owner filtered on (query, purveyor, area) stays in the URL.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

BUDGET_PARAMS = {"max_price", "min_price", "max_auto_miles", "min_auto_miles"}
CR_RE = re.compile(r"https?://[^\s<>\"']*craigslist\.org[^\s<>\"']*", re.I)
_SLUG_RE = re.compile(r"[^a-z0-9]+")


@dataclass(frozen=True)
class Seed:
    url: str  # budget params stripped, fragment dropped
    query: str  # human-readable target: 'honda civic', or last path word
    owner_only: bool
    suggested_name: str  # slug, collision-safe against existing watches
    max_price: int | None = None  # prefill from the pasted URL, when present
    max_miles: int | None = None
    postal: str | None = None  # zip the search centers on
    radius_miles: int | None = None  # how far around it


def extract_url(text: str) -> str | None:
    """The first Craigslist URL in a message, or None."""
    match = CR_RE.search(text)
    return match.group(0) if match else None


def slugify(text: str) -> str:
    return _SLUG_RE.sub("-", text.lower()).strip("-") or "watch"


def category_from_url(url: str) -> str | None:
    """The Craigslist category code a watch URL targets ('cta', 'bik', 'fur'...).

    Prefers the explicit `cat` param; falls back to the `search/<area>/<cat>`
    path shape. None when the URL carries no category, so rows stay unlabelled
    rather than inheriting a guess - which matters once one database holds
    several categories.
    """
    parsed = urlparse(url)
    explicit = dict(parse_qsl(parsed.query)).get("cat", "").strip().lower()
    if explicit:
        return explicit[:16]
    parts = [part for part in parsed.path.split("/") if part]
    if len(parts) >= 2 and parts[0] == "search":
        candidate = parts[-1].lower()
        if candidate not in {"search", "city", "area"} and len(candidate) <= 8:
            return candidate
    return None


def keywords_from_url(url: str) -> str | None:
    """The free-text keywords a watch URL searches for, or None.

    Craigslist keeps the search box's words in the `query` param; this is the
    one field the owner can rewrite from the chat, so it is read back out of
    the stored URL rather than kept in a second place.
    """
    parsed = urlparse(url)
    value = dict(parse_qsl(parsed.query, keep_blank_values=True)).get("query", "")
    return re.sub(r"\s+", " ", value).strip() or None


def purveyor_from_url(url: str) -> str | None:
    """Who is listing: 'owner', 'dealer', or None for anyone.

    Craigslist filters this server-side via `purveyor`, so it is the only
    honest way to filter by seller: `listings.seller_type` is known only for
    rows whose detail page has been read (519 of 709 on the live box), and it
    can only ever be 'owner' while the search itself excludes dealers.
    """
    parsed = urlparse(url)
    value = dict(parse_qsl(parsed.query, keep_blank_values=True)).get("purveyor", "")
    value = value.strip().lower()
    return value if value in ("owner", "dealer") else None


def replace_params(url: str, **updates: str | None) -> str:
    """Set/replace query params on a seed URL; None removes a key."""
    parsed = urlparse(url)
    query = dict(parse_qsl(parsed.query, keep_blank_values=True))
    for key, value in updates.items():
        if value is None:
            query.pop(key, None)
        else:
            query[key] = str(value)
    return urlunparse(
        parsed._replace(query=urlencode(list(query.items())), fragment="")
    )


def parse_price_input(text: str) -> int | None:
    """'$8,500' -> 8500; anything without digits -> None."""
    cleaned = re.sub(r"[^0-9]", "", text)
    return int(cleaned) if cleaned else None


def parse_miles_input(text: str) -> int | None:
    """'120k' / '120,000' / '120000 mi' -> 120000; junk -> None."""
    value = text.lower().strip()
    multiplier = 1000 if value.rstrip("miles ").endswith("k") else 1
    digits = re.sub(r"[^0-9]", "", value)
    return int(digits) * multiplier if digits else None


def parse_area_input(text: str) -> tuple[str | None, int | None]:
    """'78759' -> (zip, None); '40' or '40 mi' -> (None, 40); junk -> (None, None)."""
    value = text.strip()
    if re.fullmatch(r"\d{5}", value):
        return value, None
    match = re.fullmatch(r"(\d{1,3})\s*(?:mi|miles)?", value, re.I)
    if match:
        return None, int(match.group(1))
    return None, None


MAX_KEYWORDS_CHARS = 120


def parse_query_input(text: str) -> str | None:
    """Free text -> the keywords Craigslist's search box would receive.

    '  Honda   Odyssey EX-L ' -> 'Honda Odyssey EX-L'. Empty or whitespace-only
    input returns None so the caller can ask again instead of wiping a search.
    Capped because the whole thing rides in a URL.
    """
    value = re.sub(r"\s+", " ", text or "").strip()
    return value[:MAX_KEYWORDS_CHARS] or None


def build_search_url(
    template: str, code: str, query: str | None = None
) -> str:
    """A watch URL for one flow, borrowing city, zip and radius.

    The owner should not have to know that furniture is `fua`: picking a
    flow and typing words is the whole creation step. Everything about
    *where* to look comes from an existing search, so the new watch lands
    in the same city, zip and radius without being asked.
    """
    parsed = urlparse(template)
    kept = [
        (key, value)
        for key, value in parse_qsl(parsed.query, keep_blank_values=True)
        if key not in BUDGET_PARAMS and key not in ("cat", "query")
    ]
    kept.insert(0, ("cat", code))
    if query:
        kept.append(("query", query))
    path = parsed.path or "/search/city/austin-tx"
    return urlunparse(
        parsed._replace(path=path, query=urlencode(kept), fragment="")
    )


def find_seed(
    text: str, existing_names: set[str], any_noun: str = "car"
) -> Seed | None:
    """Parse a pasted URL into a Seed; None when the text holds no CR URL.

    `any_noun` names a search with no keywords: a car watch that browses
    the whole category is "any car", a furniture one is "any item".
    """
    raw = extract_url(text)
    if raw is None:
        return None
    parsed = urlparse(raw)
    original = dict(parse_qsl(parsed.query, keep_blank_values=True))
    kept = [(k, v) for k, v in parse_qsl(parsed.query, keep_blank_values=True)
            if k not in BUDGET_PARAMS]
    params = dict(kept)
    stripped = urlunparse(parsed._replace(query=urlencode(kept), fragment=""))

    query = (params.get("query") or "").strip().replace("+", " ")
    if not query:
        # Craigslist's path is /search/<city>/<area>: a place, never keywords.
        # A watch with no `query` param browses the whole category, and naming it
        # "austin tx" would put a location where its keywords belong - which then
        # reads as an editable keyword string in the setup card.
        query = f"any {any_noun}"

    base = slugify(query)
    name = base
    suffix = 2
    while name in existing_names:
        name = f"{base}-{suffix}"
        suffix += 1

    def _int_param(key: str) -> int | None:
        value = original.get(key, "").strip()
        return int(value) if value.isdigit() else None

    return Seed(
        url=stripped,
        query=query,
        owner_only=params.get("purveyor") == "owner",
        suggested_name=name,
        max_price=_int_param("max_price"),
        max_miles=_int_param("max_auto_miles"),
        postal=(original.get("postal") or "").strip() or None,
        radius_miles=_int_param("radius"),
    )
