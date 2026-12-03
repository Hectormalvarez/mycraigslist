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


@dataclass(frozen=True)
class DetailInfo:
    """What a detail page adds over a list row.

    `attrs` is every structured attribute Craigslist exposes for the posting,
    keyed by its stable class name (`auto_miles`, `condition`, `auto_title_status`,
    `makemodel`, ...). Cars are the first consumer; the same keys exist for other
    categories, so nothing here is car-specific beyond the `miles` convenience.
    """

    miles: int | None = None
    seller_type: str | None = None
    title_status: str | None = None
    price: int | None = None
    posted_at: str | None = None
    updated_at: str | None = None
    attrs: dict[str, str] = field(default_factory=dict)


_ODOMETER_RE = re.compile(r"odometer:\s*([\d,]+)", re.I)
_TITLE_STATUS_RE = re.compile(
    r"title status:\s*([a-z ]+?)"
    r"(?=\s+(?:transmission|fuel|odometer|condition|drive|type|paint|cylinders|engine|title status)\b|$)",
    re.I,
)


def parse_attrs(soup: BeautifulSoup) -> dict[str, str]:
    """Every structured attribute on a detail page, keyed by its Craigslist class.

    Markup is uniform across categories::

        <div class="attr auto_miles">
          <span class="labl">odometer:</span>
          <span class="valu">179,628</span>
        </div>

    The class after ``attr`` is stable (`auto_miles`, `condition`,
    `auto_title_status`, `size`, ...), which is what lets one extractor serve
    every category. The ``important`` group carries the canonical make/model as
    ``valu makemodel`` - worth keeping because listing titles are free text.
    """
    attrs: dict[str, str] = {}
    for div in soup.select("div.attr"):
        classes = [name for name in (div.get("class") or []) if name != "attr"]
        key = classes[0] if classes else ""
        values = div.select("span.valu")
        if key == "important":
            for value_el in values:
                value_classes = [
                    name for name in (value_el.get("class") or []) if name != "valu"
                ]
                text = value_el.get_text(" ", strip=True)
                if value_classes and value_classes[0] != "year" and text:
                    attrs.setdefault(value_classes[0], text)  # year is parsed already
            continue
        if not key:
            continue
        text = " ".join(el.get_text(" ", strip=True) for el in values).strip()
        if text:
            attrs.setdefault(key, text)
    return attrs


def _attr_miles(attrs: dict[str, str]) -> int | None:
    """Miles from the attribute group, for pages whose prose regex misses."""
    raw = (attrs.get("auto_miles") or attrs.get("odometer") or "").replace(",", "").strip()
    return int(raw) if raw.isdigit() else None


def parse_detail_page(html: str) -> DetailInfo:
    """Miles, seller type, and title status from one listing detail page."""
    soup = BeautifulSoup(html, "html.parser")
    text = soup.get_text(" ", strip=True)
    attrs = parse_attrs(soup)

    odometer = _ODOMETER_RE.search(text)
    miles = int(odometer.group(1).replace(",", "")) if odometer else _attr_miles(attrs)

    title_tag = (soup.title.string or "").lower() if soup.title else ""
    if "by owner" in title_tag:
        seller_type = "owner"
    elif "dealer" in title_tag:
        seller_type = "dealer"
    else:
        seller_type = None

    title_status = _TITLE_STATUS_RE.search(text)
    price_el = soup.select_one(".price")
    posted_el = soup.select_one("time.date")

    # Seller edits add an "updated:" line to .postinginfos; pages that were
    # never edited have none. Absent or malformed -> None, never an exception.
    updated_at: str | None = None
    for info_p in soup.select(".postinginfo"):
        if info_p.get_text(" ", strip=True).lower().startswith("updated:"):
            updated_el = info_p.select_one("time.date")
            updated_at = updated_el.get("datetime") if updated_el else None
            break

    return DetailInfo(
        miles=miles,
        seller_type=seller_type,
        title_status=(
            title_status.group(1).strip()
            if title_status
            else attrs.get("auto_title_status")
        ),
        price=parse_price(price_el.get_text(strip=True)) if price_el else None,
        posted_at=posted_el.get("datetime") if posted_el else None,
        updated_at=updated_at,
        attrs=attrs,
    )
