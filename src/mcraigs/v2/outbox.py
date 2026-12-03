"""v2 outbox: alert delivery that survives Telegram outages (ADR-008).

Alerts persist first, send second. A failed send keeps its pending status
with a bumped attempt count; exhausting retries queues one meta notice
instead of vanishing. Ported from v1's proven queue with the channel shape.
"""

from __future__ import annotations

import sqlite3

from mcraigs.v2 import store

ALERT_MAX_ATTEMPTS = 10


def queue_alert(
    conn: sqlite3.Connection, listing_id: str, channel: str, payload: str
) -> bool:
    """Queue one alert; False when this listing already alerted on this channel."""
    cursor = conn.execute(
        "INSERT OR IGNORE INTO alerts (listing_id, channel, status, payload)"
        " VALUES (?, ?, 'pending', ?)",
        (listing_id, channel, payload),
    )
    conn.commit()
    return cursor.rowcount == 1


def pending_alerts(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT listing_id, channel, payload, attempts FROM alerts"
        " WHERE status = 'pending' ORDER BY rowid"
    ).fetchall()


def bump_attempt(conn: sqlite3.Connection, listing_id: str, channel: str) -> None:
    conn.execute(
        "UPDATE alerts SET attempts = attempts + 1 WHERE listing_id = ? AND channel = ?",
        (listing_id, channel),
    )
    conn.commit()


def mark_sent(
    conn: sqlite3.Connection, listing_id: str, channel: str, sent_at: str | None = None
) -> None:
    conn.execute(
        "UPDATE alerts SET status = 'sent', sent_at = ?"
        " WHERE listing_id = ? AND channel = ?",
        (sent_at or store.utcnow_iso(), listing_id, channel),
    )
    conn.commit()


def gave_up(conn: sqlite3.Connection, listing_id: str, channel: str) -> bool:
    (attempts,) = conn.execute(
        "SELECT attempts FROM alerts WHERE listing_id = ? AND channel = ?",
        (listing_id, channel),
    ).fetchone()
    return attempts is not None and attempts >= ALERT_MAX_ATTEMPTS


def queue_gave_up_notice(conn: sqlite3.Connection, alert) -> None:  # noqa: ANN001
    """One warning that a listing could not be delivered after N tries."""
    listing_id = alert["listing_id"]
    if listing_id.startswith("meta:"):
        return  # never meta about meta
    queue_alert(
        conn,
        f"meta:gave-up:{listing_id}",
        alert["channel"],
        "\u26a0\ufe0f mcraigslist: a qualifying listing could not be delivered"
        f" after repeated failures and has stopped retrying.\n{alert['payload']}",
    )
