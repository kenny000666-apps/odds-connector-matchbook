"""Tests for the Matchbook lay-price connector (no DB, no network)."""

from datetime import datetime, timedelta, timezone

from matcher import (
    match_all,
    match_event,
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
        self._rows = self.conn._rows_for(sql)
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

    def cursor(self, row_factory=None):
        return FakeCursor(self)

    def _rows_for(self, sql):
        sql = (sql or "")
        if " FROM exchanges" in sql:
            return self.exchanges_rows
        if "selections" in sql:
            rows = []
            for sel_list in self.selections_by_event.values():
                rows.extend(sel_list)
            return rows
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
    selections_by_event = {
        1: [
            {"id": 10, "name": "Man City", "market": "Match Odds"},
            {"id": 11, "name": "Fulham", "market": "Match Odds"},
        ],
    }

    conn = FakeConn(exchanges_rows=[], events_rows=[], selections_by_event=selections_by_event)

    results = match_all(mb_events, conn, candidates=candidates)
    assert len(results) == 2

    matched_event = results[0]
    assert matched_event.portal_event is not None
    assert matched_event.portal_event.id == 1
    assert len(matched_event.matched_runners) == 2
    assert matched_event.matched_runners[0].selection_id == 10
    assert matched_event.matched_runners[0].lay_odds == 1.95
    assert matched_event.matched_runners[1].selection_id == 11
    assert matched_event.matched_runners[1].lay_odds == 4.50
    assert matched_event.unmatched_runners == []

    unmatched_event = results[1]
    assert unmatched_event.portal_event is None
    assert unmatched_event.unmatched_runners == ["No Portal Event FC"]
