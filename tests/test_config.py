"""T1 acceptance: settings load + validation errors."""

from pathlib import Path

import pytest

from mcraigs.config import ConfigError, load_settings


def write_settings(tmp_path: Path, **overrides: str) -> Path:
    base = {
        "max_price": "9500",
        "max_miles": "120000",
        "search_url": "https://sfbay.craigslist.org/search/cta",
        "interval_minutes": "10",
        "jitter_seconds": "90",
        "bot_token": "123456:TESTTOKEN",
        "chat_id": "123456789",
    }
    base.update(overrides)
    lines = [
        "[budget]",
        f'max_price = {base["max_price"]}',
        f'max_miles = {base["max_miles"]}',
        "[craigslist]",
        f'search_url = "{base["search_url"]}"',
        "[polling]",
        f'interval_minutes = {base["interval_minutes"]}',
        f'jitter_seconds = {base["jitter_seconds"]}',
        "[telegram]",
        f'bot_token = "{base["bot_token"]}"',
        f'chat_id = "{base["chat_id"]}"',
        "[server]",
        'data_dir = "data"',
    ]
    settings_file = tmp_path / "settings.toml"
    settings_file.write_text("\n".join(lines) + "\n")
    return settings_file


def test_loads_valid_settings(tmp_path: Path) -> None:
    settings = load_settings(write_settings(tmp_path))
    assert settings.max_price == 9500
    assert settings.max_miles == 120000
    assert settings.interval_minutes == 10
    assert settings.db_path == Path("data") / "cars.db"


def test_missing_file_is_a_config_error(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="not found"):
        load_settings(tmp_path / "nope.toml")


@pytest.mark.parametrize(
    "field, value, match",
    [
        ("max_price", "0", "max_price"),
        ("max_miles", "-5", "max_miles"),
        ("interval_minutes", "0", "interval_minutes"),
        ("search_url", "not-a-url", "search_url"),
        ("bot_token", "123456:ABC...", "bot_token"),
        ("chat_id", "not-a-number", "chat_id"),
    ],
)
def test_invalid_values_are_rejected(
    tmp_path: Path, field: str, value: str, match: str
) -> None:
    path = write_settings(tmp_path, **{field: value})
    with pytest.raises(ConfigError, match=match):
        load_settings(path)
