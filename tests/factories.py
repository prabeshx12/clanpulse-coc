"""Shared test data builders for the API and web page tests."""
from datetime import datetime
from typing import Any

from sqlalchemy.orm import Session

from app.models import Member, War, WarAttack, WarParticipant

T = datetime(2026, 11, 20, 18, 0)


def make_war(opponent: str, end_day: int, **extra: Any) -> War:
    """A war against `opponent` that ended on Nov `end_day`. Override fields via extra."""
    end = datetime(2026, 11, end_day, 18, 0)
    return War(
        opponent_tag=f"#{opponent}", opponent_name=opponent, team_size=2, attacks_per_member=2,
        preparation_start_time=extra.pop("prep", T), start_time=end.replace(day=end_day - 1),
        end_time=end, state=extra.pop("state", "warEnded"), result=extra.pop("result", "win"),
        clan_stars=5, opponent_stars=3, **extra,
    )


def seed(session: Session) -> dict[str, int]:
    """Two wars: one tracked live (lineup + attacks), one backfilled (summary only)."""
    alice = Member(tag="#A", name="alice", town_hall=15, role="member", first_seen=T, last_seen=T)
    bob = Member(tag="#B", name="bob", town_hall=14, role="admin", first_seen=T, last_seen=T)

    live = make_war("LIVE", 24)
    live.participants = [
        WarParticipant(member=bob, map_position=2, town_hall=14, attacks_used=0, attacks_allowed=2),
        WarParticipant(member=alice, map_position=1, town_hall=15, attacks_used=2, attacks_allowed=2),
    ]
    live.attacks = [
        WarAttack(attacker_tag="#A", defender_tag="#X1", stars=3, destruction=100, order=4, duration=90),
        WarAttack(attacker_tag="#A", defender_tag="#X2", stars=2, destruction=75, order=1, duration=150),
    ]
    old = make_war("OLD", 10, prep=None)
    session.add_all([alice, bob, live, old])
    session.commit()
    return {"live": live.id, "old": old.id}


class FakeCoc:
    """Stands in for CocClient: returns `player` or raises `error`, records tags asked for."""

    def __init__(self) -> None:
        self.player: dict[str, Any] = {}
        self.error: Exception | None = None
        self.asked: list[str] = []

    def get_player(self, tag: str) -> dict[str, Any]:
        self.asked.append(tag)
        if self.error:
            raise self.error
        return self.player
