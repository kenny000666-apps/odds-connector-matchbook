"""Tests for the Matchbook lay-price connector (no DB, no network)."""

from datetime import datetime, timedelta, timezone

from matcher import (
    match_all,
    match_event,
    match_runners,
    normalise_name,
    parse_iso_utc,
    PortalEvent,
    PortalSelection,
)
from matchbook_client import RunnerLayPrice, MatchbookEventLayPrices
from store import FixtureWrite, LayOddsRow, resolve_exchange_id


class FakeCursor:
    """Minimal stand-in for a psycopg cursor returning dict rows."""

    def __init__(self, conn):
        self._rows = []
        self._index = 0
        self.conn = conn

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        if self.conn is not None:
            self.conn.last_sql = sql
            self.conn.last_params = params
        self._rows = self.conn._rows_for(sql, params)
        self._index = 0
        return None

    def fetchone(self):
        if self._index < len(self._rows):
            row = self._rows[self._index]
            self._index += 1
            return row
        return None

    def fetchall(self):
        return list(self._rows)


class FakeConn:
    """Minimal stand-in for a psycopg connection.

    Routes cursor results by SQL content so both exchange lookups and
    selection lookups work in the same connection object.
    """

    def __init__(self, exchanges_rows, events_rows, selections_by_event):
        self.exchanges_rows = exchanges_rows
        self.events_rows = events_rows
        self.selections_by_event = selections_by_event
        self.committed = False
        self.last_sql = None
        self.last_params = None

    def cursor(self, row_factory=None):
        return FakeCursor(self)

    def _rows_for(self, sql, params=None):
        sql = (sql or "")
        if " FROM exchanges" in sql:
            return self.exchanges_rows
        if "FROM selections" in sql:
            # params are (event_id, market)
            event_id = params[0] if params else None
            return list(self.selections_by_event.get(event_id, []))
        if "events" in sql:
            return self.events_rows
        return []

    def commit(self):
        self.committed = True


def test_normalise_name():
    assert normalise_name("Man City v Fulham") == "man city v fulham"
    assert normalise_name("FC Bayern München vs. Paderborn!") == "fc bayern münchen vs paderborn"
    assert normalise_name("  Club   Brugge  vs  SK  Beveren  ") == "club brugge vs sk beveren"
    assert normalise_name("") == ""


def test_parse_iso_utc():
    dt = parse_iso_utc("2026-12-04T19:30:00.000Z")
    assert dt is not None
    assert dt.tzinfo is not None
    assert dt.hour == 19 and dt.minute == 30

    naive = parse_iso_utc("2026-12-04T19:30:00")
    assert naive is not None
    assert naive.tzinfo is not None


def test_match_event_name_and_time():
    mb_start = "2026-12-04T19:30:00.000Z"
    candidates = [
        PortalEvent(
            id=1, external_id="eng/pl/man-city-v-fulham/winner",
            name="Man City v Fulham",
            start_time=datetime(2026, 12, 4, 19, 30, tzinfo=timezone.utc),
            normalised_name="man city v fulham",
        ),
        PortalEvent(
            id=2, external_id="eng/pl/other-v-other/winner",
            name="Other v Other",
            start_time=datetime(2026, 12, 4, 20, 0, tzinfo=timezone.utc),
            normalised_name="other v other",
        ),
    ]

    matched = match_event("Man City v Fulham", mb_start, candidates)
    assert matched is not None
    assert matched.id == 1

    # Outside ±15 min window -> no match
    far = match_event("Man City v Fulham", "2026-12-04T20:00:00Z", candidates)
    assert far is None

    # Different name -> no match
    nomatch = match_event("Totally Different", mb_start, candidates)
    assert nomatch is None


