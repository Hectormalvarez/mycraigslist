# UX Audit — US-007 chat-managed searches (2026-12-01)

## Method

Two evidence sources, labeled per finding:

- **Owner walkthrough (live):** the owner exercised the production bot on usrv-01 today — the 09:00 digest arrived, `/stats` answered in the owner chat (recorded in `tasks/sprint.md`, Sprint 3 close-out). The owner's own words about managing watches: *"customizing the search and alerts, right now it's kind of random"* and *"this should be manageable through the app."*
- **Code walkthrough (not a live Telegram session):** the command surface in `src/mcraigs/runner.py` (`_handle_commands`, `USAGE_REPLY`), reply text in `src/mcraigs/explore.py` (`EMPTY_REPLY`), and the change-watches flow in `README.md` + `settings.example.toml`. A live interactive bot session was **not** driven from this environment: a second `getUpdates` consumer would fight the production watcher (forbidden by ADR-003). Findings from code are marked *code-observed*.

## Findings

| # | Severity | Finding | Evidence |
|---|----------|---------|----------|
| 1 | Critical | Changing what the watcher watches requires 3 tools and a rebuild: SSH to usrv-01 → edit `settings.toml` → `docker compose up -d --build`. On a headless box this is the heaviest path for a one-line change. | owner-reported ("manageable through the app"); `README.md` Docker section; `settings.example.toml` |
| 2 | Major | The owner's primary interface (Telegram) cannot answer "what am I watching?" — no command lists watches or budgets; the answer lives in a file on the server. | code-observed: `runner._handle_commands` dispatches only `/stats` `/pricecuts` `/stale` + usage reply |
| 3 | Major | A typo'd search filter reads as system immaturity: `/stats nosuch` (US-006) replies "not enough data yet - ask again once a few polls have run" instead of "no search named nosuch". The owner cannot tell a name typo from an empty pool. | code-observed: `explore.EMPTY_REPLY` returned for any filtered name with no rows; pinned by `test_views_filter_by_search_name` |
| 4 | Minor | The usage hint advertises filtering but cannot enumerate valid names: "add a search name to filter, like /stats civic" leaves the owner guessing which names exist. | code-observed: `runner.USAGE_REPLY` |
| 5 | Minor | Command replies are at-most-once; one was lost during a container recreate (Sprint 2 advisory). A lost `/addsearch` confirmation would leave the owner unsure whether the watch exists. | `tasks/sprint.md` Sprint 2 status line; US-003 QA advisory |

## Smallest useful outcome

The chat becomes the place watches live: `/searches` answers "what am I watching?" (finding 2), `/addsearch` and `/dropsearch` remove the SSH-TOML-rebuild loop (finding 1), and unknown names get honest rejections (finding 3) — including pointing at `/searches` so discovery closes (finding 4).

## Cut and why

- **In-place editing of a search** (change URL/budget of an existing watch): drop + re-add achieves it with two messages; an edit command doubles the parsing surface for no new capability.
- **Lost-reply hardening (finding 5):** a distinct reliability problem (alert retries exist; command replies don't queue); it deserves its own story rather than riding this one.
- **Non-owner management, scheduled changes, web UI:** the watcher is single-owner by design (ADR-003).
- **Per-search keywords / quiet hours:** parked since US-006; no owner pull for them yet.
