"""Threshold filtering: your price + miles rules of thumb. Pure functions."""

from __future__ import annotations

from mcraigs.parser import ListingRow


def passes_price(price: int | None, max_price: int) -> bool:
    """Unpriced listings never pass: a car with no price is not a deal."""
    return price is not None and 0 < price <= max_price


def passes_miles(miles: int | None, max_miles: int) -> bool:
    """Unknown miles pass here; the detail fetch fills them in before alerting."""
    return miles is None or 0 < miles <= max_miles


def passes_thresholds(row: ListingRow, max_price: int, max_miles: int) -> bool:
    """Both thresholds must hold for a listing to become an alert."""
    return passes_price(row.price, max_price) and passes_miles(
        row.miles, max_miles
    )
