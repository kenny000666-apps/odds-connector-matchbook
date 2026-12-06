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

# Portal football 1X2 selections are stored as outcome roles (Home/Draw/Away).
PORTAL_1X2_MARKET = "1x2"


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
    rejection_reason: Optional[str] = None


def normalise_name(name: str) -> str:
    """Lowercase, strip punctuation, collapse whitespace.

    Keeps unicode letters/digits (e.g. ``München``) so accented names still
    match; only punctuation and underscores are removed.
    """
    name = name.lower()
    name = re.sub(r"[^\w\s]|_", " ", name, flags=re.UNICODE)
    name = re.sub(r"\s+", " ", name).strip()
    return name


_VERSUS_RE = re.compile(r"\b(?:vs|v)\b", flags=re.UNICODE)
_DRAW_TOKENS = {"draw", "the draw", "tie", "x"}


def normalise_event_name(name: str) -> str:
    """Normalise event names for matching, canonicalising versus tokens.

    Matchbook and portal feeds may spell the same fixture as "Fulham v Brentford"
    or "Fulham vs Brentford". Canonicalising the versus token makes the
    comparison deterministic without loosening the time safety check.
    """
    norm = normalise_name(name)
    norm = _VERSUS_RE.sub("v", norm)
    norm = re.sub(r"\s+", " ", norm).strip()
    return norm


def parse_event_teams(name: str) -> tuple[str, str] | None:
    """Parse a football 1X2 event name into (home, away) normalised names.

    Supports common separators used by Matchbook/portal feeds: "v"/"vs" and
    " - ". Returns None when the split is missing or ambiguous.
    """
    raw = str(name or "").strip()
    if not raw:
        return None

    # Prefer explicit versus tokens. This avoids splitting club names containing
    # hyphens and keeps the parse deterministic.
    versus = re.split(r"\s+(?:vs?\.?|VS?\.?)\s+", raw)
    if len(versus) == 2:
        home, away = normalise_name(versus[0]), normalise_name(versus[1])
        if home and away and home != away:
            return (home, away)
        return None

    # Fallback: spaced dash separator.
    dashed = re.split(r"\s+-\s+", raw)
    if len(dashed) == 2:
        home, away = normalise_name(dashed[0]), normalise_name(dashed[1])
        if home and away and home != away:
            return (home, away)
    return None


