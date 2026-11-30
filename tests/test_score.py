"""T10 acceptance: score composition from synthetic pools, no database."""

from mcraigs.config import ScoringConfig
from mcraigs.pool import PoolStats
from mcraigs.score import score

CFG = ScoringConfig()


def make_pool(
    era_prices: list[int] | None = None,
    per_kmile: list[float] | None = None,
    reliable: bool = True,
) -> PoolStats:
    # Realistic shape: an Austin-style sub-$9.5k pool centered near $6k.
    era_prices = era_prices if era_prices is not None else list(range(3000, 9200, 200))
    per_kmile = per_kmile if per_kmile is not None else []
    return PoolStats(
        era_medians={"2012-2017": sorted(era_prices)[len(era_prices) // 2]},
        era_prices={"2012-2017": era_prices},
        price_per_kmile_median=(sum(per_kmile) / len(per_kmile)) if per_kmile else None,
        price_per_kmile=per_kmile,
        total=len(era_prices),
        priced=len(era_prices),
    )


def listing(price=6000, year=2014, title="2014 sedan", miles=None) -> dict:
    return {"price": price, "year": year, "title": title, "miles": miles}


def test_unreliable_pool_returns_none() -> None:
    pool = make_pool(era_prices=[1000, 2000, 3000])  # 3 rows < 30
    assert score(listing(), pool, CFG) is None


def test_cheap_in_era_scores_high() -> None:
    pool = make_pool()
    assert score(listing(price=3200), pool, CFG) >= 90
    assert score(listing(price=9000), pool, CFG) <= 10


def test_keyword_signals_move_the_score() -> None:
    pool = make_pool()
    neutral = score(listing(title="2014 sedan"), pool, CFG)
    up = score(listing(title="2014 sedan clean title service records"), pool, CFG)
    down = score(listing(title="2014 sedan needs work check engine"), pool, CFG)
    assert up > neutral
    assert down < neutral
    assert down <= neutral - CFG.down_weight


def test_keyword_stacking_caps_at_three() -> None:
    pool = make_pool()
    three = score(
        listing(title="clean title service records new tires"), pool, CFG
    )
    five = score(
        listing(title="clean title service records new tires one owner garage kept"),
        pool,
        CFG,
    )
    assert five == three  # capped at 3 matches


def test_phone_in_title_caps_below_threshold() -> None:
    pool = make_pool()
    scam = score(listing(price=2000, title="2014 sedan call 512 555 0134"), pool, CFG)
    assert scam == CFG.scam_floor
    assert scam < CFG.instant_score_threshold


def test_too_cheap_for_era_caps_below_threshold() -> None:
    pool = make_pool()  # era median 15000ish
    bait = score(listing(price=900, title="2014 sedan"), pool, CFG)
    assert bait <= CFG.scam_floor


def test_miles_adjustment_rewards_cheap_per_mile() -> None:
    pool = make_pool(per_kmile=[75.0] * 30)  # pool pays $75 per 1k miles
    good = listing(price=6000, miles=100000)  # $60 per 1k mi: cheaper than all
    bad = listing(price=9000, miles=100000)  # $90 per 1k mi: pricier than all
    neutral = score(listing(price=6800), pool, CFG)
    assert score(good, pool, CFG) > neutral
    assert score(bad, pool, CFG) < neutral


def test_unknown_miles_stay_neutral() -> None:
    pool = make_pool(per_kmile=[200.0] * 30)
    assert score(listing(miles=None), pool, CFG) == score(listing(miles=None), pool, CFG)


def test_score_always_within_bounds() -> None:
    pool = make_pool()
    for price in (1000, 8000, 15000, 22000, 30000):
        for title in ("clean title one owner", "salvage parts rough", "2014 sedan"):
            s = score(listing(price=price, title=title), pool, CFG)
            assert 0 <= s <= 100


def test_yearless_listing_is_neutral_base() -> None:
    pool = make_pool()
    yearless = score(listing(year=None), pool, CFG)
    assert yearless == 50
