# mycraigslist

[![CI](https://github.com/Hectormalvarez/mycraigslist/actions/workflows/ci.yml/badge.svg)](https://github.com/Hectormalvarez/mycraigslist/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue.svg)](pyproject.toml)

Personal Craigslist used-car deal watcher, run entirely from Telegram. Paste a
Craigslist search URL into the chat to create a watch; every watch polls on a
polite staggered schedule, filters by its own price/mileage budget, and sends
photo-first deal cards with one-thumb triage. All data lands in a local SQLite
file you can explore freely.

**Personal use only.** Scraping violates Craigslist's ToS — never host this publicly or redistribute its data.

## Setup (5 minutes)

1. `python3 -m venv .venv && .venv/bin/pip install -e ".[dev]"`
2. `cp settings.example.toml settings.toml`
3. Get a bot token from [@BotFather](https://t.me/BotFather), message your bot
   once, and put the token plus your chat id (via [@userinfobot](https://t.me/userinfobot))
   into `settings.toml`
4. Run: `.venv/bin/python -m mcraigs` - or the `mcraigs` script the editable
   install drops in `.venv/bin/`

The bot announces itself in your chat. Paste any Craigslist **search** URL
(not a listing URL) — a setup card appears with budget-preset buttons; tap
**Start Watching** and the newest three matches arrive within a minute. No
search configuration lives in any file.

## Using it

- **Add a search** — tap `+ Add search`, pick a kind (`🚗 Cars`,
  `🪑 Furniture`, `🆕 Anything for sale`), then type the words.
  The bot builds the search itself: city, zip and radius come from your newest
  watch, so no category codes and no URL. Pasting a URL still works and
  infers the kind from it (cap: 12). Named watches get suggested names;
  budgets are buttons, not syntax. Hardcoded budget params in the URL are
  stripped; your query and filters stay. The card's `🔎 Keywords` button edits
  the search's words in place — zip, radius and every other filter survive, and
  each version lands in `watch_history`. `👤 Owner / 🏪 Dealer / 👥 Anyone`
  filters who is listing, also in place - where the category has both halves.
- **Other things than cars** — a watch knows what kind of thing it is watching,
  so the same bot runs a furniture search: no mileage cap to set, no years or
  makes page, `condition` and `size` on the item page, price bands cut to suit
  the category (a $500 furniture budget bands by $100, not $2,000). Adding the
  next category is one entry in `flows.py` (ADR-016).
- **One message** — the bot keeps a single card alive and edits it in place, so
  the chat never fills with stale keyboards. `/home` (or `/start`) is the
  dashboard: pool size, cars added today, shortlisted, poll age, one line per
  search, and every way in. Dashboards carry `as of 23:09` and a `🔄 Refresh`,
  because the counts are a snapshot. Every card carries `🏠 Home`.
- **Alert cards** — photo, price, miles, `📉` drop badge, watch label; buttons:
  Open · Shortlist · Hide. A burst of new cars arrives as **one** card listing
  them, with a button per car. The photo is the listing's own `og:image`, which
  lives on the detail page and nowhere else: a car the bot has not read yet is
  text-first, and gains its photo the first time it is opened. Some posts block
  hotlinking, and a refused photo falls back to the text card.
- **`/watches`** — live dashboard: per-search budgets, `seen` / `in budget` /
  `active` counts, a `📊 Market` button, Pause / Edit Limits / Drop.
- **`/market`** — one search's pool right now: price bands, model years, makes,
  days listed, and cars priced 10-35% under their comparables. With several
  watches it opens a chooser; every page names the search it covers (its own
  budget, its own listings) and shows what it excluded. Tap a **price band** to
  see the cars behind it — eight per screen, newest first — then tap a **car** to
  read everything stored about it (miles, title status, body/transmission/
  drivetrain, days listed) with Open, Shortlist and Hide, and Back returning to
  the exact screen you left. The first time you open a car that has never been
  read, its detail page is fetched once (posted date, odometer, title status,
  attributes, photo) — after that it is instant and offline.
- **`/shortlist`** — your saved cars. A car that leaves Craigslist keeps its
  row and gains `❌ no longer listed (date)`: the post's own URL is fetched to
  confirm it answers 404 before anything is marked, so a keyword edit can never
  condemn a saved car. One alert per car, never a false one.
- **Price drops** — a seller cut that stays inside a watch's budget pages you
  once per distinct price, with the drop badge.

## Politeness (why this isn't abusive)

Each watch fetches its list page on its own jittered timer — **15m ± 2m between
07:00 and 21:00 local, 60m ± 2m for the other ten hours** (staggered at
creation, so five watches never burst together). The split follows the posting
clock: 80% of the cars in the live store were posted 09:00–21:00 Central, and
02:00–05:00 is empty — and alerts are held overnight anyway (`[quiet_hours]`
23–07), so a car found at 03:00 is not announced until morning regardless.
That is ~66 list requests per watch per day. Each cycle adds at most 10 detail
fetches — only for priced candidates inside the watch budget and above
`limits.min_price`. Requests back off on rate limits. A watch that suddenly
returns 0 results pages you a one-time canary.

**The cadence is shared, not multiplied.** Two searches keep 15 minutes; every
search after that stretches all of them — three poll every 22m, four every 30m,
five every 38m, twelve every 90m — so the total stays at one list request every
few minutes. Night stops stretching at three hours. Past 30 minutes the
dashboard says why (`⏱ 6 searches · each waits ~45m`), and the cap is 12.

**Every pool says how much it can see.** Craigslist serves one page of ~360
results per search and ignores `s=`, so a full page means the market is bigger
than the pool: those pages carry `window: 356 rows is Craigslist's cap`. "Free"
listings (`$0`) are kept and priced honestly, and undated listings are never
folded into an age bucket they did not come from.

## Exploring your data

```sh
.venv/bin/pip install datasette
.venv/bin/datasette data/cars.db   # binds localhost only
```

Or plain SQL: `sqlite3 data/cars.db`. Useful tables: `listings` (canonical
cars + triage status), `listing_snapshots` (price history), `watches`,
`watch_hits` (many-to-many), `watch_history` (every version of each search's
query and limits, append-only, with the reason for the change), `poll_health`
(14-day poll history).

Each enriched listing also carries everything its detail page exposed, so the
store is worth more than the alerts: `attrs` (JSON of every structured field -
`auto_miles`, `condition`, `auto_title_status`, `auto_bodytype`, `makemodel`...),
`category` (the watch's Craigslist `cat`, so one database can hold several
categories), `title_status`, `posted_at`/`updated_at`, and `detail_gz` (the
gzipped page, first-write-wins, so a better parser can be re-run on old pages).


## Running in Docker

```sh
docker compose up -d --build   # build, start, auto-restart on crash/reboot
docker compose logs -f         # follow the polls
docker compose down            # stop
```

`settings.toml` and `data/` are bind-mounted, so the image holds no secrets
and no history. Set `TZ` in `docker-compose.yml` to your timezone - quiet
hours run on local time.

## Upgrading from v1

First boot against a v1 database migrates in place: listings, price history,
poster dates and retained detail HTML all survive; the legacy `search_url` and
`[budget]` in `settings.toml` seed one watch named `main` (once, ever) and
claim the existing pool. Delete those sections afterwards — they are inert.

## The repo

```text
src/mcraigs/parser.py    HTML -> rows: search pages, detail pages, attributes. No network.
src/mcraigs/v2/          the running bot
  app.py                 wiring: settings -> store -> bridge -> manager, then run_polling()
  telegram_ui.py         PTB handlers: they marshal, they never render
  cards.py               every card as (text, markup) - pure, so the UI is testable
  market.py              cohort math: bands, segments, standouts, per-page data
  store.py               SQLite schema, WAL, idempotent migrations, every query
  watches.py             watch CRUD and the append-only watch_history trail
  flows.py               what a watch watches: budgets, pages, nouns (ADR-016)
  scraper.py             async fetches, retry semantics, politeness guards
  manager.py             one poll task per watch, alert gating, quiet hours
  live.py                the one-message discipline: edit in place, never stack
  urlseed.py             a pasted URL -> watch material, with budgets stripped
  outbox.py              alerts persist before they send (ADR-008)
  settings.py            settings.toml: secrets only, watches live in the database
tests/                   242 tests and captured fixtures; no network (ADR-001)
docs/decisions/          15 ADRs - superseded in place, never rewritten
docs/stories/            user stories, US-001 onward
docs/audits/             the UX audit behind v2
tasks/                   sprint.md (what shipped), backlog.md (what is parked, and why)
```

`python -m pytest -q` is the whole check suite: no network, no bot token, no
database file. `tasks/sprint.md` records what shipped and when; `docs/decisions/`
records why it is shaped this way.
