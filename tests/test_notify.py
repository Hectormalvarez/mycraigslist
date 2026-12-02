"""T6 acceptance: message format, send errors, retry queue behavior."""

import json

import httpx
import pytest

from mcraigs import notify, store


def make_listing() -> dict:
    return {
        "listing_id": "TOK1",
        "title": "2015 Subaru Outback",
        "price": 9800,
        "miles": 142000,
        "location": "oakland / piedmont",
        "url": "https://x.test/view/d/a/TOK1",
    }


def client_with(handler) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))


def telegram_ok(request: httpx.Request) -> httpx.Response:
    body = json.loads(request.content)
    assert body["chat_id"] == 123456789
    assert body["text"]
    return httpx.Response(200, json={"ok": True})


def test_format_alert_carries_everything() -> None:
    text = notify.format_alert(make_listing())
    assert "2015 Subaru Outback" in text
    assert "$9,800" in text
    assert "142,000 mi" in text
    assert "oakland / piedmont" in text
    assert "https://x.test/view/d/a/TOK1" in text


def test_format_alert_labels_the_search_when_given() -> None:
    labeled = notify.format_alert(make_listing(), search_name="tacoma")
    assert "[tacoma]" in labeled
    assert "2015 Subaru Outback" in labeled  # title still intact after label

    unlabeled = notify.format_alert(make_listing())
    assert "[" not in unlabeled  # legacy callers stay label-free


def test_format_alert_handles_unknown_miles() -> None:
    listing = make_listing() | {"miles": None}
    assert "mileage n/a" in notify.format_alert(listing)


def test_format_alert_includes_seller_type() -> None:
    listing = make_listing() | {"seller_type": "owner"}
    assert "owner" in notify.format_alert(listing)


def test_format_alert_carries_score_when_given() -> None:
    plain = notify.format_alert(make_listing())
    assert "score" not in plain
    scored = notify.format_alert(make_listing(), score_value=82)
    assert "score 82/100" in scored


def test_send_message_raises_on_refusal() -> None:
    client = client_with(
        lambda request: httpx.Response(200, json={"ok": False, "description": "bad token"})
    )
    with pytest.raises(notify.SendMessageError, match="bad token"):
        notify.send_message(client, "TOK", "123", "hi")


def test_send_message_raises_on_http_error() -> None:
    client = client_with(lambda request: httpx.Response(502, text="bad gateway"))
    with pytest.raises(notify.SendMessageError, match="502"):
        notify.send_message(client, "TOK", "123", "hi")


def test_deliver_pending_sends_and_marks_sent(tmp_path) -> None:
    conn = store.connect(tmp_path / "cars.db")
    store.queue_alert(conn, "A", "telegram", "payload-a")
    client = client_with(telegram_ok)
    assert notify.deliver_pending(conn, client, "TOK", "123456789") == 1
    assert store.pending_alerts(conn) == []
    (status,) = conn.execute("SELECT status FROM alerts").fetchone()
    assert status == "sent"


def test_failed_send_stays_pending_with_attempts(tmp_path) -> None:
    conn = store.connect(tmp_path / "cars.db")
    store.queue_alert(conn, "A", "telegram", "payload-a")
    client = client_with(lambda request: httpx.Response(500, text="down"))
    assert notify.deliver_pending(conn, client, "TOK", "123456789") == 0
    (attempts,) = conn.execute("SELECT attempts FROM alerts").fetchone()
    assert attempts == 1
    assert len(store.pending_alerts(conn)) == 1

    # outage over: the pending alert still goes out (acceptance 5)
    client_ok = client_with(telegram_ok)
    assert notify.deliver_pending(conn, client_ok, "TOK", "123456789") == 1


