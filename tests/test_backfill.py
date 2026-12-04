"""Tests for app/backfill.py with fake war log pages and an in-memory database."""
from collections.abc import Iterator
from datetime import datetime
from typing import Any

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.backfill import backfill, iter_war_log
from app.db import init_db, make_engine, make_session_factory
from app.models import War


@pytest.fixture
def session() -> Iterator[Session]:
    """A fresh empty database for every test."""
    engine = make_engine("sqlite:///:memory:")
    init_db(engine)
    with make_session_factory(engine)() as s:
        yield s


def entry(opponent_tag: str, end: str, result: str | None = "win") -> dict[str, Any]:
    """One /warlog item, shaped like the real ones."""
    return {
        "result": result, "endTime": end, "teamSize": 15, "attacksPerMember": 2,
        "clan": {"tag": "#US", "stars": 35, "destructionPercentage": 85.2},
        "opponent": {"tag": opponent_tag, "name": f"clan {opponent_tag}",
                     "stars": 30, "destructionPercentage": 80.0},
    }


# The CWL week summary: no opponent tag, no result.
CWL_SUMMARY = {
    "result": None, "endTime": "20261109T200923.000Z", "teamSize": 15,
    "clan": {"tag": "#US", "stars": 251, "destructionPercentage": 555.2},
    "opponent": {"clanLevel": 0, "stars": 228, "destructionPercentage": 0.0},
}


class FakeWarLog:
    """Serves the given pages in order, with an `after` cursor on all but the last."""

    def __init__(self, *pages: list[dict[str, Any]]) -> None:
        self.pages, self.calls = pages, []

    def get_war_log(self, clan_tag: str, limit: int | None = None, after: str | None = None) -> dict[str, Any]:
        self.calls.append(after)
        index = int(after) if after else 0
        paging = {"cursors": {"after": str(index + 1)}} if index + 1 < len(self.pages) else {"cursors": {}}
        return {"items": self.pages[index], "paging": paging}


def count_wars(session: Session) -> int:
    return session.scalar(select(func.count()).select_from(War))


def test_iter_war_log_follows_cursor_until_last_page() -> None:
    source = FakeWarLog([entry("#A", "20261124T183058.000Z")], [entry("#B", "20261120T164836.000Z")])
    tags = [e["opponent"]["tag"] for e in iter_war_log(source, "#US")]

    assert tags == ["#A", "#B"]
    assert source.calls == [None, "1"]              # first page, then the cursor


def test_iter_war_log_stops_at_max_pages() -> None:
    source = FakeWarLog(*[[entry(f"#{i}", "20261124T183058.000Z")] for i in range(5)])
    assert len(list(iter_war_log(source, "#US", max_pages=2))) == 2


def test_backfill_adds_wars_and_skips_cwl_summary(session: Session) -> None:
    source = FakeWarLog([entry("#A", "20261124T183058.000Z"), CWL_SUMMARY, entry("#B", "20261120T164836.000Z", "lose")])
    counts = backfill(source, session, "#US")

    assert counts == {"added": 2, "skipped": 1}
    war = session.scalars(select(War).where(War.opponent_tag == "#A")).one()
    assert war.result == "win"
    assert war.start_time == datetime(2026, 11, 23, 18, 30, 58)   # end - 24h
    assert war.preparation_start_time is None
    assert war.participants == []                   # the war log has no lineup


def test_backfill_twice_never_duplicates(session: Session) -> None:
    source = FakeWarLog([entry("#A", "20261124T183058.000Z")])
    backfill(source, session, "#US")
    counts = backfill(source, session, "#US")

    assert counts == {"exists": 1}
    assert count_wars(session) == 1


def test_backfill_matches_live_war_despite_one_second_difference(session: Session) -> None:
    """The collector stored this war with endTime ...057; the war log says ...058."""
    live = War(
        opponent_tag="#A", opponent_name="clan #A", team_size=10, attacks_per_member=2,
        preparation_start_time=datetime(2026, 11, 22, 19, 30, 57),
        start_time=datetime(2026, 11, 23, 18, 30, 57), end_time=datetime(2026, 11, 24, 18, 30, 57),
        state="warEnded", result=None, clan_stars=29,
    )
    session.add(live)
    session.commit()

    counts = backfill(FakeWarLog([entry("#A", "20261124T183058.000Z")]), session, "#US")

    assert counts == {"exists": 1}
    assert count_wars(session) == 1
    assert live.result == "win"                     # missing result filled in
    assert live.clan_stars == 29                    # live data not overwritten
