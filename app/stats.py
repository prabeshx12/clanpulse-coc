"""Per-member war performance, computed from stored wars.

    python -m app.stats

Only ended wars count: during a war, attacks and missed attacks aren't final yet.
Wars backfilled from /warlog have no lineup or attacks, so they don't affect these numbers.
"""
from dataclasses import dataclass
from typing import Literal

from sqlalchemy import case, func, select
from sqlalchemy.orm import Session

from app.models import Member, War, WarAttack, WarParticipant


@dataclass(frozen=True)
class MemberStats:
    """War stats for one member across all ended wars they were in."""

    tag: str
    name: str
    in_clan: bool
    wars: int                       # ended wars they were in the lineup for
    attacks: int                    # attacks actually made
    stars: int                      # total stars from those attacks
    triples: int                    # attacks with 3 stars
    missed_attacks: int
    avg_destruction: float | None   # None if they never attacked

    @property
    def avg_stars(self) -> float | None:
        """Average stars per attack made. None if they never attacked."""
        return self.stars / self.attacks if self.attacks else None

    @property
    def triple_rate(self) -> float | None:
        """Share of attacks that were 3 stars, 0.0 to 1.0. None if they never attacked."""
        return self.triples / self.attacks if self.attacks else None


def member_stats(session: Session) -> list[MemberStats]:
    """Stats for every member who was in at least one ended war, sorted by name."""
    ended = War.state == "warEnded"

    # Query 1: one row per attacker, totals over their attacks in ended wars.
    # The database does the counting (GROUP BY) instead of loading every attack into Python.
    attack_rows = session.execute(
        select(
            WarAttack.attacker_tag,
            func.count().label("attacks"),
            func.sum(WarAttack.stars).label("stars"),
            func.sum(case((WarAttack.stars == 3, 1), else_=0)).label("triples"),
            func.avg(WarAttack.destruction).label("avg_destruction"),
        )
        .join(War, WarAttack.war_id == War.id)
        .where(ended)
        .group_by(WarAttack.attacker_tag)
    ).all()
    by_attacker = {row.attacker_tag: row for row in attack_rows}

    # Query 2: one row per member, wars played and attacks missed.
    # case() instead of max(a, b): SQLite and PostgreSQL spell two-argument max differently.
    unused = WarParticipant.attacks_allowed - WarParticipant.attacks_used
    lineup_rows = session.execute(
        select(
            Member.tag, Member.name, Member.in_clan,
            func.count().label("wars"),
            func.sum(case((unused > 0, unused), else_=0)).label("missed"),
        )
        .join(WarParticipant, WarParticipant.member_tag == Member.tag)
        .join(War, WarParticipant.war_id == War.id)
        .where(ended)
        .group_by(Member.tag, Member.name, Member.in_clan)
    ).all()

    stats = []
    for row in lineup_rows:
        a = by_attacker.get(row.tag)     # None: in wars but never attacked
        stats.append(MemberStats(
            tag=row.tag,
            name=row.name,
            in_clan=row.in_clan,
            wars=row.wars,
            attacks=a.attacks if a else 0,
            stars=a.stars if a else 0,
            triples=a.triples if a else 0,
            missed_attacks=row.missed,
            avg_destruction=a.avg_destruction if a else None,
        ))
    return sorted(stats, key=lambda s: s.name.lower())


SortKey = Literal["stars", "triples", "missed"]


def rank_members(
    stats: list[MemberStats], sort: SortKey = "stars",
    min_attacks: int = 0, include_left: bool = False,
) -> list[MemberStats]:
    """Order members for a leaderboard, best first.

    stars:   highest average stars per attack
    triples: highest triple rate
    missed:  most missed attacks (who needs a reminder)
    min_attacks filters out tiny samples: one lucky 3-star shouldn't top the board.
    """
    rows = [
        s for s in stats
        if s.attacks >= min_attacks and (include_left or s.in_clan)
    ]

    def key(s: MemberStats) -> tuple:
        value = {"stars": s.avg_stars, "triples": s.triple_rate, "missed": s.missed_attacks}[sort]
        # Sort ascending on a tuple:
        #   1. members with no value (never attacked) go last
        #   2. bigger value first (negated)
        #   3. tie-break: more attacks first, then name
        return (value is None, -(value or 0), -s.attacks, s.name.lower())

    return sorted(rows, key=key)


def _fmt(value: float | None, pattern: str) -> str:
    """Format a number, or show '-' when there's no value."""
    return "-" if value is None else format(value, pattern)


if __name__ == "__main__":
    # python -m app.stats  → prints the table for the database in .env
    import sys

    from app.config import get_settings
    from app.db import init_db, make_engine, make_session_factory

    sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
    engine = make_engine(get_settings().database_url)
    init_db(engine)

    with make_session_factory(engine)() as session:
        rows = member_stats(session)

    if not rows:
        print("No ended wars with lineup data yet. Let the scheduler track a war first.")
    else:
        print(f"{'Name':<16} {'Wars':>4} {'Atk':>4} {'AvgStars':>8} {'AvgDest':>8} {'3★%':>5} {'Missed':>6}")
        for s in rows:
            left = "" if s.in_clan else "  (left)"
            print(
                f"{s.name:<16} {s.wars:>4} {s.attacks:>4} {_fmt(s.avg_stars, '.2f'):>8} "
                f"{_fmt(s.avg_destruction, '.1f'):>8} {_fmt(s.triple_rate, '.0%'):>5} "
                f"{s.missed_attacks:>6}{left}"
            )
