# Sprint 1 — US-001 threshold alerts + US-002 scoring

**Status: SHIPPED (closed out 2026-11-29).** QA: PASS both stories. Code review: APPROVED after blocker fix (`57b4450`).

## Epic: mycraigslist v1

### US-001 — threshold alerts (weekend 1) ✅ shipped
- [x] T1 scaffold + config — ~1h — no deps
- [x] T2 poller (fetch, hash, backoff) — ~1-2h — needs T1
- [x] T3 parser (HTML -> rows) — ~2h — needs T2
- [x] T4 store (SQLite, WAL) — ~1-2h — needs T3
- [x] T5 new-listing detection + thresholds — ~1h — needs T4
- [x] T6 Telegram sender + retry — ~1-2h — needs T5
- [x] T7 runner loop + watchdog — ~1h — needs T6
- [x] T8 verify acceptance criteria — ~1h — needs T7 (live: scored Sonata alert; settings-only change verified; outage recovery unit-proven)

### US-002 — scoring + gate + rhythm (weekend 2) ✅ shipped
- [x] T9 pool stats from store + reliability gating
- [x] T10 tier-1 scorer (ADR-002: percentile base + keywords + scam floor)
- [x] T11 score gate + digest queueing
- [x] T12 daily digest (ranked, chunked, restart-safe)
- [x] T13 adaptive cadence + quiet hours
- [x] T14 verify US-002 criteria — live: seed -> score -> push (82/100 Sonata) verified; digest send at 09:00 + quiet-hours routing CONFIRMED LIVE on usrv-01 (2026-12-01)

## Post-ship fixes (code review gate)
- [x] network-level Telegram failures no longer crash the loop (blocker)
- [x] gave-up alerts fire a one-time queued meta notice instead of vanishing
- [x] Ctrl-C mid-cycle exits cleanly; log-append guidance in README

## Risks

1. HTML drift -> watchdog meta-alert (T7) — armed, silent so far
2. 403s -> backoff + jitter (T2/T7) — no incidents observed
3. flood before T11 -> resolved: score gate live since T11
4. scope creep -> backlog only, never the open sprint

## Backlog pointer

US-003 enters Sprint 2 below; US-004 (proactive watches) and email snapshot stay in `tasks/backlog.md`.

## Sprint 2 — US-003 ask-the-watcher explorer

**Status: BUILT (2026-11-29). QA: PASS 6/6 — live round-trip verified; one advisory (command replies are at-most-once, lost one during a container recreate). Code review: pending.** Story: `docs/stories/US-003.md` (Gate 1 approved). Architecture: ADR-003 (accepted). Suite: 107 tests green.

### Epic: mycraigslist v1

### US-003 — on-demand explorer (weekend 3)
- [x] T15 store: `tg_state` table + offset get/set helpers — ~1h — no deps (`dff6a93`)
- [x] T16 notify: `fetch_updates` short-poll `getUpdates` + owner-chat filter — ~1-2h — no deps (`50a18b3`; non-message updates advance the offset without producing replies)
- [x] T17 explore: `stats_view` + title-derived model grouping (edit-distance ≤ 1) — ~2h — no deps (`aaa474e`)
- [x] T18 explore: `pricecuts_view` + `stale_view` + "not enough data yet" fallback — ~1-2h — needs T17 (`aaa474e`)
- [x] T19 runner: ~30s tick loop, command dispatch, unknown-command reply, offset persistence — ~1-2h — needs T15+T16+T18 (`4fa228c`; `wait_with_ticks` swallows per-tick failures)
- [x] T20 verify AC1–AC6 — ~1h — needs T19 (all six unit-proven; real Telegram round-trip CONFIRMED LIVE on usrv-01, 2026-12-01 — `/stats` answered in owner chat)

## Sprint 2 risks

