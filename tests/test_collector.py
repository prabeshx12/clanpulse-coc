"""Tests for app/collector.py with hand-built API payloads and an in-memory database."""
from collections.abc import Iterator
from datetime import datetime
from typing import Any

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.collector import collect, parse_coc_time, sync_members, upsert_war, war_result
from app.db import init_db, make_engine, make_session_factory
from app.models import Member, War, WarAttack, WarParticipant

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


def attack(attacker: str, order: int, stars: int = 3) -> dict[str, Any]:
    return {
        "attackerTag": attacker, "defenderTag": f"#DEF{order}", "stars": stars,
        "destructionPercentage": 100 if stars == 3 else 60, "order": order, "duration": 90,
    }


def war_member(tag: str, name: str, pos: int, attacks: int = 0) -> dict[str, Any]:
    # alice's attacks get orders 1, 2; bob's would get 11, 12 (unique per war, like the API)
    return {
        "tag": tag, "name": name, "townhallLevel": 15, "mapPosition": pos,
        "attacks": [attack(tag, pos * 10 + i - 9) for i in range(attacks)],
    }


def war_payload(
    state: str = "preparation", stars: int = 0, alice_attacks: int = 0, opponent_stars: int = 1,
) -> dict[str, Any]:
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
        "opponent": {
            "tag": "#OPP", "name": "ouwe NL", "stars": opponent_stars, "destructionPercentage": 30.0,
        },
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


@pytest.mark.parametrize(("ours", "theirs", "expected"), [
    ((20, 80.0), (18, 95.0), "win"),       # more stars wins, destruction ignored
    ((18, 95.0), (20, 80.0), "lose"),
    ((20, 90.5), (20, 88.0), "win"),       # same stars: higher destruction wins
    ((20, 88.0), (20, 90.5), "lose"),
    ((20, 90.0), (20, 90.0), "tie"),
])
def test_war_result(ours: tuple[int, float], theirs: tuple[int, float], expected: str) -> None:
    assert war_result(*ours, *theirs) == expected


def test_repolling_never_duplicates_attacks(session: Session) -> None:
    sync_members(session, clan_payload(("#A", "alice", "member"), ("#B", "bob", "member")), NOW)
    for alice_attacks in (1, 1, 2, 2):              # same attack seen again, then a new one
        upsert_war(session, war_payload("inWar", alice_attacks=alice_attacks), LATER)
        session.commit()

    war = session.scalars(select(War)).one()
    assert count(session, WarAttack) == 2
    assert [a.order for a in war.attacks] == [1, 2]
    assert all(a.attacker_tag == "#A" for a in war.attacks)


def test_preparation_has_no_attacks(session: Session) -> None:
    sync_members(session, clan_payload(("#A", "alice", "member"), ("#B", "bob", "member")), NOW)
    payload = war_payload("preparation")
    for m in payload["clan"]["members"]:
        del m["attacks"]                            # the API omits the key before battle day
    upsert_war(session, payload, NOW)
    session.commit()
    assert count(session, WarAttack) == 0


def test_result_only_set_when_war_ends(session: Session) -> None:
    sync_members(session, clan_payload(("#A", "alice", "member"), ("#B", "bob", "member")), NOW)
    war = upsert_war(session, war_payload("inWar", stars=3, alice_attacks=1), LATER)
    assert war.result is None                       # winning mid-war isn't a win yet

    war = upsert_war(session, war_payload("warEnded", stars=6, alice_attacks=2), LATER)
    session.commit()
    assert war.result == "win"


def test_missed_attacks_after_war_ends(session: Session) -> None:
    sync_members(session, clan_payload(("#A", "alice", "member"), ("#B", "bob", "member")), NOW)
    war = upsert_war(session, war_payload("warEnded", stars=3, alice_attacks=1), LATER)
    session.commit()

    missed = {p.member_tag: p.missed_attacks for p in war.participants}
    assert missed == {"#A": 1, "#B": 2}             # alice used 1 of 2, bob none


def test_live_poll_reuses_war_already_backfilled(session: Session) -> None:
    """Backfill ran first: it stored this war with an estimated start (end - 24h) from
    the war log's endTime, which is 1 second later than /currentwar's. The collector
    must attach the lineup to that row, not create a second copy of the war."""
    backfilled = War(
        opponent_tag="#OPP", opponent_name="ouwe NL", team_size=2, attacks_per_member=2,
        preparation_start_time=None,
        start_time=datetime(2026, 11, 23, 18, 30, 58),       # estimated, 1s off
        end_time=datetime(2026, 11, 24, 18, 30, 58),
        state="warEnded", result="win",
    )
    session.add(backfilled)
    session.commit()

    sync_members(session, clan_payload(("#A", "alice", "member"), ("#B", "bob", "member")), NOW)
    war = upsert_war(session, war_payload("warEnded", stars=5, alice_attacks=2, opponent_stars=1), LATER)
    session.commit()

    assert session.scalar(select(func.count()).select_from(War)) == 1
    assert war is backfilled                                   # same row
    assert war.start_time == datetime(2026, 11, 23, 18, 30, 57)  # estimate replaced
    assert war.preparation_start_time is not None               # now known
    assert len(war.participants) == 2 and len(war.attacks) == 2


def test_different_war_against_same_opponent_is_not_merged(session: Session) -> None:
    """A rematch days later must be a new war, not matched to the old one."""
    old = War(
        opponent_tag="#OPP", opponent_name="ouwe NL", team_size=2, attacks_per_member=2,
        start_time=datetime(2026, 11, 1, 18, 30), end_time=datetime(2026, 11, 2, 18, 30),
        state="warEnded", result="lose",
    )
    session.add(old)
    session.commit()

    sync_members(session, clan_payload(("#A", "alice", "member"), ("#B", "bob", "member")), NOW)
    upsert_war(session, war_payload("inWar"), NOW)
    session.commit()

    assert session.scalar(select(func.count()).select_from(War)) == 2
    assert old.result == "lose" and old.participants == []