def is_draw_runner(name: str) -> bool:
    """Return True for the exchange's draw runner."""
    return normalise_name(name) in _DRAW_TOKENS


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
    market: str = "1x2",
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

    Requires a safe event identity match AND start_time within ±15 minutes.
    Identity is accepted when either:
    - normalised event names are equal (with versus-token canonicalisation), or
    - both event names parse to the same home/away team pair.

    Returns the matched ``PortalEvent`` or ``None``.
    """
    mb_norm = normalise_event_name(mb_event_name)
    mb_teams = parse_event_teams(mb_event_name)
    mb_start_dt = parse_iso_utc(mb_start)
    if mb_start_dt is None:
        logger.warning("Could not parse Matchbook start '%s' for '%s'", mb_start, mb_event_name)
        return None

    tolerance = timedelta(minutes=START_TOLERANCE_MINUTES)
    matches: list[tuple[timedelta, PortalEvent]] = []

    for cand in candidates:
        if cand.start_time is None:
            continue
        delta = abs(cand.start_time - mb_start_dt)
        if delta > tolerance:
            continue

        cand_norm = normalise_event_name(cand.name)
        cand_teams = parse_event_teams(cand.name)
        same_name = cand_norm == mb_norm
        same_teams = mb_teams is not None and cand_teams is not None and cand_teams == mb_teams
        if same_name or same_teams:
            matches.append((delta, cand))

    if not matches:
        return None

    # Deterministic ambiguity guard: if multiple different portal events qualify,
    # refuse to guess.
    distinct_ids = {cand.id for _, cand in matches}
    if len(distinct_ids) > 1:
        logger.warning(
            "Ambiguous event match for '%s' start=%s; candidates=%s",
            mb_event_name,
            mb_start,
            [(cand.id, cand.name, str(delta)) for delta, cand in sorted(matches, key=lambda x: (x[0], x[1].id))],
        )
        return None

    best_delta, best = min(matches, key=lambda item: (item[0], item[1].id))
    logger.debug(
        "Matched event '%s' -> portal event %s '%s' (delta=%s)",
        mb_event_name,
        best.id,
        best.name,
        best_delta,
    )
    return best


def _selection_by_role(selections: list[PortalSelection]) -> dict[str, PortalSelection] | None:
    """Return Home/Draw/Away selections when uniquely present."""
    roles = {"home": [], "draw": [], "away": []}
    for sel in selections:
        key = sel.normalised_name
        if key in roles:
            roles[key].append(sel)

    resolved: dict[str, PortalSelection] = {}
    for role, matches in roles.items():
        if len(matches) != 1:
            logger.warning(
                "Portal selections for 1x2 market are missing/ambiguous for role '%s' (count=%s)",
                role,
                len(matches),
            )
            return None
        resolved[role] = matches[0]
    return resolved


def match_runners(
    mb_runners: list,
    portal_event: PortalEvent,
    conn: psycopg.Connection,
) -> tuple[list[MatchedRunner], list[str], Optional[str]]:
    """Match Matchbook runners onto portal 1X2 selections.

    Mapping rule (deterministic, uses portal event identity):
    - parse the portal event name into home/away team names
    - map Matchbook runner == home team -> portal selection ``Home``
    - map Matchbook runner == away team -> portal selection ``Away``
    - map Matchbook draw runner (Draw/The Draw/Tie/X) -> portal selection ``Draw``

    The portal stores 1X2 outcomes as role selections (Home/Draw/Away), not as
    team-named selections, so exchange runner names must be mapped via the
    event's team identity rather than by direct name equality.

    Returns (matched_runners, unmatched_runner_names, rejection_reason).
    Unmatched/ambiguous runners are never written.
    """
    selections = load_selections_for_event(conn, portal_event.id, market="1x2")
    roles = _selection_by_role(selections)
    if roles is None:
        reason = "portal 1x2 Home/Draw/Away selections missing or ambiguous"
        logger.warning(
            "Rejecting event %s '%s': %s",
            portal_event.id,
            portal_event.name,
            reason,
        )
        return [], [r.runner_name for r in mb_runners], reason

    teams = parse_event_teams(portal_event.name)
    if teams is None:
        reason = "portal event name could not be parsed into home/away teams"
        logger.warning(
            "Rejecting event %s '%s': %s",
            portal_event.id,
            portal_event.name,
            reason,
        )
        return [], [r.runner_name for r in mb_runners], reason
    home_team, away_team = teams

    matched: list[MatchedRunner] = []
    unmatched: list[str] = []
    used_selection_ids: set[int] = set()

    for r in mb_runners:
        runner_norm = normalise_name(r.runner_name)
        role: str | None = None

        if is_draw_runner(r.runner_name):
            role = "draw"
        else:
            is_home = runner_norm == home_team
            is_away = runner_norm == away_team
            if is_home and is_away:
                logger.warning(
                    "Ambiguous runner '%s' matches both home and away for portal event %s '%s'",
                    r.runner_name,
                    portal_event.id,
                    portal_event.name,
                )
                unmatched.append(r.runner_name)
                continue
            if is_home:
                role = "home"
            elif is_away:
                role = "away"

        if role is None:
            unmatched.append(r.runner_name)
            logger.warning(
                "Runner '%s' (event %s) did not match home/away/draw for portal event %s '%s' (home=%s away=%s)",
                r.runner_name,
                r.event_id,
                portal_event.id,
                portal_event.name,
                home_team,
                away_team,
            )
            continue

        sel = roles[role]
        if sel.id in used_selection_ids:
            # Two runners mapped to same outcome - unsafe.
            logger.warning(
                "Ambiguous runner mapping: selection %s (%s) already used for portal event %s '%s'; rejecting runner '%s'",
                sel.id,
                sel.name,
                portal_event.id,
                portal_event.name,
                r.runner_name,
            )
            unmatched.append(r.runner_name)
            continue

        used_selection_ids.add(sel.id)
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

    reason = None
    if unmatched:
        reason = f"unmatched runners: {unmatched}"
    return matched, unmatched, reason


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
            reason = "no unique portal event match within ±15 minutes"
            results.append(
                MatchResult(
                    event_id=ep.event_id,
                    event_name=ep.event_name,
                    portal_event=None,
                    matched_runners=[],
                    unmatched_runners=[r.runner_name for r in ep.runners],
                    rejection_reason=reason,
                )
            )
            logger.warning(
                "Event '%s' (start=%s) did not match any portal event: %s",
                ep.event_name,
                ep.event_start,
                reason,
            )
            continue

        matched, unmatched, reason = match_runners(ep.runners, portal_event, conn)
        results.append(
            MatchResult(
                event_id=ep.event_id,
                event_name=ep.event_name,
                portal_event=portal_event,
                matched_runners=matched,
                unmatched_runners=unmatched,
                rejection_reason=reason,
            )
        )
        if reason:
            logger.warning(
                "Event '%s' -> portal event %s: %s matched, %s unmatched runners (%s)",
                ep.event_name,
                portal_event.id,
                len(matched),
                len(unmatched),
                reason,
            )
        else:
            logger.info(
                "Event '%s' -> portal event %s: %s matched, %s unmatched runners",
                ep.event_name,
                portal_event.id,
                len(matched),
                len(unmatched),
            )

    return results