def test_gave_up_alerts_are_skipped_not_hammered(tmp_path) -> None:
    conn = store.connect(tmp_path / "cars.db")
    store.queue_alert(conn, "A", "telegram", "payload-a")
    for _ in range(10):
        store.bump_alert_attempt(conn, "A", "telegram")
    calls = {"n": 0}

    def counting_ok(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return telegram_ok(request)

    sent = notify.deliver_pending(conn, client_with(counting_ok), "TOK", "123")
    assert sent == 0
    assert calls["n"] == 0


def test_connection_level_failure_counts_as_failed_send(tmp_path) -> None:
    """Code-review blocker regression: ConnectError must not crash the caller."""
    conn = store.connect(tmp_path / "cars.db")
    store.queue_alert(conn, "A", "telegram", "payload-a")

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("network down mid-outage")

    assert notify.deliver_pending(conn, client_with(handler), "TOK", "123") == 0
    (attempts,) = conn.execute("SELECT attempts FROM alerts").fetchone()
    assert attempts == 1  # counted, queued, and the loop is still alive
    assert len(store.pending_alerts(conn)) == 1


def test_exhausted_alert_fires_one_meta_notice(tmp_path) -> None:
    conn = store.connect(tmp_path / "cars.db")
    store.queue_alert(conn, "A", "telegram", "payload-a")

    failing = client_with(lambda request: httpx.Response(500, text="down"))
    for _ in range(10):
        notify.deliver_pending(conn, failing, "TOK", "123456789")

    meta = conn.execute(
        "SELECT listing_id, payload FROM alerts WHERE listing_id LIKE 'meta:%'"
    ).fetchall()
    assert len(meta) == 1  # exactly one notice, queued during the outage
    assert "stopped retrying" in meta[0]["payload"]

    # when the network returns, the notice itself gets delivered
    posts: list = []

    def ok_handler(request: httpx.Request) -> httpx.Response:
        import json

        posts.append(json.loads(request.content)["text"])
        return httpx.Response(200, json={"ok": True})

    notify.deliver_pending(conn, client_with(ok_handler), "TOK", "123456789")
    assert len(posts) == 1
    assert "stopped retrying" in posts[0]

    # and never meta about meta: delivering the notice again queues nothing
    failing2 = client_with(lambda request: httpx.Response(500, text="down"))
    for _ in range(10):
        notify.deliver_pending(conn, failing2, "TOK", "123456789")
    meta_again = conn.execute(
        "SELECT COUNT(*) FROM alerts WHERE listing_id LIKE 'meta:%'"
    ).fetchone()[0]
    assert meta_again == 1


def test_queue_and_deliver_roundtrip(tmp_path) -> None:
    conn = store.connect(tmp_path / "cars.db")
    calls = {"n": 0}

    def counting_ok(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return telegram_ok(request)

    client = client_with(counting_ok)
    assert notify.queue_and_deliver(conn, make_listing(), client, "TOK", "123456789")
    assert calls["n"] == 1
    # a second attempt sends nothing more: the alert is already delivered (AC 2)
    assert notify.queue_and_deliver(conn, make_listing(), client, "TOK", "123456789")
    assert calls["n"] == 1


def test_fetch_updates_parses_messages_and_advances_offset() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.params["timeout"] == "0"
        assert request.url.params["offset"] == "0"
        return httpx.Response(
            200,
            json={
                "ok": True,
                "result": [
                    {
                        "update_id": 41,
                        "message": {"chat": {"id": 123456789}, "text": "/stats"},
                    },
                    {
                        "update_id": 42,
                        "message": {"chat": {"id": 123456789}, "text": "/stale"},
                    },
                ],
            },
        )

    updates, next_offset = notify.fetch_updates(client_with(handler), "TOK")
    assert [(u.update_id, u.chat_id, u.text) for u in updates] == [
        (41, 123456789, "/stats"),
        (42, 123456789, "/stale"),
    ]
    assert next_offset == 43


def test_fetch_updates_empty_result_keeps_offset() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"ok": True, "result": []})

    updates, next_offset = notify.fetch_updates(client_with(handler), "TOK", offset=7)
    assert updates == []
    assert next_offset == 7


def test_fetch_updates_skips_non_message_updates_but_advances() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"ok": True, "result": [{"update_id": 50}]})

    updates, next_offset = notify.fetch_updates(client_with(handler), "TOK")
    assert updates == []
    assert next_offset == 51


def test_fetch_updates_raises_on_http_error() -> None:
    client = client_with(lambda request: httpx.Response(502, text="bad gateway"))
    with pytest.raises(notify.SendMessageError, match="502"):
        notify.fetch_updates(client, "TOK")