1. `getUpdates` conflict if the bot token gains a second consumer — the tool stays the token's only user (ADR-003)
2. model mis-clustering — capped at edit distance ≤ 1; grouped spellings printed so bad merges are visible
3. `/stale` counts delisted cars (`removed_at` never populated) — accepted; US-004 closes it
4. tick loop regressing poll cadence/jitter — sleep-slicing gets unit tests; watchdog untouched
5. scope creep — only the three commands this sprint; watches stay in US-004

## Sprint 3 — US-004 true market age

**Status: BUILT (2026-11-29). QA: PASS 5/5 — live-proven: real "Nd on market" ages rendering with seller-updated flags; watched-fallback labels correct; 120 tests green. Backfill draining (41/346 dated, zero rate-limit trips, self-extinguishing).** Story: `docs/stories/US-004.md` (Gate 1 approved). Architecture: ADR-004 + ADR-005 (accepted).

### Epic: mycraigslist v1

### US-004 — true market age (weekend 3, second half)
- [x] T21 parser: `DetailInfo.updated_at` from the optional "updated:" postinginfo line — ~1h — no deps (`0221d8c`; fixture `detail_page_updated.html` added)
- [x] T22 store: idempotent migration (`posted_at`/`updated_at` columns) + allowed-fields — ~1h — no deps (`8d41e36`; rehearsed on a legacy-schema copy in tests)
- [x] T23 runner: detail-read patch carries the dates (write only when present) — ~1h — needs T21+T22 (`4a79042`)
- [x] T24 explore: `/stale` rewrite — on-market/watched labels, 24h liveness split, seller-updated flag — ~1-2h — needs T22 (`3a16437`)
- [x] T25 verify AC1–AC5 — ~1h — needs T23+T24 (unit-proven; live migration verified; 10 real posting dates captured on the first live polls)
- [x] T26 backfill engine: 2 detail re-fetches per cycle for listings missing `posted_at`, oldest first — ~1-2h — scope addendum per ADR-005 (human-approved) (`5a957ad`+`c065082`; live: "recovered 2 posting dates" on first cycle, 14 dated / 332 queued)
- [x] T27 verify backfill drain live — at close: 41/346 dated, 305 left, on pace, zero rate-limit trips; drains by itself (operator script resumable + loop backfill), no further action needed

### Deploy note
The schema applies when the container restarts: `docker compose up -d --build` after T23/T24 land; verify the new columns on the live DB before closing the sprint.

## Sprint 3 risks

1. migration touches the LIVE dockerized DB — idempotent ALTERs, rehearsed on a copy before deploy
2. no saved fixture shows an "updated:" block — extend the fixture with a synthetic one; malformed input must parse as None, never an exception
3. `-0800`-style offsets meet `datetime.fromisoformat` — pin with a test (Python 3.11+ handles them)
4. liveness heuristic can flag a page-2 survivor as "not seen recently" — accepted in ADR-004; wording stays honest
5. scope creep — the structured `makemodel` field stays parked (ADR-004 side note), tempting as it is

## Ops: host migration (2026-11-29)

- the watcher moved from p3571 (WSL2, being shut down) to **usrv-01** (always-on Ubuntu, Docker 29.1.3)
- transferred via bundle (`/tmp/mcraigs-migrate.tgz`, 2.1M: git history + `data/cars.db` + `settings.toml`) → `usrv-01:~/mycraigslist`
- p3571's container is STOPPED (single getUpdates consumer rule — never run both)
- container TZ pinned to `America/Chicago` in compose (usrv-01 host clock is UTC)
- update flow on usrv-01: `docker compose up -d --build` (or re-scp a fresh bundle)
- detail-HTML retention landed just before the move (`ec287d8`): all future detail pages retained on disk

## Sprint 4 — US-006 multiple targeted searches

**Status: BUILT (2026-12-01). QA: PASS — 134 tests green, all six acceptance criteria unit-proven; deploy to usrv-01 pending.** Story: `docs/stories/US-006.md` (Gate 1 approved). Architecture: ADR-006 (accepted).

### Epic: mycraigslist v1

