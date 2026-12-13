"""Clan War League: find our wars in this season's league group and store them.

During CWL, /currentwar doesn't show the league wars. Instead:
  1. /clans/{tag}/currentwar/leaguegroup lists 7 rounds, each with 4 war tags
     (8 clans, 4 wars per round). Rounds not started yet have the tag "#0".
  2. /clanwarleagues/wars/{warTag} returns one war, same shape as /currentwar.
Only one of each round's 4 wars is ours, and our clan can be on either side.
"""
from datetime import datetime
from typing import Any, Protocol

from sqlalchemy.orm import Session

from app.coc_client import NotFoundError
from app.collector import upsert_war, utc_now
from app.models import War

NOT_STARTED = "#0"

# What we remember about a war tag between polls (see CwlCache).
NOT_OURS = "not_ours"     # one of the other 3 wars in the round: never fetch again
ENDED = "ended"           # our war, finished and stored: nothing left to change


class CwlSource(Protocol):
    """Anything with these two methods, e.g. CocClient or a fake in tests."""

    def get_league_group(self, clan_tag: str) -> dict[str, Any]: ...
    def get_cwl_war(self, war_tag: str) -> dict[str, Any]: ...


# war tag -> NOT_OURS or ENDED. The scheduler keeps one for the life of the process.
# Without it, every poll would fetch all 28 wars of the week; with it, after the first
# poll only our current (and next) war are fetched.
CwlCache = dict[str, str]


def our_side(war: dict[str, Any], clan_tag: str) -> dict[str, Any] | None:
    """Return the war with our clan as "clan", or None if we're not in it.

    CWL wars list the two clans in no particular order, so if we're the
    "opponent" the sides are swapped. Everything else in the payload stays the same.
    """
    if war.get("clan", {}).get("tag") == clan_tag:
        return war
    if war.get("opponent", {}).get("tag") == clan_tag:
        return {**war, "clan": war["opponent"], "opponent": war["clan"]}
    return None


def collect_cwl(
    source: CwlSource, session: Session, clan_tag: str,
    cache: CwlCache | None = None, now: datetime | None = None,
) -> list[War]:
    """One CWL poll: store/update every one of our league wars that has started.

    Returns the wars touched this poll (empty when the clan isn't in CWL). Commits.
    """
    now = now or utc_now()
    cache = {} if cache is None else cache

    try:
        group = source.get_league_group(clan_tag)
    except NotFoundError:
        return []                            # not in CWL right now: nothing to do

    wars = []
    for round_ in group.get("rounds", []):
        tags = [t for t in round_.get("warTags", []) if t != NOT_STARTED]
        if any(cache.get(t) == ENDED for t in tags):
            continue                         # our war this round is over and stored

        for war_tag in tags:
            if cache.get(war_tag) == NOT_OURS:
                continue

            data = our_side(source.get_cwl_war(war_tag), clan_tag)
            if data is None:
                cache[war_tag] = NOT_OURS
                continue

            war = upsert_war(session, data, now, is_cwl=True)
            if war is not None:
                wars.append(war)
                if war.state == "warEnded":
                    cache[war_tag] = ENDED
            break                            # only one war per round is ours

    session.commit()
    return wars
