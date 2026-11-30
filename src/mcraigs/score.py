"""Deal score (ADR-002): era percentile base + text signals + scam floor.

Pure functions. The score is 0-100; None means the pool is too small to
percentile and the caller falls back to threshold-only behavior (US-002 AC5).
"""

from __future__ import annotations

import re

from mcraigs.config import ScoringConfig
from mcraigs.pool import PoolStats, era_label

_PHONE_RE = re.compile(r"\b\d{3}[-. ]\d{3}[-. ]\d{4}\b")
_MAX_KEYWORD_MATCHES = 3  # stacking caps: three matches move the score no further
_TOO_CHEAP_FRACTION = 0.4  # below 40% of era median = scam bait territory


def score(listing: dict, pool: PoolStats, cfg: ScoringConfig) -> int | None:
    """Score one listing against the pool. None when the pool is unreliable.

    Scam tells (phone number in the title, too-cheap-for-era price) cap the
    result at cfg.scam_floor so they can never cross an instant-push threshold.
    """
    if not pool.reliable:
        return None
    price = listing.get("price")
    if price is None:
        return None
    title = (listing.get("title") or "").lower()
    year = listing.get("year")

    base = _percentile_base(price, year, pool)
    up = _keyword_bonus(title, cfg.keyword_up) * cfg.up_weight
    down = _keyword_bonus(title, cfg.keyword_down) * cfg.down_weight
    miles_adj = _mile_adjustment(listing, pool, cfg)

    total = max(0, min(100, base + up - down + miles_adj))

    if _PHONE_RE.search(title):
        total = min(total, cfg.scam_floor)
    era = era_label(year) if year is not None else None
    era_median = pool.era_medians.get(era) if era else None
    if era_median and price < _TOO_CHEAP_FRACTION * era_median:
        total = min(total, cfg.scam_floor)
    return total


def _percentile_base(price: int, year: int | None, pool: PoolStats) -> int:
    """0-100 from the era price percentile; yearless listings score neutral."""
    if year is None:
        return 50
    era = era_label(year)
    if era is None:
        return 50
    pct = pool.price_percentile(era, price)
    return 50 if pct is None else round(pct * 100)


def _keyword_bonus(title: str, keywords: tuple[str, ...]) -> int:
    matches = sum(1 for kw in keywords if kw in title)
    return min(matches, _MAX_KEYWORD_MATCHES)


def _mile_adjustment(listing: dict, pool: PoolStats, cfg: ScoringConfig) -> int:
    """Cheap-per-mile bumps the score up to +mile_bonus_max; expensive cuts it."""
    miles = listing.get("miles")
    if miles is None or miles <= 0 or not pool.miles_usable:
        return 0
    price = listing.get("price")
    if price is None:
        return 0
    pct = pool.mile_percentile(price / (miles / 1000.0))
    if pct is None:
        return 0
    return round((pct - 0.5) * 2 * cfg.mile_bonus_max)
