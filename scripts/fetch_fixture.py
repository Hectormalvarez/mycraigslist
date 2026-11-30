"""Dev-time fixture refresher: save one live page for offline parser tests.

Run rarely and by hand: `python scripts/fetch_fixture.py <url> [output-path]`.
One request per run; never wire this into tests or the runner (ADR-001).
"""

from __future__ import annotations

import sys
from pathlib import Path

from mcraigs.poller import fetch, make_client

BASE = Path(__file__).parent.parent / "tests" / "fixtures"


def main() -> None:
    url = sys.argv[1] if len(sys.argv) > 1 else "https://sfbay.craigslist.org/search/cta"
    output = BASE / (sys.argv[2] if len(sys.argv) > 2 else "search_page.html")
    with make_client() as client:
        result = fetch(client, url)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(result.html)
    print(f"saved {len(result.html)} bytes from {url} -> {output}")


if __name__ == "__main__":
    main()
