# Sprint 1 — US-001 threshold alerts + US-002 scoring

## Epic: mycraigslist v1

### US-001 — threshold alerts (weekend 1)
- [x] T1 scaffold + config — ~1h — no deps
- [x] T2 poller (fetch, hash, backoff) — ~1-2h — needs T1
- [x] T3 parser (HTML -> rows) — ~2h — needs T2
- [x] T4 store (SQLite, WAL) — ~1-2h — needs T3
- [x] T5 new-listing detection + thresholds — ~1h — needs T4
- [x] T6 Telegram sender + retry — ~1-2h — needs T5
- [x] T7 runner loop + watchdog — ~1h — needs T6
- [ ] T8 verify acceptance criteria — ~1h — needs T7

### US-002 — scoring + gate + rhythm (weekend 2, queued behind T8)
- [ ] T9 first-run backfill — ~1-2h — needs T4
- [ ] T10 tier-1 scorer — ~2-3h — needs T9
- [ ] T11 score gate — ~1-2h — needs T10, T6
- [ ] T12 daily digest — ~1-2h — needs T11
- [ ] T13 adaptive cadence + quiet hours — ~1-2h — needs T7
- [ ] T14 verify US-002 criteria — ~1h — needs T11-T13

## Risks

1. HTML drift -> watchdog meta-alert (T7)
2. 403s -> backoff + jitter (T2/T7)
3. flood before T11 -> real thresholds day 1
4. scope creep -> backlog only, never the open sprint

## Backlog pointer

US-003 lives in `tasks/backlog.md`; enters the pipeline after US-002 ships.
