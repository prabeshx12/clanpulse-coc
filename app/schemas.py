"""Response shapes for the HTTP API.

These are separate from the database models on purpose: the API decides what
it exposes (and in what shape) without being tied to how tables are laid out.
"""
from datetime import datetime

from pydantic import BaseModel, ConfigDict


class WarSummary(BaseModel):
    """One row in the war list."""

    # from_attributes=True lets Pydantic read fields straight off a SQLAlchemy object.
    model_config = ConfigDict(from_attributes=True)

    id: int
    opponent_tag: str
    opponent_name: str
    state: str                     # preparation/inWar/warEnded
    result: str | None             # win/lose/tie, None until the war ends
    is_cwl: bool
    team_size: int
    start_time: datetime
    end_time: datetime
    clan_stars: int
    clan_destruction: float
    opponent_stars: int
    opponent_destruction: float


class ParticipantOut(BaseModel):
    """One of our members in the war lineup."""

    member_tag: str
    name: str
    map_position: int
    town_hall: int
    attacks_used: int
    attacks_allowed: int
    missed_attacks: int


class AttackOut(BaseModel):
    """One attack by one of our members."""

    order: int
    attacker_tag: str
    attacker_name: str
    defender_tag: str
    stars: int
    destruction: float
    duration: int                  # seconds


class WarDetail(WarSummary):
    """A war with its lineup and attacks.

    Wars backfilled from /warlog have empty lists: the war log has no lineup.
    """

    attacks_per_member: int
    preparation_start_time: datetime | None
    participants: list[ParticipantOut]
    attacks: list[AttackOut]
