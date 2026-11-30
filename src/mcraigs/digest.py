"""Daily digest: one ranked message carrying the day's below-gate listings."""

from __future__ import annotations

from datetime import datetime

import httpx

from mcraigs import notify, store

TELEGRAM_MAX_CHARS = 4000  # headroom under the API's 4096


def digest_due(now: datetime, digest_hour: int, last_sent_day) -> bool:
    """True at the first cycle at/after the digest hour on a new day."""
    if last_sent_day == now.date():
        return False
    return now.hour >= digest_hour


def build_digest_message(items, offset: int = 0) -> str:
    """Numbered ranked digest text; `offset` continues numbering across chunks."""
    header = (
        f"\U0001f4cb daily digest - {len(items)} listings below your deal"
        " threshold, best first:"
    )
    body = "\n\n".join(
        f"#{offset + i + 1} {item['payload']}" for i, item in enumerate(items)
    )
    text = f"{header}\n\n{body}"
    return text[:TELEGRAM_MAX_CHARS]


def _chunks(items, size: int):
    for start in range(0, len(items), size):
        yield items[start : start + size]


def send_digest(conn, settings, client: httpx.Client, day: str | None = None) -> int:
    """Send every pending digest item as chunked ranked messages; idempotent.

    Returns the number of listings delivered. Already-sent items stay sent
    (sent_at set), so a restart never re-sends yesterday.
    """
    items = store.pending_digest(conn, day)
    if not items:
        return 0
    delivered = 0
    for chunk in _chunks(items, settings.digest_max_items):
        notify.send_message(
            client, settings.bot_token, settings.chat_id,
            build_digest_message(chunk, offset=delivered),
        )
        for item in chunk:
            store.mark_digest_sent(conn, item["listing_id"], item["day"])
        delivered += len(chunk)
    return delivered