### US-006 — multiple targeted searches
- [x] T28 config: `SearchConfig` + `[[searches]]` parsing, legacy fallback as `main`, politeness cap 5 (`d8e2061`)
- [x] T29 store: `search_name` column (idempotent migration) + first-claim upsert (`e84a59f`)
- [x] T30 runner: poll every search per cycle, per-search hash dedupe + failure isolation, watchdog per search (`9b33e2e`)
- [x] T31 notify: alerts and digest payloads carry the search label (`1bac6ff`)
- [x] T32 explore: `/stats` `/pricecuts` `/stale` accept a search-name filter; command args parsed (`b455223`)
- [ ] T33 — SUPERSEDED by T39 (2026-12-01, owner decision): chat-managed searches (US-007) remove the settings-editing step entirely; the one-time deploy plus the labeled-alert / filtered-`/stats` proof happens once, at US-007's T39

### Deploy note
Legacy settings keep working unchanged (one search named `main`). New searches activate when `settings.toml` gains a `[[searches]]` array and the container restarts: `docker compose up -d --build`.

## Sprint 5 — US-007 chat-managed searches

**Status: SUPERSEDED (2026-12-01 — owner chose path C, the v2 rebuild; see Sprint 6 and ADR-008). T34–T39 die unstarted; their substance lives on inside US-007R.**

### Epic: mycraigslist v1

