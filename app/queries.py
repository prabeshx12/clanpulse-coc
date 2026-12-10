"""Database reads shared by the JSON API (main.py) and the HTML pages (web.py)."""
from sqlalchemy.orm import Session, selectinload

from app.models import War, WarParticipant


def load_war_with_details(session: Session, war_id: int) -> War | None:
    """One war with its lineup (and each member) and attacks loaded up front.

    selectinload fetches the related rows in a few extra queries now, instead of
    one query per participant later when the code touches p.member (the "N+1" problem).
    """
    return session.get(War, war_id, options=[
        selectinload(War.participants).selectinload(WarParticipant.member),
        selectinload(War.attacks),
    ])
