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
- [x] T14 verify US-002 criteria — live: seed -> score -> push (82/100 Sonata) verified; PENDING-LIVE: digest send at 09:00 + quiet-hours routing (time-gated, unit-proven — confirm at next "check the watcher")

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

US-003 (Telegram explorer + watches) lives in `tasks/backlog.md`; enters the pipeline after this close-out.