### US-007 — manage searches from the chat
- [ ] T34 store: `searches` table + `list_searches` / `upsert_search` / `delete_search` / `count_searches` helpers — ~1-2h — no deps
- [ ] T35 store: seed-on-empty from `settings.searches` at startup (bootstrap only; never overwrites a populated table) — ~1h — needs T34
- [ ] T36 runner: per-cycle search load from the store (`run` loop + watchdog consume store rows, not frozen settings) — ~1-2h — needs T34
- [ ] T37 runner: `/searches`, `/addsearch name url [price] [miles]`, `/dropsearch name` — owner-only, config validation reused (slug, URL, positive budgets), cap-5 rejection — ~2h — needs T34+T36
- [ ] T38 explore+runner: unknown search name in a filtered command replies "no search named X - try /searches" — ~1h — needs T37
- [ ] T39 verify AC1–AC6 live on usrv-01 — ~1h — needs T38 (add a watch by message, see it poll next cycle, drop it, confirm attribution survives; also closes US-006's superseded T33: labeled alerts + filtered `/stats` proven on the live box in the same pass)

### Sprint 5 risks

_Superseded 2026-12-01 — kept for the record; see Sprint 6._

## Sprint 6 — US-007R v2 rebuild (Gate 4 passed: owner path C, rewrite authority granted)

**Status: SHIPPED and owner-verified (2026-12-02).** v2 deployed to usrv-01: migration from v1 intact (437 listings, price history, poster dates, detail HTML), watch `main` seeded, polls healthy, price-drop cards delivered. Owner confirmed in chat: setup card prefills from pasted URLs (budget/zip/radius), preset nudges and custom entries work, Edit Limits works. 63 tests green. Story: `docs/stories/US-007R.md`. Architecture: ADR-008 (accepted).

### Milestones (one commit per milestone, tests included)

- [x] M1 docs: ADR-008 + US-007R supersession; sprints 4–5 ledger closed — ~1h
- [x] M2 store v2: v2 schema (`watches`/`watch_hits`/`poll_health`/triage columns), idempotent v1→v2 migration rehearsed on a live-DB copy, watch CRUD + hits + health helpers — ~3h
- [x] M3 scraper: async fetch + parse + photo extraction, guard (≤10 detail fetches/cycle, `min_price` bait filter), stagger math, zero-result canary — ~3h
- [x] M4 telegram layer: PTB wiring, `setMyCommands`, startup card, bare-URL paste → setup card with budget-preset keys, all callback handlers, triage button edits — ~4h
- [x] M5 manager + outbox + drops: per-watch jittered tasks, new-watch baseline-3, delivery outbox with retry, price-crossing pushes — ~3h
- [x] M6 QA + deploy: live-DB-copy dry-run, Dockerfile/compose update, container switch on usrv-01, live verify AC1–AC6 — ~2h (migration verified on a 437-listing copy; deployed 2026-12-02: polls healthy, 5 historical price-drop cards delivered, unchanged-dedupe confirmed; owner to confirm startup card + URL-paste flow in chat)

### Sprint 6 risks

1. PTB API churn — version pinned in `pyproject.toml`; a callbacks smoke test lands in M4 before anything else builds on it
2. migration touches the live DB once, at M6 — rehearsed on a copy at M2, the same way US-004 rehearsed its ALTERs
3. politeness regressions — stagger semantics and guard caps are unit-pinned in M3; `poll_health` makes live behavior inspectable
4. photo availability is partial — detail HTML retention began 2026-11-30, so the pre-existing pool is mostly photo-less; cards degrade to text per AC4
5. parked features (scoring, digest, text explorer) — explicitly out of scope in US-007R; they return as stories, not silently

## Sprint 7 — US-010 capture contract + `/market` (owner directive: "collect all the data… a craigslist market tracker and targeter")

**Status: SHIPPED and deployed (2026-12-03).** Capture fix live on usrv-01 (first enriched row verified: a 2002 Mercedes C320 with 10 attribute fields, title status, posted date and a 7,188-byte gzipped page). `/market` deployed; all six pages validated against Telegram's parser via a real `editMessageText` sweep. Owner confirmation of the `/market` pages in chat is pending. 101 tests green. Story: `docs/stories/US-010.md`. Architecture: ADR-009 (accepted).

### Milestones (one commit per milestone, tests included)

- [x] M1 capture: `parse_attrs` (every `div.attr` → JSON, `makemodel` from `important`), `store.update_detail` (miles/seller/title-status/dates/attrs/gzip, COALESCE + first-write-wins), `category` stamped from the watch URL, `DetailResult.html` carried through — (`0105ff7`) — ~3h
- [x] M2 market analysis: cohort ladder (tracked → active 48h → in budget → deduped) with every drop-out counted, price/year/make/age profiles, comparator ladder with suppression and guards — (`0029b63`) — ~3h
- [x] M3 rendering + wiring: six `<pre>` pages at ~34 chars, inline nav (`mk:<page>`), `/market` command + `setMyCommands`, HTML parse mode confined to this surface — (`0029b63`) — ~2h
- [x] M4 validation: rendered all six pages against a pulled read-only snapshot before deploy; found the Value page promoting $650 wrecks and bait, then added the known-mileage/price-floor/red-flag/10–35% band guards — (`0029b63`) — ~1h
- [x] M5 deploy: pushed, rebuilt the container on usrv-01, verified capture end-to-end on a live listing — (`0105ff7`) — ~30m
- [x] M6 delivery fix: a `<2k` band label was parsed as an opening tag by Telegram, silently rejecting every `/market` send; now `≤2k`, with a no-stray-`<` regression test across all pages — (`4c38db7`) — ~1h
- [x] M7 docs: README capture columns + `/market`, backlog of next steps, ADR-009, US-010, this ledger — (`29f5102`, `7a77c34`, this commit) — ~1h

### Sprint 7 risks

1. **Found:** Telegram HTML strictness silently rejected every `/market` delivery — offline rendering tests cannot catch it; the fix landed a whole-class regression test *and* an API-level sweep of all six pages.
2. **Found:** value detection promoted wrecks and down-payment bait as "87% off" on the first real run — the guards are now pinned by tests (bait band, price floor, unknown mileage, salvage/dead titles).
3. **Open:** `/market` only sees enriched rows — 265 in-budget cars still lack mileage, so Value draws from a subset; the backfill script is listed in `tasks/backlog.md`.
4. **Open:** segment medians can be polluted by bait listings (a $3k median for 2017 Traverses), producing a plausible-looking pick; comp hygiene is the next quality item.
5. **Politeness unchanged:** no new request volume was introduced — the capture fix stores what the existing 10/cycle detail fetches already returned.

## Sprint 8 — US-011 watch-scoped `/market` (owner: "tie /market to /watches; the data should match up to the search")

**Status: DEPLOYED (2026-12-02).** Pushed and rebuilt on usrv-01 at `ec2473b`; startup clean, `austin-odyssey` polling (`ok=1`, `unchanged`); all six pages rendered read-only against the live DB (`seen=351`, `in_budget=223`, `unique=213`, 0 failures); DB backed up to `data/cars.db.pre-us011` first. 124 tests green. Story: `docs/stories/US-011.md`. Architecture: ADR-010 (accepted). Owner chat walkthrough pending.

### Milestones (one commit per milestone, tests included)

- [x] M1 analysis: `load_cohort(watch=...)` — `watch_hits` join, `last_hit_at` clock, per-watch caps, paused watches readable — (`dff14a9`, `1a5d0d2`, `353d79b`) — ~1h
- [x] M2 rendering: header names the search, `mk:<watch>:<page>` nav, chooser card, Market button + live stats on `/watches` rows — (`b0ab0b9`, `32e59f3`, `3dfe237`, `940efa8`) — ~1h
- [x] M3 wiring: `/market` resolution (sole watch / chooser / no-watch pool), callback router with legacy tolerance, `mk:home` switch row, `/watches` fed from the same stats — (`2e86271`, `17b7770`, `15a4514`) — ~1h
- [x] M4 guards: callback-length cap on watch names, command/usage copy — (`fdaef8c`, `90f7236`) — ~30m
- [x] M5 validation: all six pages rendered for two synthetic watches over a `/tmp` copy of the live DB (346 rows): 0 failures on length, HTML and callback checks; the chooser lists both with live in-budget counts — ~15m
- [x] M6 docs: ADR-010, US-011, README, this ledger — ~30m

### Sprint 8 risks

1. **Found:** the first `market_target` draft dropped the watch from `mk:<watch>:<page>` (kept only the page); the routing test caught it before wiring landed.
2. **Found:** the Value page's no-picks early return bypassed the scoped nav entirely — a dead end hidden behind "no data".
3. **Open:** `watch_hits` is never pruned, so `seen` is all-time while `active` follows `last_hit_at`; the two diverge for weeks-old rows, and the labels say so.
4. **Open:** a car returned by two searches is analysed twice; cross-search comparison is deliberately gone (ADR-010 option b rejected).
5. **Politeness unchanged:** read-side only — zero new Craigslist requests.

## Sprint 9 — US-012 keyword editing + US-013 `/market` drill-down (owner: "make /market more interactive… click to see the cars and dive into them down to the car", "i want to add in keyword searching", "keep all the data")

**Status: DEPLOYED (2026-12-02).** Pushed and rebuilt on usrv-01 at `18313ef`; DB backed up to `data/cars.db.pre-us012` first. Startup clean: `watch_history: adopted 1 existing watch(es)` then `Application started`; the first poll after restart returned `ok=1` on `austin-odyssey`; 705 listings and 1 watch intact. Post-deploy render sweep against a snapshot of the live DB: **60 market pages + 48 car pages, 0 failures**, with every band button's count matching the list it opens. 139 tests green. Stories: `docs/stories/US-012.md`, `docs/stories/US-013.md`. Architecture: ADR-011 (accepted).

### Milestones (one commit per milestone, tests included)

- [x] M1 store: append-only `watch_history` (name, url, keywords, limits, reason, changed_at) + `record_watch_version` / `watch_versions` — (`8d21999`)
- [x] M2 urlseed: `keywords_from_url` reads the query back out of the URL; `parse_query_input` normalizes typed text (collapse, 120-char cap, empty → None) — (`8d21999`)
- [x] M3 cards/ui: the setup card shows `Keywords:` and offers `🔎 Keywords`; `field == "query"` rewrites the `query` param and nothing else — (`8d21999`)
- [x] M4 trail on change: `upsert_watch` / `set_budgets` / `rename_watch` append only when the values actually changed, with `keywords` vs `limits` distinguished — (`8d21999`)
- [x] M5 market: band helpers (`band_of`, `label`, `in_band`, `car_token` / `parse_car_token`), `cars_page` (8/page, newest first, clamped), `car_detail` (derived band + page) — (`de9abe6`)
- [x] M6 cards: car list + car page renderers, band buttons on Overview and Price, "unknown" for uncaptured facts — (`de9abe6`)
- [x] M7 ui: `cr:`/`cc:` namespace dispatch, `-` for the unscoped pool, triage now swaps the button on the card that was tapped (an alert card rebuild would have deleted the car page's rows) — (`eb4eac3`)
- [x] M8 adoption: watches that predate the trail get one `adopted` row at startup, dated to their own `created_at` — (`eb4eac3`)
- [x] M9 validation: 66 pages and 48 car pages rendered against a snapshot of the live DB — 0 failures on length, stray-`<` and callback bytes — (`eb4eac3`)

### Post-deploy fix

- [x] `feat(ui)`: **one live message and a home dashboard (ADR-014).** Every handler answered with `send_message`, so the chat accumulated stale cards whose keyboards still worked, and `/start` was just an alias for `/watches`. `live.LiveMessage` now owns a single anchor message (id in `meta`, so a restart edits instead of greeting again): every render edits it, a tap on any message re-anchors it, "not modified" is not an error, and a deleted anchor is replaced. `cards.home_card` becomes the entry point (`/home`, `/start`): pool size, added today, shortlisted, poll age, one line per search, and `📊 Market` / `⭐ Shortlist` / `📡 Watches` / `➕ Add search`. Setup prompts ride on the card instead of a second bubble. Alert bursts now deliver as **one** digest card with a button per car (`al:<id>`), so a baseline of three cars no longer means three messages. `/watches` rows lead with the search's name — the owner could not tell which row belonged to which search. (`9bdbecc`, `7affec4`, `c43fbb4`, deployed; live anchor `ui:message = 185`)
- [x] `feat(watches)`: **listed by - owner / dealer / anyone.** Craigslist filters this server-side through the URL's `purveyor` param, and the live watch already carried `purveyor=owner` (190 owner listings, 0 dealers, because dealers are never fetched). The setup/edit card gains the row with the active choice marked; `listings.seller_type` was rejected as the filter because it is known for ~a quarter of rows and can only ever say "owner" while the search excludes dealers. A change here records a `purveyor` version and bounds the pool (ADR-013), and both surfaces name it: `📊 Market · honda odyssey · owner · ≤$8k / 160k mi`. (`6ec1cba`, deployed)
- [x] `fix(manager)` + `fix(market)`: **an edited search takes effect immediately.** Two defects with one symptom: the owner changed the keywords to `honda odyssey` and `/market` still showed 189 cars of every make. (1) `load_cohort` had no version boundary, so the old query's 356 hits stayed "active" for 48 h; `market.search_since` now starts the pool at the last `created`/`adopted`/`keywords` change, deleting nothing. (2) `last_hit_at` was only restamped when the page HTML changed, so a quiet search aged its own pool out while polling fine; the unchanged path now packages hits without alerting. Live after deploy: 356 hits kept, 9 in the pool, 3 in budget, clock refreshed. See ADR-013. (`4818c9b`, `ff07717`, deployed)
- [x] `feat(ui)`: **US-014 - both surfaces describe one search.** `market.search_context` (keywords, both caps, paused, last poll, last change from `watch_history`) rides inside `watch_stats`, so `/watches` rows and market headers cannot disagree about what a search is, only about how many rows it holds. `/watches` now names the search text and poll age; the market header names both caps plus paused/changed state; the chooser carries keywords; every market page has a `📡 Watches` row and every car has `📊 This search`; saving limits ends with buttons instead of a dead end. 44 pages rendered from a live snapshot, 0 failures. (`5a6f6e8`, deployed)
- [x] `fix(market)`: **market age is the seller's clock.** The Age page fell back to `first_seen` for undated rows, and on the live box 109 of 180 in-budget cars (all first seen that day) landed in `0-7d`, making a 12-day-old pool read as brand-new with `median 0d`. Ages now come from `posted_at` only; the median/p90 follow, and undated rows get their own line (`109 no date · open a car`). See ADR-012. (`d8c4e36`, deployed)
- [x] `feat(market)`: **on-demand detail reads.** The poll loop only enriches listings it is about to alert on, so 286 live rows had never had a detail page read. Opening a car now reads it once, on the spot (throttled to one read per 2 s, serialized, 8 s timeout, single retry), and never again; a page already in `detail_gz` is re-parsed with no request. A refused read still renders the card with its unknowns. Verified live: one real read returned miles 106,204, posted 2026-11-29, clean title, 11 attributes and a photo. (`079ad49`, deployed)
- [x] `fix(market)`: a car page fell back to `first_seen` when `posted_at` was missing, so an unenriched listing read "listed 0d ago" regardless of its real age — the owner caught a nine-day-old car reported as new. **142 of 213 in-budget cars have no posted date**, so this was the majority case. The page now prints `listed unknown` plus a separate `seen` line (the Age page's existing first-seen convention), and "today" instead of "0d ago". (`7b8d98a`, deployed 2026-12-02)

### Sprint 9 risks

1. **Found:** the 64-byte callback ceiling — `mk:<watch>:c:<id>` is 60 bytes at the 32-char name cap, leaving no room for band + page; the car namespace (`cr:`/`cc:`, 58 bytes worst case) is the fix, and Back is derived instead of carried (ADR-011).
2. **Found:** `_triage_callback` rebuilt the keyboard from `alert_card`, which would have replaced a car page's rows with a single triage row; it now swaps the button inside the message's own markup.
3. **Found:** 82 of 346 rows store a location under three characters (`n`) — Craigslist's truncated region; the car page omits it rather than printing noise.
4. **Open:** only 5 of 223 in-budget cars have a photo, so car pages are text-first until the capture backfill runs (`tasks/backlog.md`).
5. **Open:** the Value page still lists 10 picks but emits 8 buttons, and its top slot is the deepest discount — the most suspicious car. Both are pre-existing and untouched by this sprint.
6. **Data retention:** nothing was pruned or reset. Editing keywords keeps every earlier version *and* every earlier hit; old cars age out of the live view on the 48 h clock, and cleanup remains a separate future decision.
7. **Politeness unchanged:** read-side only — zero new Craigslist requests.

- [x] `feat(ui)`: **a clock and a refresh on every dashboard, and no dead ends.** The owner read `0 in budget` on a search that was minutes from its first poll and had no way to tell the card was stale: home and `/watches` now print `as of 23:09` (bot-local, `TZ=America/Chicago`) with a `🔄 Refresh`; market pages stamp the same clock on their counts line and refresh themselves from the nav. `/watches` had no way home — neither did the setup card, the market chooser, or the usage fallback. `test_no_card_is_a_dead_end` renders all nine screens plus six market pages and fails if any keyboard lacks a navigation callback. Fixed on the way: `market_empty` always drew `overview`'s nav, so an empty Value page claimed to be page 1 and would have refreshed into the wrong screen. (`c848b83`, `1376be9`, deployed)
- [x] `feat(manager)`: **polling follows the posting clock.** The owner asked whether ~290 list requests/day was noticeable (it is not: 12/hour, one page every 5 minutes) and whether the cadence could follow the data. It can: of the 434 cars with a posted time on the live box, **80% were posted 09:00-21:00 Central**, 02:00-05:00 is empty, and alerts are held 23-07 anyway. `scraper.poll_interval_minutes(hour)` now returns 15 min for 07:00-20:59 and 60 min otherwise, jittered ±2 min on both, so a watch costs ~66 list pages/day instead of 144 (two watches: ~132/day, down from ~288). `next_wait_seconds` reads the clock itself, so the manager's sleep call and every injected test clock are unchanged. Discovered while measuring: **every deploy restarts the container and each watch polls immediately on start** — five redeploys in one hour added ten polls and made the observed median gap (4.4 min) look worse than the configured cadence (9.8 min steady-state).
- [x] `feat(manager)`: **a saved car that leaves Craigslist says so.** `listings.removed_at` had been a column since v2 with nothing writing it; the owner asked "do i get a notice if the post gets deleted or expired?" and "i only care if its shortlisted". Absence is not evidence (a keyword edit drops every saved car out of results while they are still for sale), so suspicion alone marks nothing: `store.shortlist_stale` finds shortlisted cars silent for 3 h, `manager.verify_shortlist` fetches each car\x27s own URL, and only a 404/410 writes the mark and queues one `gone:<id>` alert. A 429 or timeout makes no verdict; `meta[gone:checked:<id>]` throttles re-checks to one per 6 h, five fetches per cycle. `store.clear_removed` runs on every poll, so a relisted car loses the mark the moment a search returns it again. Verified against the live site: a dead `/view/d/` URL raises `FetchError(status=404)`. 190 tests.
- [x] `feat(flows)`: **a watch knows what it is watching.** One registry carries the category codes, the price floor, the band width, the budget fields, the page set, the attribute labels and the nouns; anything not built out degrades to a profile that claims nothing. Cars keep their exact legacy values, verified byte-identical on both live watches (ADR-016).
- [x] `feat(market)`: **priced by the category.** The $500 bait floor was dropping 79% of furniture and 92% of the all-for-sale pool; band widths now follow the flow ($100 for a $500 furniture budget) and `$0` renders as "free" instead of "any".
- [x] `feat(market)`: **the pages a flow can fill.** Cars keep six views; furniture and the generic flow get `overview · age · items`, because "Years" buckets by a year a chair does not have. Coverage lines drop mileage where mileage is meaningless, and a stale callback lands on the flow's first page instead of raising.
- [x] `feat(market)`: **an item page that shows what the category has.** Furniture carries `condition`, `size`, `make`; cars keep miles, model year and title status. Alerts follow the same rule, so a furniture alert never says "mileage n/a".
- [x] `feat(watches)`: **create by kind, not category code.** `+ Add search` offers the flows and asks for words; city, zip and radius come from the newest watch. The general For Sale category refuses to start unfiltered - it contains 2 of the 347 cars we track, and its median price is $20.
- [x] `feat(polling)`: **one request budget, shared.** Two searches keep 15 minutes; three poll every 22, four every 30, twelve every 90, night stops at three hours, cap 5 -> 12. Past 30 minutes both dashboards say why. A pool from a full page says `window: 356 rows is Craigslist's cap`, because Craigslist serves one page of ~360 and ignores `s=`.
- [x] `fix(ui)`: **one render path, so a tap always lands somewhere.** Fourteen handlers called `query.edit_message_text` themselves and swallowed their own errors, so when Telegram refused an edit (a photo message cannot accept text) the tap did *nothing* - and the bot's idea of "the message on screen" could drift from the card in front of the owner, so the next typed answer or alert landed in an older card above it. Every render now goes through the live message (adopt, edit, or replace). Verified walking home -> add search -> furniture -> market -> band -> car -> home against the live database: one message id, zero sends, zero deletes.
- [x] `feat(ui)`: **the dashboard redraws itself when a poll lands.** The home card is a snapshot and its stamp was the moment it was drawn, so an hour later it still showed a stale time. The live message now records which view it holds (persisted in `meta`), a poll asks the UI to redraw, and the UI redraws only when home is on the glass - so a redraw never yanks the owner out of a car page. The stamp carries seconds, so a Refresh is visibly fresh.
