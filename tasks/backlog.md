# Backlog

## US-003 — Ask the watcher: on-demand explorer (approved; sprint 2 planned 2026-11-29)
- story doc: `docs/stories/US-003.md` (Approved — Gate 1, 2026-11-29)
- `/stats` market snapshot, `/pricecuts` ranked cuts, `/stale` longest-sitting
- misspelled model names grouped so stats aren't fragmented
- answers readable at a glance in chat; owner's chat only
- same answers by email later (see Later)

## US-004 — Proactive watches (split from US-003, 2026-11-29)
- price-drop push: snapshot delta on the list page -> instant push, zero extra requests
- days-on-market watch: posted_at from detail pages (new listings) + days-observed (seeded); optional "sitting > N days" push

## Later (carried from original scope)
- email snapshot: the US-003 answers as a scheduled email (beside the email notifier idea, behind the notify seam)
- Tier-2 per-model median scoring (needs accumulated comp data)
- curbstoner flag from detail-page phone extraction
- seller-contact auto-draft
- rejected for now: public hosting (ToS boundary)
