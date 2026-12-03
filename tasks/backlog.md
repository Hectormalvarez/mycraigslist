# Backlog

> 2026-12-01: the v2 rebuild (US-007R / ADR-008) absorbed or parked most of this list.
> Absorbed into v2: proactive price-drop pushes (ex-US-005), multi-watch budgets (ex-US-006).
> Parked while v2 settles (each returns as its own story on request): tier-1 scoring + digest, the text `/stats` `/pricecuts` `/stale` explorer, email snapshot.
> Rejected for now: public hosting (ToS boundary).

## Next (market tracker, 2026-12-03)
- **Detail backfill** — 265 in-budget rows still have no mileage/dates because the
  app only enriches rows it alerts on. `scripts/backfill_market_age.py` is dead
  code (imports the retired `mcraigs.poller`); needs a v2 rewrite at ~0.3 req/s,
  resumable, so `/market` stops saying "miles 311/452".
- **Comp hygiene** — a segment whose comps are themselves bait (a $3k median for
  2017 Traverses) still produces a plausible-looking pick. Scan `detail_gz` body
  text for financing/down-payment language and cluster reposts before trusting a
  segment median.
- **Sold/removal tracking** — only 11 of 702 rows have `removed_at`, so
  "sold at what price" is unmeasurable. Needs a sweep that marks rows absent from
  N consecutive polls; price history only becomes a market signal after that.
- **List pagination** — one poll returns ~334 rows; a broad category has more.
  Full-market capture needs `s=<offset>` paging with its own fetch budget.
- **Multi-category** — `category` and `attrs` are stored now, but `/market`
  still speaks car (make/model). A `SegmentAdapter` per category is the seam.


## Later
- listing preview in Telegram: photo + key facts on demand (owner idea 2026-11-29 — now rendered largely moot by v2's photo cards)
- Tier-2 per-model median scoring (needs accumulated comp data)
- curbstoner flag from detail-page phone extraction
- seller-contact auto-draft
