"""CLI entry point: fetch Matchbook lay prices → match onto portal → store.

Exit codes
----------
  0  run completed (dry-run or real)
  1  configuration / environment error
  2  unexpected failure during a poll cycle

Run modes
---------
* Single shot: ``python main.py`` (or ``odds-connector-matchbook`` console script)
* Dry run:   ``MATCHBOOK_DRY_RUN=1 python main.py`` — fetches and matches, logs
  match counts and sample lay prices, performs NO DB writes.

Environment variables
---------------------
DATABASE_URL            Postgres connection string (required for writes;
                        unset => dry-run/console-only)
MATCHBOOK_POLL_SECONDS  cadence between polls (default 120, min 120)
MATCHBOOK_HOURS_PER_DAY hours per day the connector runs (default 12)
MATCHBOOK_PER_PAGE      page size for the events feed (default 100)
MATCHBOOK_DRY_RUN       set to "1" to skip DB writes
MATCHBOOK_LOG_LEVEL     logging level (default INFO)
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
from typing import Optional

import psycopg

from matchbook_client import (
    build_client,
    fetch_football_lay_prices,
)
from matcher import match_all, normalise_name
from store import store_all

logger = logging.getLogger("odds_connector_matchbook")

DEFAULT_POLL_SECONDS = 120
DEFAULT_HOURS_PER_DAY = 12
DEFAULT_PER_PAGE = 100


def get_config() -> dict:
    """Load configuration from environment variables."""
    return {
        "database_url": os.getenv("DATABASE_URL"),
        "poll_seconds": max(
            DEFAULT_POLL_SECONDS, int(os.getenv("MATCHBOOK_POLL_SECONDS", str(DEFAULT_POLL_SECONDS)))
        ),
        "hours_per_day": float(os.getenv("MATCHBOOK_HOURS_PER_DAY", str(DEFAULT_HOURS_PER_DAY))),
        "per_page": int(os.getenv("MATCHBOOK_PER_PAGE", str(DEFAULT_PER_PAGE))),
        "dry_run": os.getenv("MATCHBOOK_DRY_RUN", "0") == "1",
        "log_level": os.getenv("MATCHBOOK_LOG_LEVEL", "INFO"),
    }


def setup_logging(level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )


def run_cycle(config: dict) -> int:
    """Run one fetch → match → store cycle. Returns an exit code."""
    dry_run = config["dry_run"]
    per_page = config["per_page"]

    if dry_run:
        logger.info("DRY RUN enabled: no database writes will be performed")

    client = build_client(timeout=30.0)

    try:
        events_lay_prices = fetch_football_lay_prices(
            client, per_page=per_page,
        )
    except Exception as exc:  # noqa: BLE001 - fail the cycle cleanly
        logger.error("Failed to fetch Matchbook events: %s", exc)
        return 2

    total_runners = sum(len(ep.runners) for ep in events_lay_prices)
    logger.info(
        "Fetched %s events, %s runners with usable lay prices",
        len(events_lay_prices), total_runners,
    )

    # Dry-run summary: print match counts + sample lay prices, no DB.
    if dry_run:
        _print_dry_run_summary(events_lay_prices)
        return 0

    database_url = config["database_url"]
    if not database_url:
        logger.error(
            "DATABASE_URL is not set and MATCHBOOK_DRY_RUN is not 1; "
            "refusing to run without a database target",
        )
        return 1

    try:
        conn = psycopg.connect(database_url)
    except Exception as exc:  # noqa: BLE001
        logger.error("Failed to connect to database: %s", exc)
        return 1

    try:
        results = match_all(events_lay_prices, conn)

        total_matched = sum(len(r.matched_runners) for r in results)
        total_unmatched = sum(len(r.unmatched_runners) for r in results)
        matched_events = [r for r in results if r.portal_event is not None]
        writable_events = [
            r for r in results
            if r.portal_event is not None and not r.unmatched_runners and not r.rejection_reason
        ]
        rejected_events = [r for r in results if r.rejection_reason or r.unmatched_runners]

        logger.info(
            "Matching complete: %s events matched to portal, %s fully matched, %s runners matched, %s runners unmatched, %s rejected",
            len(matched_events),
            len(writable_events),
            total_matched,
            total_unmatched,
            len(rejected_events),
        )

        # Log unmatched/rejected runners for review.
        for r in results:
            if r.unmatched_runners or r.rejection_reason:
                logger.warning(
                    "Event '%s' (portal %s): rejected=%s unmatched runners=%s",
                    r.event_name,
                    r.portal_event.id if r.portal_event else None,
                    r.rejection_reason,
                    r.unmatched_runners,
                )

        store_result = store_all(conn, writable_events)
        logger.info(
            "Stored %s lay price row(s) across %s fixture(s) (skipped %s empty/rejected)",
            store_result.written,
            store_result.fixtures,
            store_result.skipped_fixtures + len(rejected_events),
        )
        return 0
    finally:
        conn.close()


def _print_dry_run_summary(events_lay_prices) -> None:
    """Print match counts and sample lay prices without touching the DB."""
    logger.info("=== DRY RUN SUMMARY ===")
    logger.info("Events with usable lay prices: %s", len(events_lay_prices))
    total_runners = sum(len(ep.runners) for ep in events_lay_prices)
    logger.info("Total runners with usable lay prices: %s", total_runners)

    shown = 0
    for ep in events_lay_prices:
        for r in ep.runners:
            logger.info(
                "SAMPLE lay: event=%s (%s) runner=%s lay=%.3f avail=%.2f start=%s",
                ep.event_id, ep.event_name, r.runner_name, r.lay_odds,
                r.available_size, ep.event_start,
            )
            shown += 1
            if shown >= 10:
                break
        if shown >= 10:
            break
    logger.info("=== END DRY RUN (no DB writes) ===")


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Matchbook lay-price connector: poll public football feed, "
        "match onto portal selections, upsert lay prices.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Fetch and match, log counts/samples, but do not write to the DB",
    )
    args = parser.parse_args(argv)

    config = get_config()
    if args.dry_run:
        config["dry_run"] = True

    setup_logging(config["log_level"])

    logger.info(
        "Starting Matchbook lay-price connector (dry_run=%s, poll_seconds=%s, "
        "hours_per_day=%s, per_page=%s)",
        config["dry_run"], config["poll_seconds"], config["hours_per_day"],
        config["per_page"],
    )

    try:
        return run_cycle(config)
    except Exception as exc:  # noqa: BLE001
        logger.exception("Unhandled error in connector cycle: %s", exc)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
