"""Thin wrapper over ``matchbook-sdk`` for polling Matchbook's public football feed.

Responsibilities
----------------
* Build a `MatchbookClient` (no auth needed for public prices).
* Fetch open football events with prices, paging through ``total``.
* Extract the ``Match Odds`` market per event (never assume ``markets[0]``).
* Return the best lay price per runner: lowest ``decimal-odds`` where
  ``side == 'lay'`` and ``available-amount > 0``.

This module is transport-only. It knows nothing about the portal database,
matching, or persistence.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Optional

from matchbook.client import MatchbookClient as SDKClient
from matchbook.markets.resources import Event

logger = logging.getLogger("odds_connector_matchbook.client")

MATCH_ODDS_NAME = "Match Odds"
FOOTBALL_SPORT_ID = 15


@dataclass(frozen=True)
class RunnerLayPrice:
    """Best usable lay price for one runner in one Matchbook event."""

    event_id: int
    event_name: str
    event_start: str  # ISO-8601 UTC from Matchbook
    market_name: str
    runner_id: int
    runner_name: str
    lay_odds: float
    available_size: float


@dataclass(frozen=True)
class MatchbookEventLayPrices:
    """All usable lay prices for one Matchbook event."""

    event_id: int
    event_name: str
    event_start: str
    runners: list[RunnerLayPrice]


def build_client(
    base_url: Optional[str] = None,
    timeout: float = 30.0,
) -> SDKClient:
    """Build a ``matchbook-sdk`` client for the public price feed.

    Public prices need no session token / API key, so username/password are
    left unset. ``base_url`` overrides the production endpoint for tests.
    """
    return SDKClient(base_url=base_url, timeout=timeout)


def _best_lay(runner) -> Optional[RunnerLayPrice] | None:  # type: ignore[valid-type]
    """Return the best usable lay price for a runner, or ``None`` if none."""

    lays = [
        p
        for p in (runner.prices or [])
        if p.side == "lay"
        and (p.available_amount or 0) > 0
        and p.decimal_odds is not None
        and p.decimal_odds > 1
    ]
    if not lays:
        return None
    best = min(lays, key=lambda p: p.decimal_odds)
    return best


def fetch_football_lay_prices(
    client: SDKClient,
    *,
    sport_id: int = FOOTBALL_SPORT_ID,
    states: tuple[str, ...] = ("open",),
    per_page: int = 100,
) -> list[MatchbookEventLayPrices]:
    """Fetch open football events with prices and extract best lay per runner.

    Pages through the API's ``total`` using ``offset`` + ``per-page`` — one
    HTTP GET per page, never one per market. Returns events that have at least
    one runner with a usable lay price.
    """
    results: list[MatchbookEventLayPrices] = []
    offset = 0

    while True:
        response = client.get_events(
            sport_ids=[sport_id],
            states=list(states),
            include_prices=True,
            per_page=per_page,
            offset=offset,
        )

        events = response.events or []
        logger.info(
            "Fetched page offset=%s per_page=%s: %s events (total=%s)",
            offset,
            per_page,
            len(events),
            response.total,
        )

        for event in events:
            event_prices = _extract_event_lay_prices(event)
            if event_prices.runners:
                results.append(event_prices)

        total = response.total or 0
        offset += len(events)
        if offset >= total or not events:
            break

    logger.info(
        "Fetched %s events with at least one usable lay price",
        len(results),
    )
    return results


def _extract_event_lay_prices(event: Event) -> MatchbookEventLayPrices:
    """Extract best lay prices for every runner in the ``Match Odds`` market."""

    match_odds = None
    for market in event.markets or []:
        if market.name == MATCH_ODDS_NAME:
            match_odds = market
            break
    if match_odds is None:
        return MatchbookEventLayPrices(
            event_id=event.id,
            event_name=event.name,
            event_start=(event.start.isoformat() if event.start else ""),
            runners=[],
        )

    runners: list[RunnerLayPrice] = []
    for runner in match_odds.runners or []:
        best = _best_lay(runner)
        if best is None:
            continue
        runners.append(
            RunnerLayPrice(
                event_id=event.id,
                event_name=event.name,
                event_start=(event.start.isoformat() if event.start else ""),
                market_name=match_odds.name,
                runner_id=runner.id,
                runner_name=runner.name,
                lay_odds=float(best.decimal_odds),
                available_size=float(best.available_amount or 0),
            )
        )

    return MatchbookEventLayPrices(
        event_id=event.id,
        event_name=event.name,
        event_start=(event.start.isoformat() if event.start else ""),
        runners=runners,
    )
