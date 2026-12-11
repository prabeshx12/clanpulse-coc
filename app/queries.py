"""Database reads shared by the JSON API (main.py) and the HTML pages (web.py)."""
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app.models import War, WarAttack, WarParticipant


def load_war_with_details(session: Session, war_id: int) -> War | None:
    """One war with its lineup (and each member) and attacks loaded up front.

    selectinload fetches the related rows in a few extra queries now, instead of
    one query per participant later when the code touches p.member (the "N+1" problem).
    """
    return session.get(War, war_id, options=[
        selectinload(War.participants).selectinload(WarParticipant.member),
        selectinload(War.attacks),
    ])


def member_war_history(session: Session, tag: str) -> list[tuple[WarParticipant, list[WarAttack]]]:
    """Every war this member was in, newest first, each with their attacks in order.

    Two queries total: one for the lineup entries (with their war), one for all
    of the member's attacks, which are then grouped by war in Python.
    """
    participations = session.scalars(
        select(WarParticipant)
        .join(War)
        .where(WarParticipant.member_tag == tag)
        .order_by(War.end_time.desc())
        .options(selectinload(WarParticipant.war))
    ).all()

    attacks_by_war: dict[int, list[WarAttack]] = {}
    for a in session.scalars(
        select(WarAttack).where(WarAttack.attacker_tag == tag).order_by(WarAttack.order)
    ):
        attacks_by_war.setdefault(a.war_id, []).append(a)

    return [(p, attacks_by_war.get(p.war_id, [])) for p in participations]


# The war log's endTime can differ from /currentwar's by a second or so,
# so a stored war matches if its end_time is within this window.
MATCH_WINDOW = timedelta(minutes=10)


def find_war_by_end_time(session: Session, opponent_tag: str, end_time: datetime) -> War | None:
    """Find a stored war against this opponent that ended at (about) this time.

    Used by both the backfill and the collector, so the same war coming in from
    /warlog and from /currentwar always lands on one row.
    """
    return session.scalars(
        select(War).where(
            War.opponent_tag == opponent_tag,
            War.end_time.between(end_time - MATCH_WINDOW, end_time + MATCH_WINDOW),
        )
    ).first()
