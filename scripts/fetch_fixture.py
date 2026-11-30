"""Dev-time fixture refresher: save one live search page for offline parser tests.

Run rarely and by hand: `python scripts/fetch_fixture.py <search-url>`.
One request per run; never wire this into tests or the runner (ADR-001).
"""

from __future__ import annotations

import sys
from pathlib import Path

from mcraigs.poller import fetch, make_client

FIXTURE = Path(__file__).parent.parent / "tests" / "fixtures" / "search_page.html"


def main() -> None:
    url = sys.argv[1] if len(sys.argv) > 1 else "https://sfbay.craigslist.org/search/cta"
    with make_client() as client:
        result = fetch(client, url)
    FIXTURE.parent.mkdir(parents=True, exist_ok=True)
    FIXTURE.write_text(result.html)
    print(f"saved {len(result.html)} bytes from {url} -> {FIXTURE}")


if __name__ == "__main__":
    main()
