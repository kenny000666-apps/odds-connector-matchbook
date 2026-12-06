# Matchbook Lay-Price Connector

Standalone service that polls Matchbook's public football feed, maps each
runner onto the portal's existing `selections` rows, and upserts lay prices
into the portal database's `exchange_lay_odds` table.

**One connector, one repo, nothing shared with the scraper or portal except
the table it writes to.** The connector never creates events or selections —
it only matches onto existing rows.

## Why Matchbook

- Matchbook lay prices are public: `GET .../edge/rest/events?sport-ids=15&...`
  returns HTTP 200 with no auth header, no API key, no account.
- **Betdaq ceased trading 21 Oct 2026** — not built.
- **Betfair read-only is prohibited** (Live key) and too stale for arbs
  (Delayed key) — not built.
- Matchbook returned ~311 football events and 129 lay price levels with real
  `available-amount` liquidity in verification against the live endpoint.

## What it does

1. `matchbook_client.py` — fetches open football events with prices
   (`include-prices=true`), paging through `total`; extracts the best lay
   (lowest `decimal-odds`, `side=='lay'`, `available-amount > 0`) per runner
   in the `Match Odds` market (never assumes `markets[0]`).
2. `matcher.py` — normalises names (lowercase, strip punctuation, collapse
   whitespace) and canonicalises `vs`/`v` event separators; matches the event
   onto `events` by safe identity (normalised event-name equality or the same
   parsed home/away team pair) AND `start_time` within ±15 min.
   It then maps Matchbook runners onto portal football 1X2 selections by role:
   home-team runner -> `Home`, away-team runner -> `Away`, draw runner -> `Draw`.
   This is required because the portal stores 1X2 outcomes as
   `selections.name in ('Home','Draw','Away')` (market `1x2`), not as team
   names. Unmatched/ambiguous runners are rejected and not written.
3. `store.py` — resolves `exchange_id` by `code='matchbook'` and upserts one
   row per matched runner into `exchange_lay_odds` with `source='matchbook'`,
   transactional per fixture.
4. `main.py` — entry point: fetch → match → store, with logging and exit
   codes. Supports a dry-run that prints match counts and sample lay prices
   with no DB writes.

## Repo

`https://github.com/kenny000666-apps/odds-connector-matchbook`

## Requirements

- Python 3.10+ (tested with 3.12)
- `matchbook-sdk>=0.2.0` (transport only — matching + store logic is ours)
- `psycopg[binary]`

## Install

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

## How to run

### Single shot (dry run — no DB writes)

```bash
MATCHBOOK_DRY_RUN=1 python main.py
```

Prints match counts and up to 10 sample lay prices, exits 0.

### Single shot (real — writes to DB)

```bash
DATABASE_URL="postgres://odds_scraper@postgres.datastores.svc.cluster.local:5432/odds_scraper?dbname=odds_scraper" python main.py
```

The password must come from the app's DB secret and is injected at runtime —
this repo contains no credentials.

### Continuous (loop)

Set `MATCHBOOK_POLL_SECONDS` (min 120) and `MATCHBOOK_HOURS_PER_DAY` and run
the loop yourself, or (recommended) schedule as a K8s CronJob.

## Environment variables

| Variable | Default | Description |
|---|---|---|
| `DATABASE_URL` | *(unset)* | Postgres connection URL. Required for writes; unset ⇒ dry-run only |
| `MATCHBOOK_POLL_SECONDS` | `120` | Seconds between polls (min 120 = every 2 minutes) |
| `MATCHBOOK_HOURS_PER_DAY` | `12` | Hours per day the connector runs |
| `MATCHBOOK_PER_PAGE` | `100` | Page size for the events feed |
| `MATCHBOOK_DRY_RUN` | `0` | Set to `1` to skip DB writes |
| `MATCHBOOK_LOG_LEVEL` | `INFO` | Logging level |

## Scheduling in Kubernetes

Run as a **Kubernetes CronJob** (single-shot per invocation). The image is
built from this repo; `DATABASE_URL` is injected via a `Secret` (the app's DB
secret — never committed).

Example `cronjob.yaml`:

```yaml
apiVersion: batch/v1
kind: CronJob
metadata:
  name: odds-connector-matchbook
spec:
  schedule: "*/2 * * * *"          # every 2 minutes, matches MATCHBOOK_POLL_SECONDS=120
  concurrencyPolicy: Forbid
  startingDeadlineSeconds: 300
  jobTemplate:
    spec:
      template:
        spec:
          containers:
          - name: connector
            image: ghcr.io/kenny000666-apps/odds-connector-matchbook:0.1.1
            env:
            - name: DATABASE_URL
              valueFrom:
                secretKeyRef:
                  name: odds-scraper-db
                  key: DATABASE_URL
            - name: MATCHBOOK_POLL_SECONDS
              value: "120"
            - name: MATCHBOOK_HOURS_PER_DAY
              value: "12"
            - name: MATCHBOOK_LOG_LEVEL
              value: "INFO"
          restartPolicy: OnFailure
```

The `schedule` runs every 2 minutes during the operator's chosen active
window; restrict the window to 12 h/day with an `ActiveDeadlineSeconds`/window
or a separate CronJob for off-hours if desired. `concurrencyPolicy: Forbid`
prevents overlapping runs.

## Budget

See [`BUDGET.md`](BUDGET.md). Estimated **~43,200 GETs/month** (4 pages per
poll × 360 polls/day × 30 days), roughly 4.3% of the 1,000,000 GET free
tier.

## License

MIT
