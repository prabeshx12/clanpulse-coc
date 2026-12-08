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


class MemberWar(BaseModel):
    """One war from a single member's point of view."""

    war_id: int
    opponent_name: str
    end_time: datetime
    state: str
    result: str | None
    map_position: int
    town_hall: int
    attacks_used: int
    attacks_allowed: int
    missed_attacks: int | None     # None until the war ends: they may still attack
    stars: int                     # stars from this member's attacks
    attacks: list[AttackOut]


class LeaderboardEntry(BaseModel):
    """One row of the leaderboard (MemberStats plus its rank)."""

    rank: int
    tag: str
    name: str
    in_clan: bool
    wars: int
    attacks: int
    stars: int
    triples: int
    missed_attacks: int
    avg_stars: float | None
    avg_destruction: float | None
    triple_rate: float | None


class UnitOut(BaseModel):
    """A hero, troop or spell and its level."""

    name: str
    level: int
    max_level: int


class ClanRef(BaseModel):
    """Just enough to identify a clan."""

    tag: str
    name: str


class PlayerOut(BaseModel):
    """Live player profile from /players/{tag}, trimmed to what we show.

    Not stored anywhere: every request fetches fresh data from the CoC API.
    """

    tag: str
    name: str
    town_hall: int
    exp_level: int
    trophies: int
    best_trophies: int
    war_stars: int
    war_preference: str | None     # "in"/"out"; missing for some players
    league: str | None
    clan: ClanRef | None           # None if the player isn't in a clan
    role: str | None               # game label (Elder, Co-Leader...); None without a clan
    donations: int
    donations_received: int
    heroes: list[UnitOut]
    troops: list[UnitOut]          # home village only
    spells: list[UnitOut]
