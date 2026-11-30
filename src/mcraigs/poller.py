"""Fetch Craigslist pages politely: retries, backoff, content hashing (ADR-001)."""

from __future__ import annotations

import hashlib
import random
import time
from collections.abc import Callable
from dataclasses import dataclass

import httpx

BROWSER_UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

PERMANENT_ERRORS = (404, 410)


class FetchError(Exception):
    """Raised when a page cannot be fetched after retries or is permanently gone."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status  # set for permanent failures (404/410), else None


@dataclass(frozen=True)
class FetchResult:
    url: str
    status_code: int
    html: str
    sha256: str
    elapsed_ms: int


def content_hash(text: str) -> str:
    """Stable hash of a page body, used to skip unchanged pages."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def make_client() -> httpx.Client:
    """Client with the polite-by-default settings: browser UA, sane timeout."""
    return httpx.Client(
        headers={"User-Agent": BROWSER_UA},
        timeout=httpx.Timeout(30.0),
        follow_redirects=True,
    )


def fetch(
    client: httpx.Client,
    url: str,
    *,
    max_attempts: int = 3,
    base_delay: float = 2.0,
    sleep: Callable[[float], None] = time.sleep,
    rng: random.Random | None = None,
) -> FetchResult:
    """Fetch a URL, retrying transient failures with exponential backoff.

    403/429/5xx and network errors retry up to max_attempts. 404/410 raise
    immediately: a gone search URL is permanent, not transient.
    """
    rng = rng or random.Random()
    started = time.monotonic()
    last_error: Exception | None = None

    for attempt in range(max_attempts):
        if attempt:
            delay = base_delay * (2 ** (attempt - 1)) + rng.uniform(0, 1)
            sleep(delay)
        try:
            response = client.get(url)
        except httpx.HTTPError as exc:  # network errors are transient
            last_error = exc
            continue

        if response.status_code in PERMANENT_ERRORS:
            raise FetchError(
                f"{response.status_code} for {url} - not retrying",
                status=response.status_code,
            )
        if response.status_code in (403, 429) or response.status_code >= 500:
            last_error = FetchError(f"{response.status_code} for {url}")
            continue
        return FetchResult(
            url=url,
            status_code=response.status_code,
            html=response.text,
            sha256=content_hash(response.text),
            elapsed_ms=int((time.monotonic() - started) * 1000),
        )

    raise FetchError(f"giving up on {url} after {max_attempts} attempts: {last_error}")