def test_match_event_punctuation_tolerance():
    candidates = [
        PortalEvent(
            id=9, external_id="x/y/z/winner",
            name="FC Bayern München vs Paderborn",
            start_time=datetime(2026, 12, 4, 19, 30, tzinfo=timezone.utc),
            normalised_name="fc bayern münchen vs paderborn",
        ),
    ]
    matched = match_event("FC Bayern München vs. Paderborn!", "2026-12-04T19:30:00Z", candidates)
    assert matched is not None and matched.id == 9


def test_resolve_exchange_id_error():
    conn = FakeConn(exchanges_rows=[], events_rows=[], selections_by_event={})
    try:
        resolve_exchange_id(conn, code="matchbook")
        assert False, "expected ValueError"
    except ValueError as exc:
        assert "matchbook" in str(exc)


def test_store_uses_matchbook_source():
    # FixtureWrite rows carry source='matchbook' by default via LayOddsRow
    row = LayOddsRow(selection_id=42, lay_odds=1.95, available_size=100.0)
    assert row.source == "matchbook"
    fw = FixtureWrite(event_id=7, event_name="Man City v Fulham", rows=[row])
    assert len(fw.rows) == 1


def test_match_runners_maps_team_names_to_portal_1x2_roles():
    # Portal event is Fulham (home) v Brentford (away); portal selections are 1X2 roles.
    portal_event = PortalEvent(
        id=55,
        external_id="eng/pl/fulham-v-brentford/winner",
        name="Fulham v Brentford",
        start_time=datetime(2026, 12, 6, 15, 0, tzinfo=timezone.utc),
        normalised_name="fulham v brentford",
    )
    selections_by_event = {
        55: [
            {"id": 501, "name": "Home", "market": "1x2"},
            {"id": 502, "name": "Draw", "market": "1x2"},
            {"id": 503, "name": "Away", "market": "1x2"},
        ]
    }
    conn = FakeConn(exchanges_rows=[], events_rows=[], selections_by_event=selections_by_event)

    mb_runners = [
        RunnerLayPrice(9001, "Fulham v Brentford", "2026-12-06T15:00:00Z", "Match Odds", 1, "Fulham", 2.10, 120.0),
        RunnerLayPrice(9001, "Fulham v Brentford", "2026-12-06T15:00:00Z", "Match Odds", 2, "Brentford", 3.40, 80.0),
        RunnerLayPrice(9001, "Fulham v Brentford", "2026-12-06T15:00:00Z", "Match Odds", 3, "Draw", 3.60, 60.0),
    ]

    matched, unmatched, reason = match_runners(mb_runners, portal_event, conn)

    assert unmatched == []
    assert reason is None
    by_sel = {r.selection_id: r for r in matched}
    # Fulham is home team in portal event name => maps to Home selection
    assert by_sel[501].selection_name == "Home"
    assert by_sel[501].lay_odds == 2.10
    # Brentford is away team => maps to Away selection
    assert by_sel[503].selection_name == "Away"
    assert by_sel[503].lay_odds == 3.40
    # Draw runner maps to Draw selection
    assert by_sel[502].selection_name == "Draw"
    assert by_sel[502].lay_odds == 3.60


def test_match_runners_unmatched_or_ambiguous_runner_is_not_written():
    portal_event = PortalEvent(
        id=55,
        external_id="eng/pl/fulham-v-brentford/winner",
        name="Fulham v Brentford",
        start_time=datetime(2026, 12, 6, 15, 0, tzinfo=timezone.utc),
        normalised_name="fulham v brentford",
    )
    selections_by_event = {
        55: [
            {"id": 501, "name": "Home", "market": "1x2"},
            {"id": 502, "name": "Draw", "market": "1x2"},
            {"id": 503, "name": "Away", "market": "1x2"},
        ]
    }
    conn = FakeConn(exchanges_rows=[], events_rows=[], selections_by_event=selections_by_event)

    # "Leeds" does not correspond to home/away/draw for this event -> unmatched, no write.
    mb_runners = [
        RunnerLayPrice(9001, "Fulham v Brentford", "2026-12-06T15:00:00Z", "Match Odds", 1, "Fulham", 2.10, 120.0),
        RunnerLayPrice(9001, "Fulham v Brentford", "2026-12-06T15:00:00Z", "Match Odds", 9, "Leeds", 5.00, 10.0),
    ]

    matched, unmatched, reason = match_runners(mb_runners, portal_event, conn)

    assert [r.selection_id for r in matched] == [501]  # only safe Fulham/Home mapping written
    assert unmatched == ["Leeds"]
    assert reason is not None
    assert "Leeds" in reason


