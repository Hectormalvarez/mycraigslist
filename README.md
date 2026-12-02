# mycraigslist

Personal Craigslist used-car deal watcher. Polls one Craigslist search on a polite schedule, filters listings by your price and mileage thresholds, and pushes matches to Telegram. All data lands in a local SQLite file you can explore freely.

**Personal use only.** Scraping violates Craigslist's ToS — never host this publicly or redistribute its data.

## Setup (5 minutes)

1. `python3 -m venv .venv && .venv/bin/pip install -e ".[dev]"`
2. `cp settings.example.toml settings.toml`
3. Get a bot token from [@BotFather](https://t.me/BotFather), message your bot once, and put the token plus your chat id (via [@userinfobot](https://t.me/userinfobot)) into `settings.toml`
4. Paste a Craigslist search URL from one of your saved searches into `settings.toml` — keep it narrow (subarea + `max_auto_miles` in the URL); Craigslist enforces those server-side, which keeps your request footprint small
5. Run: `.venv/bin/python -m mcraigs`

Alerts land in Telegram; data lands in `data/cars.db`.

> Tip: launch with `nohup .venv/bin/python -m mcraigs >> watcher.log 2>&1 &` —
> the double `>>` appends across restarts instead of wiping the log.

## Politeness (why this isn't abusive)

One list-page fetch per interval (default ~10 min) per search, plus one detail fetch per *new* listing that passes your price filter — the same listings you would open manually while checking your saved search. Requests carry jitter and back off on rate limits. Multiple searches multiply the list-fetch line linearly; the config caps them at 5 to keep the total budget honest.

## Exploring your data

```sh
.venv/bin/pip install datasette
.venv/bin/datasette data/cars.db   # binds localhost only
```

Or plain SQL: `sqlite3 data/cars.db`.

## Running in Docker

```sh
docker compose up -d --build   # build, start, auto-restart on crash/reboot
docker compose logs -f         # follow the polls
docker compose down            # stop
```

`settings.toml` and `data/` are bind-mounted, so the image holds no secrets
and no history. Set `TZ` in `docker-compose.yml` to your timezone - peak
and quiet hours run on local time.
