# mycraigslist

Personal Craigslist used-car deal watcher. Polls one Craigslist search on a polite schedule, filters listings by your price and mileage thresholds, and pushes matches to Telegram. All data lands in a local SQLite file you can explore freely.

**Personal use only.** Scraping violates Craigslist's ToS — never host this publicly or redistribute its data.

## Setup (5 minutes)

1. `python3 -m venv .venv && .venv/bin/pip install -e ".[dev]"`
2. `cp settings.example.toml settings.toml`
3. Get a bot token from [@BotFather](https://t.me/BotFather), message your bot once, and put the token plus your chat id (via [@userinfobot](https://t.me/userinfobot)) into `settings.toml`
4. Paste a Craigslist search URL from one of your saved searches into `settings.toml`
5. Run: `.venv/bin/python -m mcraigs`

Alerts land in Telegram; data lands in `data/cars.db`.

## Exploring your data

```sh
.venv/bin/pip install datasette
.venv/bin/datasette data/cars.db   # binds localhost only
```

Or plain SQL: `sqlite3 data/cars.db`.