def test_match_all_structure():
    # Synthetic Matchbook events with lay prices
    mb_events = [
        MatchbookEventLayPrices(
            event_id=1001,
            event_name="Man City v Fulham",
            event_start="2026-12-04T19:30:00.000Z",
            runners=[
                RunnerLayPrice(
                    event_id=1001, event_name="Man City v Fulham",
                    event_start="2026-12-04T19:30:00.000Z",
                    market_name="Match Odds", runner_id=1, runner_name="Man City",
                    lay_odds=1.95, available_size=100.0,
                ),
                RunnerLayPrice(
                    event_id=1001, event_name="Man City v Fulham",
                    event_start="2026-12-04T19:30:00.000Z",
                    market_name="Match Odds", runner_id=2, runner_name="Fulham",
                    lay_odds=4.50, available_size=50.0,
                ),
                RunnerLayPrice(
                    event_id=1001, event_name="Man City v Fulham",
                    event_start="2026-12-04T19:30:00.000Z",
                    market_name="Match Odds", runner_id=3, runner_name="Draw",
                    lay_odds=3.80, available_size=30.0,
                ),
            ],
        ),
        MatchbookEventLayPrices(
            event_id=1002,
            event_name="No Portal Event FC v Unknown XI",
            event_start="2026-12-05T12:00:00.000Z",
            runners=[
                RunnerLayPrice(
                    event_id=1002, event_name="No Portal Event FC v Unknown XI",
                    event_start="2026-12-05T12:00:00.000Z",
                    market_name="Match Odds", runner_id=3, runner_name="No Portal Event FC",
                    lay_odds=2.00, available_size=10.0,
                ),
            ],
        ),
    ]

    candidates = [
        PortalEvent(
            id=1, external_id="eng/pl/man-city-v-fulham/winner",
            name="Man City v Fulham",
            start_time=datetime(2026, 12, 4, 19, 30, tzinfo=timezone.utc),
            normalised_name="man city v fulham",
        ),
    ]
    # Portal football selections are 1X2 role rows (Home/Draw/Away), not team names.
    selections_by_event = {
        1: [
            {"id": 10, "name": "Home", "market": "1x2"},
            {"id": 11, "name": "Draw", "market": "1x2"},
            {"id": 12, "name": "Away", "market": "1x2"},
        ],
    }

    conn = FakeConn(exchanges_rows=[], events_rows=[], selections_by_event=selections_by_event)

    results = match_all(mb_events, conn, candidates=candidates)
    assert len(results) == 2

    matched_event = results[0]
    assert matched_event.portal_event is not None
    assert matched_event.portal_event.id == 1
    assert len(matched_event.matched_runners) == 3
    by_sel = {r.selection_id: r for r in matched_event.matched_runners}
    assert by_sel[10].selection_name == "Home"
    assert by_sel[10].lay_odds == 1.95
    assert by_sel[12].selection_name == "Away"
    assert by_sel[12].lay_odds == 4.50
    assert by_sel[11].selection_name == "Draw"
    assert by_sel[11].lay_odds == 3.80
    assert matched_event.unmatched_runners == []
    assert matched_event.rejection_reason is None

    unmatched_event = results[1]
    assert unmatched_event.portal_event is None
    assert unmatched_event.unmatched_runners == ["No Portal Event FC"]
