# Matchbook Lay-Price Connector — GET Budget

**Goal:** stay under the first free tier of Matchbook's metered GETs
(£100 per million GETs per calendar month; writes are free).

## Assumptions (verified against the live feed)

- Matchbook public football feed returns ~311–336 open football events.
- Page size `per-page=100` → one poll needs `ceil(336 / 100) = 4` GETs
  (one per page, never one per market).
- Only upcoming football is polled; no streaming, no websockets, no
  per-market calls.

## Cadence

| Parameter | Value |
|---|---|
| Minimum poll interval | 2 minutes |
| Hours per day | 12 |
| Polls per day | 12 h × 60 min / 2 min = **360** |
| GETs per poll | 4 pages |
| GETs per day | 360 × 4 = **1,440** |
| GETs per month (30 days) | 1,440 × 30 = **43,200** |

## Estimate

**~43,200 GETs/month** — roughly 4.3% of the 1,000,000 GET free tier, with
~95% headroom. Even at a conservative 500 events/page=100 (5 pages per poll)
the estimate is ~54,000 GETs/month, still well under the tier.

## Notes

- `MATCHBOOK_POLL_SECONDS` defaults to 120 (the minimum allowed; do not go
  faster than every 2 minutes).
- `MATCHBOOK_HOURS_PER_DAY` defaults to 12.
- Reduce `per-page` only if the API enforces a smaller max; larger pages
  reduce the GET count.
