"""Tests for app/stats.py with small hand-built wars in an in-memory database."""
from collections.abc import Iterator
from datetime import datetime

import pytest
from sqlalchemy.orm import Session

from app.db import init_db, make_engine, make_session_factory
from app.models import Member, War, WarAttack, WarParticipant
from app.stats import MemberStats, member_stats

T = datetime(2026, 11, 20, 18, 0)


@pytest.fixture
def session() -> Iterator[Session]:
    """A fresh empty database for every test."""
    engine = make_engine("sqlite:///:memory:")
    init_db(engine)
    with make_session_factory(engine)() as s:
        yield s


def member(tag: str, name: str, in_clan: bool = True) -> Member:
    return Member(tag=tag, name=name, town_hall=15, role="member",
                  first_seen=T, last_seen=T, in_clan=in_clan)


def war(day: int, state: str = "warEnded") -> War:
    end = datetime(2026, 11, day, 18, 0)
    return War(
        opponent_tag=f"#OPP{day}", opponent_name="opp", team_size=10, attacks_per_member=2,
        preparation_start_time=T, start_time=end, end_time=end, state=state,
    )


def add_war(session: Session, w: War, lineup: dict[Member, list[tuple[int, float]]]) -> None:
    """Add a war; lineup maps each member to their attacks as (stars, destruction)."""
    order = 0
    for m, attacks in lineup.items():
        w.participants.append(WarParticipant(
            member=m, map_position=len(w.participants) + 1, town_hall=15,
            attacks_used=len(attacks), attacks_allowed=w.attacks_per_member,
        ))
        for stars, destruction in attacks:
            order += 1
            w.attacks.append(WarAttack(
                attacker_tag=m.tag, defender_tag="#D", stars=stars,
                destruction=destruction, order=order, duration=100,
            ))
    session.add(w)
    session.commit()


def by_tag(session: Session) -> dict[str, MemberStats]:
    return {s.tag: s for s in member_stats(session)}


def test_averages_triples_and_missed_across_wars(session: Session) -> None:
    alice = member("#A", "alice")
    add_war(session, war(10), {alice: [(3, 100), (2, 80)]})
    add_war(session, war(12), {alice: [(1, 60)]})          # one attack, one missed

    s = by_tag(session)["#A"]
    assert (s.wars, s.attacks, s.stars, s.triples, s.missed_attacks) == (2, 3, 6, 1, 1)
    assert s.avg_stars == 2.0
    assert s.avg_destruction == 80.0
    assert s.triple_rate == pytest.approx(1 / 3)


def test_member_who_never_attacked(session: Session) -> None:
    bob = member("#B", "bob")
    add_war(session, war(10), {bob: []})

    s = by_tag(session)["#B"]
    assert (s.wars, s.attacks, s.missed_attacks) == (1, 0, 2)
    assert s.avg_stars is None and s.avg_destruction is None and s.triple_rate is None


def test_wars_in_progress_are_ignored(session: Session) -> None:
    alice = member("#A", "alice")
    add_war(session, war(10), {alice: [(3, 100), (3, 100)]})
    add_war(session, war(12, state="inWar"), {alice: [(0, 20)]})   # not final yet

    s = by_tag(session)["#A"]
    assert (s.wars, s.attacks, s.missed_attacks) == (1, 2, 0)
    assert s.triple_rate == 1.0


def test_members_without_ended_wars_are_left_out(session: Session) -> None:
    session.add(member("#C", "carol"))                      # never in a war
    session.commit()
    assert member_stats(session) == []


def test_members_who_left_are_included_and_sorted_by_name(session: Session) -> None:
    add_war(session, war(10), {
        member("#Z", "Zed"): [(2, 70)],
        member("#B", "bob", in_clan=False): [(3, 100)],
        member("#A", "alice"): [(1, 50)],
    })
    stats = member_stats(session)

    assert [s.name for s in stats] == ["alice", "bob", "Zed"]   # case-insensitive
    assert stats[1].in_clan is False
