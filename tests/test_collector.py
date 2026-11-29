"""Tests for app/collector.py with hand-built API payloads and an in-memory database."""
from collections.abc import Iterator
from datetime import datetime
from typing import Any

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.collector import collect, parse_coc_time, sync_members, upsert_war
from app.db import init_db, make_engine, make_session_factory
from app.models import Member, War, WarParticipant

NOW = datetime(2026, 11, 23, 12, 0)
LATER = datetime(2026, 11, 23, 20, 0)


@pytest.fixture
def session() -> Iterator[Session]:
    """A fresh empty database for every test."""
    engine = make_engine("sqlite:///:memory:")
    init_db(engine)
    with make_session_factory(engine)() as s:
        yield s


def clan_payload(*members: tuple[str, str, str]) -> dict[str, Any]:
    """A /clans/{tag} payload with (tag, name, role) members."""
    return {"memberList": [
        {"tag": t, "name": n, "role": r, "townHallLevel": 15} for t, n, r in members
    ]}


def war_member(tag: str, name: str, pos: int, attacks: int = 0) -> dict[str, Any]:
    return {
        "tag": tag, "name": name, "townhallLevel": 15, "mapPosition": pos,
        "attacks": [{"order": i} for i in range(attacks)],
    }


def war_payload(state: str = "preparation", stars: int = 0, alice_attacks: int = 0) -> dict[str, Any]:
    """A /currentwar payload: alice and bob vs #OPP."""
    return {
        "state": state, "teamSize": 2, "attacksPerMember": 2,
        "preparationStartTime": "20261122T193057.000Z",
        "startTime": "20261123T183057.000Z",
        "endTime": "20261124T183057.000Z",
        "clan": {
            "tag": "#US", "stars": stars, "destructionPercentage": 50.0,
            "members": [war_member("#A", "alice", 1, alice_attacks), war_member("#B", "bob", 2)],
        },
        "opponent": {"tag": "#OPP", "name": "ouwe NL", "stars": 1, "destructionPercentage": 30.0},
    }


def count(session: Session, model: type) -> int:
    return session.scalar(select(func.count()).select_from(model))


def test_parse_coc_time() -> None:
    assert parse_coc_time("20261123T183057.000Z") == datetime(2026, 11, 23, 18, 30, 57)


def test_preparation_creates_war_and_lineup(session: Session) -> None:
    sync_members(session, clan_payload(("#A", "alice", "member"), ("#B", "bob", "admin")), NOW)
    war = upsert_war(session, war_payload(), NOW)
    session.commit()

    assert war is not None
    assert war.state == "preparation"
    assert war.start_time == datetime(2026, 11, 23, 18, 30, 57)
    assert sorted(p.member_tag for p in war.participants) == ["#A", "#B"]
    assert all(p.attacks_allowed == 2 for p in war.participants)


def test_repolling_updates_the_same_war(session: Session) -> None:
    sync_members(session, clan_payload(("#A", "alice", "member"), ("#B", "bob", "member")), NOW)
    upsert_war(session, war_payload("preparation"), NOW)
    session.commit()
    upsert_war(session, war_payload("inWar", stars=3, alice_attacks=1), LATER)
    session.commit()
    upsert_war(session, war_payload("warEnded", stars=5, alice_attacks=2), LATER)
    session.commit()

    war = session.scalars(select(War)).one()        # still one war, not three
    assert war.state == "warEnded"
    assert war.clan_stars == 5
    assert count(session, WarParticipant) == 2
    alice = session.get(WarParticipant, (war.id, "#A"))
    assert alice.attacks_used == 2


def test_not_in_war_stores_nothing(session: Session) -> None:
    assert upsert_war(session, {"state": "notInWar"}, NOW) is None
    assert count(session, War) == 0


def test_sync_members_updates_and_marks_leavers(session: Session) -> None:
    sync_members(session, clan_payload(("#A", "alice", "member"), ("#B", "bob", "member")), NOW)
    session.commit()
    sync_members(session, clan_payload(("#A", "alice", "admin")), LATER)  # bob left
    session.commit()

    alice, bob = session.get(Member, "#A"), session.get(Member, "#B")
    assert (alice.role, alice.in_clan, alice.first_seen, alice.last_seen) == ("admin", True, NOW, LATER)
    assert bob.in_clan is False


def test_war_member_missing_from_clan_is_created(session: Session) -> None:
    """Someone who left mid-war is still in the lineup, so they need a members row."""
    sync_members(session, clan_payload(("#A", "alice", "member")), NOW)
    war = upsert_war(session, war_payload(), NOW)
    session.commit()

    bob = session.get(Member, "#B")
    assert bob is not None and bob.in_clan is False
    assert len(war.participants) == 2


class FakeSource:
    """Stands in for CocClient: returns fixed payloads and records calls."""

    def __init__(self, clan: dict[str, Any], war: dict[str, Any]) -> None:
        self.clan, self.war, self.calls = clan, war, []

    def get_clan(self, clan_tag: str) -> dict[str, Any]:
        self.calls.append(("clan", clan_tag))
        return self.clan

    def get_current_war(self, clan_tag: str) -> dict[str, Any]:
        self.calls.append(("war", clan_tag))
        return self.war


def test_collect_runs_one_full_poll(session: Session) -> None:
    source = FakeSource(clan_payload(("#A", "alice", "member"), ("#B", "bob", "member")), war_payload("inWar"))
    war = collect(source, session, "#US", now=NOW)

    assert source.calls == [("clan", "#US"), ("war", "#US")]
    assert war is not None and war.state == "inWar"
    assert count(session, Member) == 2
