"""Parse Craigslist search pages into listing rows. Pure functions, offline-testable."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from urllib.parse import urlparse

from bs4 import BeautifulSoup

_YEAR_RE = re.compile(r"\b(19[5-9]\d|20[0-3]\d)\b")
_PRICE_RE = re.compile(r"^\$([\d,]+)$")


@dataclass(frozen=True)
class ListingRow:
    """One search-result row. `miles` is None here; detail pages supply it."""

    listing_id: str
    title: str
    url: str
    price: int | None = None
    miles: int | None = None
    location: str = ""
    year: int | None = None
    raw: dict = field(default_factory=dict)


def listing_id_from_url(url: str) -> str:
    """Stable listing id: the unique token ending the /view/d/... href.

    e.g. https://www.craigslist.org/view/d/slug/fsBj9Fg2vsAWMWAEt3eWeB
    -> fsBj9Fg2vsAWMWAEt3eWeB. Falls back to the full URL when the shape
    is unexpected (no path), so dedupe never silently collides.
    """
    path = urlparse(url).path
    if not path.strip("/"):
        return url
    tail = path.rstrip("/").rsplit("/", 1)[-1]
    return tail.split(".", 1)[0] if tail else url


def parse_price(text: str) -> int | None:
    """'$1,495' -> 1495. Anything unparsable -> None (never a wrong zero)."""
    match = _PRICE_RE.match(text.strip())
    if not match:
        return None
    return int(match.group(1).replace(",", ""))


def parse_year(title: str) -> int | None:
    """First plausible model year in a title: '2009 Honda Pilot LX' -> 2009."""
    match = _YEAR_RE.search(title)
    return int(match.group(1)) if match else None


def parse_search_page(html: str) -> list[ListingRow]:
    """All result rows on one search page, deduped by listing id."""
    soup = BeautifulSoup(html, "html.parser")
    rows: list[ListingRow] = []
    seen: set[str] = set()

    for li in soup.find_all("li", class_="cl-static-search-result"):
        anchor = li.find("a")
        if anchor is None:
            continue
        url = anchor.get("href", "").strip()
        if not url:
            continue

        title_el = li.find(class_="title")
        title = title_el.get_text(" ", strip=True) if title_el else li.get("title", "").strip()
        price_el = li.find(class_="price")
        location_el = li.find(class_="location")

        listing_id = listing_id_from_url(url)
        if listing_id in seen:
            continue
        seen.add(listing_id)

        rows.append(
            ListingRow(
                listing_id=listing_id,
                title=title,
                url=url,
                price=parse_price(price_el.get_text(strip=True)) if price_el else None,
                miles=None,
                location=location_el.get_text(" ", strip=True) if location_el else "",
                year=parse_year(title),
                raw={
                    "title_attr": li.get("title", ""),
                    "price_text": price_el.get_text(strip=True) if price_el else "",
                    "location_text": (
                        location_el.get_text(" ", strip=True) if location_el else ""
                    ),
                },
            )
        )
    return rows
