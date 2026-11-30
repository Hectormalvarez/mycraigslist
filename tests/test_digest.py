"""T12 acceptance: digest message building, chunking, idempotent sending."""

from datetime import datetime

import httpx

from mcraigs import store
from mcraigs.config import Settings
from mcraigs.digest import build_digest_message, digest_due, send_digest


def make_settings(max_items: int = 10, data_dir: str = "data") -> Settings:
    return Settings(
        max_price=9500,
        max_miles=150000,
        search_url="https://x.test/search",
        interval_minutes=10,
        jitter_seconds=0,
        bot_token="TOK",
        chat_id="123456789",
        data_dir=data_dir,
        digest_max_items=max_items,
    )


def client_counting(posts: list) -> httpx.Client:
    def handler(request: httpx.Request) -> httpx.Response:
        import json

        posts.append(json.loads(request.content)["text"])
        return httpx.Response(200, json={"ok": True})

    return httpx.Client(transport=httpx.MockTransport(handler))


def test_digest_due_semantics() -> None:
    nine_am = datetime(2026, 11, 29, 9, 5)
    assert digest_due(nine_am, 9, None) is True
    assert digest_due(nine_am, 9, nine_am.date()) is False  # already sent today
    eight_am = datetime(2026, 11, 29, 8, 0)
    assert digest_due(eight_am, 9, None) is False  # too early
    late = datetime(2026, 11, 29, 23, 0)
    assert digest_due(late, 9, None) is True  # catches up when the box wakes


def test_build_message_numbers_and_ranks() -> None:
    items = [
        {"payload": "payload-b", "score": 60, "listing_id": "B", "day": "d"},
        {"payload": "payload-a", "score": 40, "listing_id": "A", "day": "d"},
    ]
    text = build_digest_message(items)
    assert "daily digest" in text
    assert text.index("#1 payload-b") < text.index("#2 payload-a")


def test_send_digest_is_idempotent(tmp_path) -> None:
    conn = store.connect(tmp_path / "db")
    store.queue_digest(conn, "A", 40, "payload-a")
    store.queue_digest(conn, "B", 60, "payload-b")
    posts: list = []
    settings = make_settings()

    sent = send_digest(conn, settings, client_counting(posts))
    assert sent == 2
    assert len(posts) == 1
    assert "payload-a" in posts[0] and "payload-b" in posts[0]
    assert store.pending_digest(conn) == []

    assert send_digest(conn, settings, client_counting(posts)) == 0
    assert len(posts) == 1  # restart never re-sends


def test_send_digest_chunks_large_days(tmp_path) -> None:
    conn = store.connect(tmp_path / "db")
    for i in range(25):
        store.queue_digest(conn, f"L{i}", 50 - i, f"payload-{i}")
    posts: list = []
    settings = make_settings(max_items=10)

    sent = send_digest(conn, settings, client_counting(posts))
    assert sent == 25
    assert len(posts) == 3  # 10 + 10 + 5
    assert "#11" in posts[1]  # numbering continues across chunks
    assert store.pending_digest(conn) == []
