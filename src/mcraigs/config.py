"""Load and validate settings.toml. One file, all knobs (ADR-001 guidance)."""

from __future__ import annotations

import os
import re
import tomllib
from dataclasses import dataclass
from pathlib import Path

DEFAULT_SETTINGS_PATH = "settings.toml"
PLACEHOLDER_TOKEN = "123456:ABC..."


class ConfigError(Exception):
    """Raised when settings.toml is missing or invalid."""


@dataclass(frozen=True)
class ScoringConfig:
    """Keyword weights and gates for the deal score (ADR-002)."""

    instant_score_threshold: int = 75
    up_weight: int = 8
    down_weight: int = 15
    scam_floor: int = 40
    mile_bonus_max: int = 15
    keyword_up: tuple[str, ...] = (
        "clean title",
        "service records",
        "new tires",
        "one owner",
        "well maintained",
        "garage kept",
    )
    keyword_down: tuple[str, ...] = (
        "salvage",
        "parts",
        "mechanic",
        "needs work",
        "check engine",
        "not running",
        "no run",
        "as-is",
        "as is",
        "rough",
    )


@dataclass(frozen=True)
class SearchConfig:
    """One targeted watch: its own URL and its own budget (US-006)."""

    name: str
    url: str
    max_price: int
    max_miles: int


MAX_SEARCHES = 5  # politeness cap: ~64 list fetches/day each at default cadence
_SEARCH_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")


@dataclass(frozen=True)
class Settings:
    max_price: int
    max_miles: int
    search_url: str
    interval_minutes: int
    jitter_seconds: int
    bot_token: str
    chat_id: str
    data_dir: Path
    scoring: ScoringConfig = ScoringConfig()
    digest_hour: int = 9
    digest_max_items: int = 10
    quiet_start: int = 23
    quiet_end: int = 7
    peak_start: int = 16
    peak_end: int = 22
    offpeak_interval_minutes: int = 30
    _searches: tuple[SearchConfig, ...] | None = None

    @property
    def searches(self) -> tuple[SearchConfig, ...]:
        """The watches to poll; legacy single-URL settings become one `main`."""
        if self._searches is None:
            return (
                SearchConfig(
                    name="main",
                    url=self.search_url,
                    max_price=self.max_price,
                    max_miles=self.max_miles,
                ),
            )
        return self._searches

    @property
    def db_path(self) -> Path:
        return self.data_dir / "cars.db"


def _parse_searches(
    raw_searches: list,
    fallback_price: int,
    fallback_miles: int,
) -> tuple[SearchConfig, ...] | None:
    """Parse the optional [[searches]] array (US-006, ADR-006).

    Per-search budgets fall back to the global [budget]. An absent array
    returns None, meaning legacy: Settings synthesizes a single `main`
    search from [craigslist].search_url + [budget], so old settings files
    keep working unchanged.
    """
    if not raw_searches:
        return None
    if len(raw_searches) > MAX_SEARCHES:
        raise ConfigError(
            f"{len(raw_searches)} searches exceeds the politeness cap of"
            f" {MAX_SEARCHES} (each search adds ~64 list fetches/day)"
        )
    seen: set[str] = set()
    parsed: list[SearchConfig] = []
    for entry in raw_searches:
        try:
            name = str(entry["name"]).strip()
            url = str(entry["url"]).strip()
        except (KeyError, TypeError) as exc:
            raise ConfigError(
                f"every [[searches]] entry needs name and url: {exc}"
            ) from exc
        if not _SEARCH_NAME_RE.match(name):
            raise ConfigError(
                f"search name {name!r} must be a lowercase slug"
                " (letters, digits, dashes)"
            )
        if name in seen:
            raise ConfigError(f"duplicate search name: {name}")
        seen.add(name)
        if not url.startswith(("http://", "https://")):
            raise ConfigError(f"searches.{name}.url must be an absolute URL")
        max_price = int(entry.get("max_price", fallback_price))
        max_miles = int(entry.get("max_miles", fallback_miles))
        if max_price <= 0 or max_miles <= 0:
            raise ConfigError(f"searches.{name} budgets must be positive numbers")
        parsed.append(
            SearchConfig(
                name=name, url=url, max_price=max_price, max_miles=max_miles
            )
        )
    return tuple(parsed)


