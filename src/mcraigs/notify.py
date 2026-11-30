"""Notifier seam: one function to deliver an alert.

Telegram is the first channel; email/ntfy land behind the same shape later
(Architect gate: seam now, framework never). Failed sends stay 'pending' in
the store and are retried every loop, so an outage never loses a car.
"""

from __future__ import annotations

import html
import json

import httpx

from mcraigs import store

TELEGRAM_API = "https://api.telegram.org"


class SendMessageError(Exception):
    """Raised when Telegram rejects or cannot receive a message."""


def format_alert(listing: dict, score_value: int | None = None) -> str:
    """The message a user actually reads: title, price, mileage, link."""
    title = listing.get("title") or "Untitled listing"
    price = listing.get("price")
    price_str = f"${price:,}" if isinstance(price, int) else "price n/a"
    miles = listing.get("miles")
    miles_str = f"{miles:,} mi" if isinstance(miles, int) else "mileage n/a"
    location = listing.get("location") or "unknown area"
    seller = listing.get("seller_type")
    seller_str = f" \u00b7 {seller}" if seller else ""
    url = listing.get("url") or ""
    score_line = f"\nscore {score_value}/100" if score_value is not None else ""
    return (
        f"\U0001f697 {html.escape(title[:200])}\n"
        f"{price_str} \u00b7 {miles_str}{seller_str} \u00b7 {html.escape(location[:80])}"
        f"{score_line}\n"
        f"{url}"
    )


def send_message(
    client: httpx.Client, bot_token: str, chat_id: str, text: str
) -> None:
    """POST one message to the Telegram Bot API; raise on any rejection."""
    url = f"{TELEGRAM_API}/bot{bot_token}/sendMessage"
    response = client.post(
        url,
        json={"chat_id": int(chat_id), "text": text},
    )
    if response.status_code != 200:
        raise SendMessageError(f"telegram http {response.status_code}")
    body = response.json()
    if not body.get("ok"):
        raise SendMessageError(f"telegram refused: {body.get('description')}")


def deliver_pending(
    conn,  # noqa: ANN001 - sqlite3.Connection
    client: httpx.Client,
    bot_token: str,
    chat_id: str,
) -> int:
    """Send every pending alert; return how many went out.

    Failed sends keep their pending status with an bumped attempt count;
    alerts that exhausted their retries are skipped, not hammered.
    """
    sent = 0
    for alert in store.pending_alerts(conn):
        if store.alert_gave_up(conn, alert["listing_id"], alert["channel"]):
            continue
        try:
            send_message(client, bot_token, chat_id, alert["payload"])
        except SendMessageError:
            store.bump_alert_attempt(conn, alert["listing_id"], alert["channel"])
            continue
        store.mark_alert_sent(conn, alert["listing_id"], alert["channel"])
        sent += 1
    return sent


def queue_and_deliver(
    conn,  # noqa: ANN001 - sqlite3.Connection
    listing: dict,
    client: httpx.Client,
    bot_token: str,
    chat_id: str,
    score_value: int | None = None,
) -> bool:
    """Queue one listing's alert and try to send it immediately.

    Returns True when the message went out (or was already delivered).
    """
    payload = format_alert(listing, score_value)
    store.queue_alert(conn, listing["listing_id"], "telegram", payload)
    deliver_pending(conn, client, bot_token, chat_id)
    (status,) = conn.execute(
        "SELECT status FROM alerts WHERE listing_id = ? AND channel = 'telegram'",
        (listing["listing_id"],),
    ).fetchone()
    return status == "sent"


def dumps(payload: dict) -> str:
    """Stable JSON for payloads stored in the alerts table."""
    return json.dumps(payload, sort_keys=True)
