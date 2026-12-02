"""Notifier seam: one function to deliver an alert.

Telegram is the first channel; email/ntfy land behind the same shape later
(Architect gate: seam now, framework never). Failed sends stay 'pending' in
the store and are retried every loop, so an outage never loses a car.
"""

from __future__ import annotations

import html
from dataclasses import dataclass

import httpx

from mcraigs import store

TELEGRAM_API = "https://api.telegram.org"
TELEGRAM_CHANNEL = "telegram"


class SendMessageError(Exception):
    """Raised when Telegram rejects or cannot receive a message."""


def format_alert(
    listing: dict, score_value: int | None = None, search_name: str | None = None
) -> str:
    """The message a user actually reads: search label, title, price, miles."""
    title = listing.get("title") or "Untitled listing"
    price = listing.get("price")
    price_str = f"${price:,}" if isinstance(price, int) else "price n/a"
    miles = listing.get("miles")
    miles_str = f"{miles:,} mi" if isinstance(miles, int) else "mileage n/a"
    location = listing.get("location") or "unknown area"
    seller = listing.get("seller_type")
    seller_str = f" \u00b7 {seller}" if seller else ""
    url = listing.get("url") or ""
    label = f"[{search_name}] " if search_name else ""
    score_line = f"\nscore {score_value}/100" if score_value is not None else ""
    return (
        f"\U0001f697 {label}{html.escape(title[:200])}\n"
        f"{price_str} \u00b7 {miles_str}{seller_str} \u00b7 {html.escape(location[:80])}"
        f"{score_line}\n"
        f"{url}"
    )


def send_message(
    client: httpx.Client, bot_token: str, chat_id: str, text: str
) -> None:
    """POST one message to the Telegram Bot API; raise on any rejection.

    Connection-level failures (DNS, refused, timeout) are converted to
    SendMessageError here - the single choke point - so callers' retry
    logic only ever has to handle one exception type. Without this, a
    network blip would crash the run loop (found in code review).
    """
    url = f"{TELEGRAM_API}/bot{bot_token}/sendMessage"
    try:
        response = client.post(
            url,
            json={"chat_id": int(chat_id), "text": text},
        )
    except httpx.HTTPError as exc:
        raise SendMessageError(f"telegram unreachable: {exc}") from exc
    if response.status_code != 200:
        raise SendMessageError(f"telegram http {response.status_code}")
    body = response.json()
    if not body.get("ok"):
        raise SendMessageError(f"telegram refused: {body.get('description')}")


@dataclass(frozen=True)
class TgUpdate:
    """One inbound Telegram message, parsed from getUpdates."""

    update_id: int
    chat_id: int | None
    text: str


def fetch_updates(
    client: httpx.Client,
    bot_token: str,
    offset: int = 0,
) -> tuple[list[TgUpdate], int]:
    """One short getUpdates poll: return new messages plus the next offset.

    timeout=0 makes Telegram answer immediately, so a command tick never
    starves the Craigslist poll cycle (ADR-003 forbids long-polling).
    Connection failures raise SendMessageError - the single choke point -
    so the runner's tick handler can log and keep looping.
    """
    url = f"{TELEGRAM_API}/bot{bot_token}/getUpdates"
    try:
        response = client.get(
            url,
            params={"timeout": 0, "offset": offset, "allowed_updates": "message"},
        )
    except httpx.HTTPError as exc:
        raise SendMessageError(f"telegram unreachable: {exc}") from exc
    if response.status_code != 200:
        raise SendMessageError(f"telegram http {response.status_code}")
    body = response.json()
    if not body.get("ok"):
        raise SendMessageError(f"telegram refused: {body.get('description')}")

    updates: list[TgUpdate] = []
    for item in body.get("result", []):
        message = item.get("message")
        if message is None:
            continue  # edits/callbacks advance the offset but carry no text
        chat = message.get("chat") or {}
        updates.append(
            TgUpdate(
                update_id=int(item["update_id"]),
                chat_id=chat.get("id"),
                text=str(message.get("text") or ""),
            )
        )
    ids = [int(item["update_id"]) for item in body.get("result", [])]
    next_offset = max(ids) + 1 if ids else offset
    return updates, next_offset


def deliver_pending(
    conn,  # noqa: ANN001 - sqlite3.Connection
    client: httpx.Client,
    bot_token: str,
    chat_id: str,
) -> int:
    """Send every pending alert; return how many went out.

    Failed sends keep their pending status with a bumped attempt count;
    alerts that exhaust their retries fire a one-time meta-alert (queued,
    so it survives the ongoing outage) instead of vanishing silently.
    """
    sent = 0
    for alert in store.pending_alerts(conn):
        if store.alert_gave_up(conn, alert["listing_id"], alert["channel"]):
            continue
        try:
            send_message(client, bot_token, chat_id, alert["payload"])
        except SendMessageError:
            store.bump_alert_attempt(conn, alert["listing_id"], alert["channel"])
            if store.alert_gave_up(conn, alert["listing_id"], alert["channel"]):
                _queue_gave_up_notice(conn, alert)
            continue
        store.mark_alert_sent(conn, alert["listing_id"], alert["channel"])
        sent += 1
    return sent


def _queue_gave_up_notice(conn, alert) -> None:  # noqa: ANN001 - sqlite3.Row
    """Queue one warning that a listing could not be delivered after N tries."""
    listing_id = alert["listing_id"]
    if listing_id.startswith("meta:"):
        return  # never meta about meta
    meta_id = f"meta:gave-up:{listing_id}"
    payload = (
        "\u26a0\ufe0f mcraigslist: a qualifying listing could not be delivered"
        f" after repeated failures and has stopped retrying.\n{alert['payload']}"
    )
    store.queue_alert(conn, meta_id, TELEGRAM_CHANNEL, payload)


def queue_and_deliver(
    conn,  # noqa: ANN001 - sqlite3.Connection
    listing: dict,
    client: httpx.Client,
    bot_token: str,
    chat_id: str,
    score_value: int | None = None,
    search_name: str | None = None,
) -> bool:
    """Queue one listing's alert and try to send it immediately.

    Returns True when the message went out (or was already delivered).
    """
    payload = format_alert(listing, score_value, search_name=search_name)
    store.queue_alert(conn, listing["listing_id"], TELEGRAM_CHANNEL, payload)
    deliver_pending(conn, client, bot_token, chat_id)
    (status,) = conn.execute(
        "SELECT status FROM alerts WHERE listing_id = ? AND channel = ?",
        (listing["listing_id"], TELEGRAM_CHANNEL),
    ).fetchone()
    return status == "sent"


def dumps(payload: dict) -> str:
    """Stable JSON for payloads stored in the alerts table."""
    return json.dumps(payload, sort_keys=True)
