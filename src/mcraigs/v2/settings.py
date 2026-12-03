"""v2 settings: infrastructure secrets in TOML, watches in the database (ADR-008).

Kept deliberately tiny. v1's [craigslist]/[budget] keys are read ONLY as the
one-time bootstrap seed for the first watch on an empty database - the file
stops mattering the moment a watch exists.
"""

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
class Settings:
    bot_token: str
    chat_id: str
    data_dir: Path
    min_price: int = 1500  # down-payment bait floor, dropped before detail fetches
    quiet_start: int = 23  # no pushes 23:00 -> 07:00
    quiet_end: int = 7  # matches wait for the morning
    seed_url: str | None = None  # v1 leftovers: bootstrap the first watch only
    seed_max_price: int | None = None
    seed_max_miles: int | None = None

    @property
    def db_path(self) -> Path:
        return self.data_dir / "cars.db"


def load_settings(path: str | os.PathLike[str] | None = None) -> Settings:
    settings_path = Path(path or os.environ.get("MCRAIGS_SETTINGS", DEFAULT_SETTINGS_PATH))
    if not settings_path.exists():
        raise ConfigError(
            f"settings file not found: {settings_path} "
            "(copy settings.example.toml to settings.toml and fill it in)"
        )
    with settings_path.open("rb") as fh:
        raw = tomllib.load(fh)

    telegram = raw.get("telegram", {})
    server = raw.get("server", {})
    limits = raw.get("limits", {})
    quiet = raw.get("quiet_hours", {})
    legacy_url = raw.get("craigslist", {}).get("search_url")
    legacy_budget = raw.get("budget", {})

    bot_token = str(telegram.get("bot_token", "")).strip()
    chat_id = str(telegram.get("chat_id", "")).strip()
    if not bot_token or bot_token == PLACEHOLDER_TOKEN:
        raise ConfigError("telegram.bot_token is not set - get one from @BotFather")
    if not chat_id.isdigit():
        raise ConfigError("telegram.chat_id must be your numeric chat id")

    min_price = int(limits.get("min_price", 1500))
    if min_price < 0:
        raise ConfigError("limits.min_price must be zero or positive")

    seed_url = str(legacy_url).strip() if legacy_url else None
    if seed_url and not seed_url.startswith(("http://", "https://")):
        raise ConfigError("craigslist.search_url must be an absolute URL")

    return Settings(
        bot_token=bot_token,
        chat_id=chat_id,
        data_dir=Path(str(server.get("data_dir", "data"))),
        min_price=min_price,
        quiet_start=int(quiet.get("start", 23)),
        quiet_end=int(quiet.get("end", 7)),
        seed_url=seed_url,
        seed_max_price=int(legacy_budget["max_price"]) if "max_price" in legacy_budget else None,
        seed_max_miles=int(legacy_budget["max_miles"]) if "max_miles" in legacy_budget else None,
    )
