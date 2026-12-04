"""Event + runner name normalisation and matching against the portal DB.

Responsibilities
----------------
* Normalise names (lowercase, strip punctuation, collapse whitespace) for
  fuzzy-but-deterministic event and runner matching.
* Load portal ``events`` (within a start-time window) and ``selections``
  for those events.
* Match a Matchbook event onto a portal ``events`` row: normalised name
  equality AND ``start_time`` within ±15 minutes of Matchbook's ``start``.
* Match each runner onto ``selections`` within that event by normalised name
  equality.

This module never creates events or selections — it only matches onto
existing rows.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Optional

import psycopg

logger = logging.getLogger("odds_connector_matchbook.matcher")

START_TOLERANCE_MINUTES = 15

# Match Odds market name on the portal side (configurable via env if needed).
PORTAL_MATCH_ODDS_MARKET = "Match Odds"


@dataclass(frozen=True)
class PortalEvent:
    id: int
    external_id: str
    name: str
    start_time: Optional[datetime]
    normalised_name: str


@dataclass(frozen=True)
class PortalSelection:
    id: int
    name: str
    market: str
    normalised_name: str


@dataclass(frozen=True)
class MatchedRunner:
    """One runner matched onto a portal selection, with its lay price."""

    selection_id: int
    event_id: int
    event_name: str
    selection_name: str
    lay_odds: float
    available_size: float


@dataclass(frozen=True)
class MatchResult:
    """Outcome of matching one Matchbook event onto the portal."""

    event_id: int
    event_name: str
    portal_event: Optional[PortalEvent]
    matched_runners: list[MatchedRunner]
    unmatched_runners: list[str]  # runner names that could not be matched


def normalise_name(name: str) -> str:
    """Lowercase, strip punctuation, collapse whitespace.

    Keeps unicode letters/digits (e.g. ``München``) so accented names still
    match; only punctuation and underscores are removed.
    """
    name = name.lower()
    name = re.sub(r"[^\w\s]|_", " ", name, flags=re.UNICODE)
    name = re.sub(r"\s+", " ", name).strip()
    return name


def parse_iso_utc(value: str) -> Optional[datetime]:
    """Parse an ISO-8601 timestamp into an aware UTC datetime."""
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def load_candidate_events(
    conn: psycopg.Connection,
    *,
    sport_external_ids: list[str] | None = None,
) -> list[PortalEvent]:
    """Load upcoming portal events to match against.

    Only events whose ``start_time`` is within a reasonable window are loaded
    so each poll stays small. The start-time tolerance (±15 min) is applied
    per-event in :func:`match_event`.
    """
    sql = """
        SELECT id, external_id, name, start_time
        FROM events
        WHERE status = 'upcoming'
        ORDER BY start_time
    """
    params: tuple = ()
    if sport_external_ids:
        placeholders = ",".join("%s" for _ in sport_external_ids)
        sql += f" AND external_id LIKE ANY (ARRAY[{placeholders}])"
        params = tuple(sport_external_ids)

    with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
        cur.execute(sql, params)
        rows = cur.fetchall()

    events: list[PortalEvent] = []
    for row in rows:
        start = row["start_time"]
        if start is not None and start.tzinfo is None:
            start = start.replace(tzinfo=timezone.utc)
        events.append(
            PortalEvent(
                id=int(row["id"]),
                external_id=str(row["external_id"]),
                name=str(row["name"]),
                start_time=start,
                normalised_name=normalise_name(str(row["name"])),
            )
        )
    return events


def load_selections_for_event(
    conn: psycopg.Connection,
    event_id: int,
    *,
    market: str = PORTAL_MATCH_ODDS_MARKET,
) -> list[PortalSelection]:
    """Load selections within a portal event, optionally filtered by market."""
    sql = """
        SELECT id, name, market
        FROM selections
        WHERE event_id = %s
    """
    params: list = [event_id]
    if market:
        sql += " AND market = %s"
        params.append(market)

    with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
        cur.execute(sql, tuple(params))
        rows = cur.fetchall()

    return [
        PortalSelection(
            id=int(row["id"]),
            name=str(row["name"]),
            market=str(row["market"]),
            normalised_name=normalise_name(str(row["name"])),
        )
        for row in rows
    ]


def match_event(
    mb_event_name: str,
    mb_start: str,
    candidates: list[PortalEvent],
) -> Optional[PortalEvent]:
    """Match a Matchbook event onto a portal event.

    Requires normalised name equality AND start_time within ±15 minutes.
    Returns the matched ``PortalEvent`` or ``None``.
    """
    mb_norm = normalise_name(mb_event_name)
    mb_start_dt = parse_iso_utc(mb_start)
    if mb_start_dt is None:
        logger.warning("Could not parse Matchbook start '%s' for '%s'", mb_start, mb_event_name)
        return None

    tolerance = timedelta(minutes=START_TOLERANCE_MINUTES)
    best: Optional[PortalEvent] = None
    best_delta: Optional[timedelta] = None

    for cand in candidates:
        if cand.normalised_name != mb_norm:
            continue
        if cand.start_time is None:
            continue
        delta = abs(cand.start_time - mb_start_dt)
        if delta <= tolerance:
            if best_delta is None or delta < best_delta:
                best = cand
                best_delta = delta

    if best is not None:
        logger.debug(
            "Matched event '%s' -> portal event %s '%s' (delta=%s)",
            mb_event_name, best.id, best.name, best_delta,
        )
    return best


def match_runners(
    mb_runners: list,
    portal_event: PortalEvent,
    conn: psycopg.Connection,
) -> tuple[list[MatchedRunner], list[str]]:
    """Match Matchbook runners onto portal selections by normalised name.

    Returns (matched_runners, unmatched_runner_names).
    """
    selections = load_selections_for_event(conn, portal_event.id)
    selection_by_name = {s.normalised_name: s for s in selections}

    matched: list[MatchedRunner] = []
    unmatched: list[str] = []

    for r in mb_runners:
        norm = normalise_name(r.runner_name)
        sel = selection_by_name.get(norm)
        if sel is None:
            unmatched.append(r.runner_name)
            logger.debug(
                "Runner '%s' (event %s) unmatched on portal event %s",
                r.runner_name, r.event_id, portal_event.id,
            )
            continue
        matched.append(
            MatchedRunner(
                selection_id=sel.id,
                event_id=portal_event.id,
                event_name=portal_event.name,
                selection_name=sel.name,
                lay_odds=r.lay_odds,
                available_size=r.available_size,
            )
        )

    return matched, unmatched


def match_all(
    events_lay_prices: list,
    conn: psycopg.Connection,
    *,
    candidates: list[PortalEvent] | None = None,
) -> list[MatchResult]:
    """Match every Matchbook event onto the portal and its runners onto selections.

    Loads candidate portal events once, then matches each Matchbook event and
    each runner.
    """
    if candidates is None:
        candidates = load_candidate_events(conn)

    results: list[MatchResult] = []
    for ep in events_lay_prices:
        portal_event = match_event(ep.event_name, ep.event_start, candidates)
        if portal_event is None:
            results.append(
                MatchResult(
                    event_id=ep.event_id,
                    event_name=ep.event_name,
                    portal_event=None,
                    matched_runners=[],
                    unmatched_runners=[r.runner_name for r in ep.runners],
                )
            )
            logger.warning(
                "Event '%s' (start=%s) did not match any portal event",
                ep.event_name, ep.event_start,
            )
            continue

        matched, unmatched = match_runners(ep.runners, portal_event, conn)
        results.append(
            MatchResult(
                event_id=ep.event_id,
                event_name=ep.event_name,
                portal_event=portal_event,
                matched_runners=matched,
                unmatched_runners=unmatched,
            )
        )
        logger.info(
            "Event '%s' -> portal event %s: %s matched, %s unmatched runners",
            ep.event_name, portal_event.id, len(matched), len(unmatched),
        )

    return results
