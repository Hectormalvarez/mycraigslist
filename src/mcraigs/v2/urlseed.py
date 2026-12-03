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


def find_seed(text: str, existing_names: set[str]) -> Seed | None:
    """Parse a pasted URL into a Seed; None when the text holds no CR URL."""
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
        words = [w for w in parsed.path.split("/") if w and w != "search"]
        query = words[-1].replace("-", " ") if words else "any car"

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
