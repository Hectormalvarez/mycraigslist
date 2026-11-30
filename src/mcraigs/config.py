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
class Settings:
    max_price: int
    max_miles: int
    search_url: str
    interval_minutes: int
    jitter_seconds: int
    bot_token: str
    chat_id: str
    data_dir: Path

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
        settings = Settings(
            max_price=int(budget["max_price"]),
            max_miles=int(budget["max_miles"]),
            search_url=str(craigslist["search_url"]).strip(),
            interval_minutes=int(polling["interval_minutes"]),
            jitter_seconds=int(polling.get("jitter_seconds", 90)),
            bot_token=str(telegram["bot_token"]).strip(),
            chat_id=str(telegram["chat_id"]).strip(),
            data_dir=Path(str(server.get("data_dir", "data"))),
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
