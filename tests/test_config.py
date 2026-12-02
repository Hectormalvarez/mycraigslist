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


MULTI_SEARCH_TOML = """
[budget]
max_price = 9500
max_miles = 120000
[craigslist]
search_url = "https://sfbay.craigslist.org/search/cta"
[polling]
interval_minutes = 10
[telegram]
bot_token = "123456:TESTTOKEN"
chat_id = "123456789"
[[searches]]
name = "civic"
url = "https://sfbay.craigslist.org/search/cta?query=civic"
max_price = 8000
[[searches]]
name = "tacoma"
url = "https://sfbay.craigslist.org/search/cta?query=tacoma"
max_price = 15000
max_miles = 180000
"""


def write_toml(tmp_path: Path, text: str) -> Path:
    settings_file = tmp_path / "settings.toml"
    settings_file.write_text(text)
    return settings_file


def test_multi_searches_parse_with_own_budgets(tmp_path: Path) -> None:
    settings = load_settings(write_toml(tmp_path, MULTI_SEARCH_TOML))
    assert [s.name for s in settings.searches] == ["civic", "tacoma"]
    assert settings.searches[0].max_price == 8000
    assert settings.searches[0].max_miles == 120000  # fell back to [budget]
    assert settings.searches[1].max_price == 15000
    assert settings.searches[1].max_miles == 180000


def test_legacy_settings_become_single_main_search(tmp_path: Path) -> None:
    settings = load_settings(write_settings(tmp_path))
    assert len(settings.searches) == 1
    only = settings.searches[0]
    assert only.name == "main"
    assert only.url == settings.search_url
    assert only.max_price == settings.max_price


def test_search_count_is_capped_for_politeness(tmp_path: Path) -> None:
    entries = "".join(
        f'[[searches]]\nname = "s{i}"\nurl = "https://x.test/s{i}"\n'
        for i in range(6)
    )
    with pytest.raises(ConfigError, match="politeness cap"):
        load_settings(write_toml(tmp_path, MULTI_SEARCH_TOML.rsplit("[[searches]]", 1)[0] + entries))


def test_bad_or_duplicate_search_names_rejected(tmp_path: Path) -> None:
    bad_name = MULTI_SEARCH_TOML.replace('name = "tacoma"', 'name = "Bad Name!"')
    with pytest.raises(ConfigError, match="lowercase slug"):
        load_settings(write_toml(tmp_path, bad_name))

    duplicate = MULTI_SEARCH_TOML.replace('name = "tacoma"', 'name = "civic"')
    with pytest.raises(ConfigError, match="duplicate search name"):
        load_settings(write_toml(tmp_path, duplicate))


def test_search_urls_must_be_absolute(tmp_path: Path) -> None:
    relative = MULTI_SEARCH_TOML.replace(
        "https://sfbay.craigslist.org/search/cta?query=civic", "not-a-url"
    )
    with pytest.raises(ConfigError, match="absolute URL"):
        load_settings(write_toml(tmp_path, relative))
