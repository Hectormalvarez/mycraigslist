"""Pool statistics for scoring: era-band medians and price-per-mile samples.

Pure statistics over the stored inventory (ADR-002). Recomputed per poll;
cheap by design - the whole pool is a few hundred rows.
"""

from __future__ import annotations

import statistics
import sqlite3
from dataclasses import dataclass

ERA_BANDS: tuple[tuple[int, int], ...] = (
    (1948, 1990),
    (1990, 2005),
    (2005, 2012),
    (2012, 2018),
    (2018, 2027),
)

MIN_POOL_FOR_PERCENTILES = 30
MIN_MILE_SAMPLES = 8  # below this, the $/mile component stays neutral


def era_label(year: int) -> str | None:
    """'2005-2011' style band label, or None when outside every band."""
    for lo, hi in ERA_BANDS:
        if lo <= year < hi:
            return f"{lo}-{hi - 1}"
    return None


@dataclass(frozen=True)
class PoolStats:
    era_medians: dict[str, float]
    era_prices: dict[str, list[int]]
    price_per_kmile_median: float | None
    price_per_kmile: list[float]
    total: int
    priced: int

    @property
    def reliable(self) -> bool:
        """Below this, percentiles are noise: fall back to thresholds only."""
        return self.priced >= MIN_POOL_FOR_PERCENTILES

    @property
    def miles_usable(self) -> bool:
        return len(self.price_per_kmile) >= MIN_MILE_SAMPLES

    def price_percentile(self, era: str, price: int) -> float | None:
        """Fraction of same-era prices strictly above this one.

        Cheapest of N lands at (N-1)/N, never 1.0; priciest lands at 0.0.
        """
        prices = self.era_prices.get(era)
        if not prices:
            return None
        cheaper = sum(1 for p in prices if p > price)
        return cheaper / len(prices)

    def mile_percentile(self, per_kmile: float) -> float | None:
        """Fraction of known $/kmile samples this one beats: 1.0 = cheapest."""
        if not self.price_per_kmile:
            return None
        cheaper = sum(1 for p in self.price_per_kmile if p > per_kmile)
        return cheaper / len(self.price_per_kmile)


def pool_stats_from_store(conn: sqlite3.Connection) -> PoolStats:
    rows = conn.execute(
        "SELECT price, year, miles FROM listings WHERE price IS NOT NULL"
    ).fetchall()
    era_prices: dict[str, list[int]] = {}
    per_kmile: list[float] = []
    for row in rows:
        price, year, miles = row["price"], row["year"], row["miles"]
        if year is not None:
            label = era_label(year)
            if label:
                era_prices.setdefault(label, []).append(price)
        if miles is not None and miles > 0:
            per_kmile.append(price / (miles / 1000.0))

    medians = {label: statistics.median(v) for label, v in era_prices.items()}
    mile_median = statistics.median(per_kmile) if per_kmile else None
    return PoolStats(
        era_medians=medians,
        era_prices=era_prices,
        price_per_kmile_median=mile_median,
        price_per_kmile=per_kmile,
        total=len(rows),
        priced=len(rows),
    )
