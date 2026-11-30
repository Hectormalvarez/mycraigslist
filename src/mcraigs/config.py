"""Load and validate settings.toml. One file, all knobs (ADR-001 guidance)."""

from __future__ import annotations

import os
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

    @property
    def db_path(self) -> Path:
        return self.data_dir / "cars.db"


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
        settings = Settings(
            max_price=int(budget["max_price"]),
            max_miles=int(budget["max_miles"]),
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
