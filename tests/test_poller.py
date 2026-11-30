"""T2 acceptance: fetching works offline via mock transport; backoff is observable."""

import httpx
import pytest

from mcraigs.poller import FetchError, content_hash, fetch, make_client


class FakeClock:
    def __init__(self) -> None:
        self.sleeps: list[float] = []

    def __call__(self, seconds: float) -> None:
        self.sleeps.append(seconds)


def client_with(handler) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_success_returns_html_and_hash() -> None:
    client = client_with(lambda request: httpx.Response(200, text="<html>listings</html>"))
    result = fetch(client, "https://sfbay.craigslist.org/search/cta")
    assert result.status_code == 200
    assert result.html == "<html>listings</html>"
    assert result.sha256 == content_hash("<html>listings</html>")


def test_transient_500_retries_then_succeeds() -> None:
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(500 if calls["n"] < 3 else 200, text="ok")

    clock = FakeClock()
    result = fetch(client_with(handler), "https://x.test/s", sleep=clock)
    assert result.status_code == 200
    assert calls["n"] == 3
    assert len(clock.sleeps) == 2
    assert clock.sleeps[1] > clock.sleeps[0]  # exponential


def test_403_retries_then_gives_up() -> None:
    clock = FakeClock()
    with pytest.raises(FetchError, match="giving up"):
        fetch(
            client_with(lambda request: httpx.Response(403, text="no")),
            "https://x.test/s",
            max_attempts=2,
            sleep=clock,
        )
    assert len(clock.sleeps) == 1


def test_404_does_not_retry() -> None:
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(404, text="gone")

    with pytest.raises(FetchError, match="not retrying"):
        fetch(client_with(handler), "https://x.test/s", sleep=FakeClock())
    assert calls["n"] == 1


def test_hash_distinguishes_changed_pages() -> None:
    assert content_hash("a") != content_hash("b")
    assert content_hash("a") == content_hash("a")
