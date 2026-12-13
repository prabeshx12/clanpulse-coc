"""Tests for app/cwl.py with a fake league group and fake league wars."""
from collections.abc import Iterator
from typing import Any

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.coc_client import NotFoundError
from app.collector import sync_members
from app.cwl import ENDED, NOT_OURS, collect_cwl, our_side
from app.db import init_db, make_engine, make_session_factory
from app.models import War, WarAttack
from tests.test_collector import LATER, NOW, clan_payload

US = "#US"


@pytest.fixture
def session() -> Iterator[Session]:
    engine = make_engine("sqlite:///:memory:")
    init_db(engine)
    with make_session_factory(engine)() as s:
        sync_members(s, clan_payload(("#A", "alice", "member"), ("#B", "bob", "member")), NOW)
        s.commit()
        yield s


def side(tag: str, members: list[dict[str, Any]] | None = None, stars: int = 0) -> dict[str, Any]:
    return {"tag": tag, "name": f"clan {tag}", "stars": stars,
            "destructionPercentage": 50.0, "members": members or []}


def our_members(alice_attacks: int = 0) -> list[dict[str, Any]]:
    """Alice and bob, CWL style: 1 attack each at most."""
    attacks = [{"attackerTag": "#A", "defenderTag": "#E1", "stars": 3,
                "destructionPercentage": 100, "order": 1, "duration": 80}][:alice_attacks]
    return [
        {"tag": "#A", "name": "alice", "townhallLevel": 15, "mapPosition": 1, "attacks": attacks},
        {"tag": "#B", "name": "bob", "townhallLevel": 14, "mapPosition": 2},
    ]


def cwl_war(clan: dict[str, Any], opponent: dict[str, Any], day: int, state: str = "inWar") -> dict[str, Any]:
    """A /clanwarleagues/wars/{tag} payload. Note: no attacksPerMember in CWL."""
    return {
        "state": state, "teamSize": 15,
        "preparationStartTime": f"202612{day - 1:02d}T080000.000Z",
        "startTime": f"202612{day:02d}T080000.000Z",
        "endTime": f"202612{day + 1:02d}T080000.000Z",
        "clan": clan, "opponent": opponent,
    }


class FakeLeague:
    """Serves a league group and wars by tag, and records which war tags were fetched."""

    def __init__(self, rounds: list[list[str]], wars: dict[str, dict[str, Any]]) -> None:
        self.rounds, self.wars, self.fetched = rounds, wars, []

    def get_league_group(self, clan_tag: str) -> dict[str, Any]:
        return {"state": "inWar", "season": "2026-12",
                "rounds": [{"warTags": tags} for tags in self.rounds]}

    def get_cwl_war(self, war_tag: str) -> dict[str, Any]:
        self.fetched.append(war_tag)
        return self.wars[war_tag]


def two_round_league(round1_state: str = "warEnded") -> FakeLeague:
    """Round 1: we're the 'opponent' in #R1B. Round 2: we're 'clan' in #R2A. Round 3: not started."""
    return FakeLeague(
        rounds=[["#R1A", "#R1B"], ["#R2A", "#R2B"], ["#0", "#0"]],
        wars={
            "#R1A": cwl_war(side("#X"), side("#Y"), 3, round1_state),
            "#R1B": cwl_war(side("#Z", stars=2), side(US, our_members(1), stars=3), 3, round1_state),
            "#R2A": cwl_war(side(US, our_members()), side("#W"), 5),
            "#R2B": cwl_war(side("#V"), side("#T"), 5),
        },
    )


def test_our_side_swaps_when_we_are_opponent() -> None:
    war = cwl_war(side("#Z"), side(US), 3)
    swapped = our_side(war, US)
    assert swapped["clan"]["tag"] == US and swapped["opponent"]["tag"] == "#Z"
    assert our_side(war, "#NOPE") is None
    assert our_side(cwl_war(side(US), side("#Z"), 3), US)["clan"]["tag"] == US


def test_collects_our_war_from_each_started_round(session: Session) -> None:
    wars = collect_cwl(two_round_league(), session, US, now=LATER)

    assert [w.opponent_tag for w in wars] == ["#Z", "#W"]   # sides swapped in round 1
    r1 = wars[0]
    assert r1.is_cwl and r1.attacks_per_member == 1 and r1.team_size == 15
    assert (r1.clan_stars, r1.opponent_stars, r1.result) == (3, 2, "win")
    assert [a.attacker_tag for a in r1.attacks] == ["#A"]   # our attacks, from the swapped side
    assert session.scalar(select(func.count()).select_from(War)) == 2


def test_cache_skips_other_clans_and_ended_wars(session: Session) -> None:
    league, cache = two_round_league(), {}
    collect_cwl(league, session, US, cache, now=LATER)
    assert league.fetched == ["#R1A", "#R1B", "#R2A"]        # stops at our war each round
    assert cache == {"#R1A": NOT_OURS, "#R1B": ENDED}

    league.fetched.clear()
    collect_cwl(league, session, US, cache, now=LATER)
    assert league.fetched == ["#R2A"]                        # only our war in progress


def test_repolling_never_duplicates(session: Session) -> None:
    league = two_round_league(round1_state="inWar")
    for _ in range(3):
        collect_cwl(league, session, US, now=LATER)
    assert session.scalar(select(func.count()).select_from(War)) == 2
    assert session.scalar(select(func.count()).select_from(WarAttack)) == 1


def test_not_in_cwl_does_nothing(session: Session) -> None:
    class NotInCwl:
        def get_league_group(self, clan_tag: str) -> dict[str, Any]:
            raise NotFoundError(404, "notFound", "not in a league group")

        def get_cwl_war(self, war_tag: str) -> dict[str, Any]:
            raise AssertionError("should not be called")

    assert collect_cwl(NotInCwl(), session, US) == []
    assert session.scalar(select(func.count()).select_from(War)) == 0
