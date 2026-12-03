"""Dev-time fixture refresher: save one live page for offline parser tests.

Run rarely and by hand: `python scripts/fetch_fixture.py <url> [output-path]`.
One request per run; never wire this into tests or the runner (ADR-001).

Updated for v2: the v1 `mcraigs.poller` helper is gone, so this goes through
`mcraigs.v2.scraper` - the same client, headers and retry semantics the bot
uses. That is deliberate: a fixture captured by a different client can parse
differently from the pages the bot actually sees.
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

from mcraigs.v2 import scraper

BASE = Path(__file__).parent.parent / "tests" / "fixtures"


async def grab(url: str) -> str:
    """Fetch one page, closing the client even when the fetch raises."""
    async with scraper.make_client() as client:
        result = await scraper.fetch(client, url)
    return result.html


def main() -> None:
    url = sys.argv[1] if len(sys.argv) > 1 else "https://sfbay.craigslist.org/search/cta"
    output = BASE / (sys.argv[2] if len(sys.argv) > 2 else "search_page.html")
    html = asyncio.run(grab(url))
    output.parent.mkdir(parents=True, exist_ok=True)
    # utf-8 explicitly: a fixture must round-trip what Craigslist served, not
    # whatever the host locale happens to be.
    output.write_text(html, encoding="utf-8")
    print(f"saved {len(html)} bytes from {url} -> {output}")


if __name__ == "__main__":
    main()

