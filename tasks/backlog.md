# Backlog

## US-003 — Ask the watcher: on-demand explorer (approved; sprint 2 planned 2026-11-29)
- story doc: `docs/stories/US-003.md` (Approved — Gate 1, 2026-11-29)
- `/stats` market snapshot, `/pricecuts` ranked cuts, `/stale` longest-sitting
- misspelled model names grouped so stats aren't fragmented
- answers readable at a glance in chat; owner's chat only
- same answers by email later (see Later)

## US-004 — True market age (approved; sprint 3 planned 2026-11-29)
- story doc: `docs/stories/US-004.md` (Approved — Gate 1, 2026-11-29)
- record the posting date + seller-updated date going forward; found-again / last-seen tracking
- `/stale` ranks by true days-on-market; days-observed fallback, labeled, for the pre-existing pool
- pre-existing listings keep watched-only ages (posting dates unrecoverable without re-fetching)

## US-005 — Proactive watches (carried from old US-004, 2026-11-29)
- price-drop push: snapshot delta on the list page -> instant push, zero extra requests
- "sitting > N days" push once true market age exists

## Later (carried from original scope)
- listing preview in Telegram: photo + key facts on demand (owner idea 2026-11-29, uncommitted — needs its own story)
- email snapshot: the US-003 answers as a scheduled email (beside the email notifier idea, behind the notify seam)
- Tier-2 per-model median scoring (needs accumulated comp data)
- curbstoner flag from detail-page phone extraction
- seller-contact auto-draft
- rejected for now: public hosting (ToS boundary)