def load_settings(path: str | os.PathLike[str] | None = None) -> Settings:
    """Read settings.toml and validate the fields US-001 depends on.

    US-002 sections (scoring, digest, quiet_hours) are ignored for now.
    """
    settings_path = Path(path or os.environ.get("MCRAIGS_SETTINGS", DEFAULT_SETTINGS_PATH))
    if not settings_path.exists():
        raise ConfigError(
            f"settings file not found: {settings_path} "
            "(copy settings.example.toml to settings.toml and fill it in)"
        )
    with settings_path.open("rb") as fh:
        raw = tomllib.load(fh)

    try:
        budget = raw["budget"]
        craigslist = raw["craigslist"]
        polling = raw["polling"]
        telegram = raw["telegram"]
        server = raw.get("server", {})
        scoring_raw = raw.get("scoring", {})
        digest = raw.get("digest", {})
        quiet = raw.get("quiet_hours", {})
        scoring = ScoringConfig(
            instant_score_threshold=int(scoring_raw.get("instant_score_threshold", 75)),
            up_weight=int(scoring_raw.get("up_weight", 8)),
            down_weight=int(scoring_raw.get("down_weight", 15)),
            scam_floor=int(scoring_raw.get("scam_floor", 40)),
            mile_bonus_max=int(scoring_raw.get("mile_bonus_max", 15)),
            keyword_up=tuple(
                str(w).lower() for w in scoring_raw.get("keyword_up", ScoringConfig().keyword_up)
            ),
            keyword_down=tuple(
                str(w).lower()
                for w in scoring_raw.get("keyword_down", ScoringConfig().keyword_down)
            ),
        )
        max_price = int(budget["max_price"])
        max_miles = int(budget["max_miles"])
        settings = Settings(
            max_price=max_price,
            max_miles=max_miles,
            search_url=str(craigslist["search_url"]).strip(),
            interval_minutes=int(polling["interval_minutes"]),
            jitter_seconds=int(polling.get("jitter_seconds", 90)),
            bot_token=str(telegram["bot_token"]).strip(),
            chat_id=str(telegram["chat_id"]).strip(),
            data_dir=Path(str(server.get("data_dir", "data"))),
            scoring=scoring,
            digest_hour=int(digest.get("hour", 9)),
            digest_max_items=int(digest.get("max_items", 10)),
            quiet_start=int(quiet.get("start", 23)),
            quiet_end=int(quiet.get("end", 7)),
            peak_start=int(polling.get("peak_start", 16)),
            peak_end=int(polling.get("peak_end", 22)),
            offpeak_interval_minutes=int(polling.get("offpeak_interval_minutes", 30)),
            _searches=_parse_searches(
                raw.get("searches", []), max_price, max_miles
            ),
        )
    except KeyError as exc:
        raise ConfigError(f"missing settings key: {exc}") from exc

    if settings.max_price <= 0:
        raise ConfigError("budget.max_price must be a positive number")
    if settings.max_miles <= 0:
        raise ConfigError("budget.max_miles must be a positive number")
    if not settings.search_url.startswith(("http://", "https://")):
        raise ConfigError("craigslist.search_url must be an absolute URL")
    if settings.interval_minutes < 1:
        raise ConfigError("polling.interval_minutes must be at least 1")
    if not settings.bot_token or settings.bot_token == PLACEHOLDER_TOKEN:
        raise ConfigError("telegram.bot_token is not set - get one from @BotFather")
    if not settings.chat_id.isdigit():
        raise ConfigError("telegram.chat_id must be your numeric chat id")
    return settings
