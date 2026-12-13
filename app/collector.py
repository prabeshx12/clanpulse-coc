"""Poll the CoC API and store clan members and the current war in the database.

One call to collect() = one poll. It's safe to run it again and again:
existing rows are updated in place, never duplicated.
"""
from datetime import datetime, timezone
from typing import Any, Protocol

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import Member, War, WarAttack, WarParticipant
from app.queries import find_war_by_end_time

# Example: "20261123T183057.000Z"
COC_TIME_FORMAT = "%Y%m%dT%H%M%S.%fZ"

# /currentwar states we store. "notInWar" means there's nothing to save.
WAR_STATES = {"preparation", "inWar", "warEnded"}


class WarSource(Protocol):
    """Anything with these two methods works, e.g. CocClient or a fake in tests."""

    def get_clan(self, clan_tag: str) -> dict[str, Any]: ...
    def get_current_war(self, clan_tag: str) -> dict[str, Any]: ...


def utc_now() -> datetime:
    """Current time as naive UTC, matching how the models store datetimes."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def parse_coc_time(value: str) -> datetime:
    """Turn a CoC timestamp like "20261123T183057.000Z" into a naive UTC datetime."""
    return datetime.strptime(value, COC_TIME_FORMAT)


def sync_members(session: Session, clan: dict[str, Any], now: datetime) -> None:
    """Upsert everyone in the clan's memberList; mark missing members as left."""
    current_tags = set()

    for m in clan["memberList"]:
        current_tags.add(m["tag"])
        member = session.get(Member, m["tag"])
        if member is None:
            member = Member(tag=m["tag"], first_seen=now)
            session.add(member)
        member.name = m["name"]
        member.town_hall = m["townHallLevel"]      # capital H here, lowercase in war data
        member.role = m["role"]
        member.last_seen = now
        member.in_clan = True

    # Anyone we have marked in_clan who isn't in the list anymore has left.
    for member in session.scalars(select(Member).where(Member.in_clan.is_(True))):
        if member.tag not in current_tags:
            member.in_clan = False


def _ensure_member(session: Session, data: dict[str, Any], now: datetime) -> Member:
    """Get a member for a war lineup entry, creating one if we've never seen them.

    Normally sync_members already created them. This covers someone who left the
    clan after the war started: they're in the war lineup but not in memberList.
    """
    member = session.get(Member, data["tag"])
    if member is None:
        member = Member(
            tag=data["tag"], name=data["name"], town_hall=data["townhallLevel"],
            role="member", first_seen=now, last_seen=now, in_clan=False,
        )
        session.add(member)
    return member


def war_result(clan_stars: int, clan_destruction: float,
               opponent_stars: int, opponent_destruction: float) -> str:
    """Decide win/lose/tie the way the game does: stars first, then destruction %."""
    ours, theirs = (clan_stars, clan_destruction), (opponent_stars, opponent_destruction)
    if ours > theirs:          # tuples compare element by element
        return "win"
    if ours < theirs:
        return "lose"
    return "tie"


def _upsert_attacks(session: Session, war: War, members: list[dict[str, Any]]) -> None:
    """Store every attack by our members, keyed by its `order` within the war.

    Each poll returns ALL attacks made so far, not just new ones, so anything
    already stored is updated in place instead of inserted again.
    """
    existing = {a.order: a for a in war.attacks}
    for m in members:
        for a in m.get("attacks", []):            # no "attacks" key during preparation
            attack = existing.get(a["order"])
            if attack is None:
                attack = WarAttack(war=war, order=a["order"])
                session.add(attack)
                existing[a["order"]] = attack
            attack.attacker_tag = a["attackerTag"]
            attack.defender_tag = a["defenderTag"]
            attack.stars = a["stars"]
            attack.destruction = a["destructionPercentage"]
            attack.duration = a["duration"]


def upsert_war(
    session: Session, data: dict[str, Any], now: datetime, is_cwl: bool = False,
) -> War | None:
    """Create or update the war from a /currentwar payload. Returns None if not in war.

    CWL wars use the same shape (see app/cwl.py), with is_cwl=True.
    """
    if data.get("state") not in WAR_STATES:
        return None

    clan, opponent = data["clan"], data["opponent"]
    start_time = parse_coc_time(data["startTime"])

    end_time = parse_coc_time(data["endTime"])

    # The API has no war ID, so (opponent tag, start time) identifies a war.
    war = session.scalars(
        select(War).where(War.opponent_tag == opponent["tag"], War.start_time == start_time)
    ).one_or_none()
    if war is None:
        # Not found exactly: it may already be stored from the war log backfill,
        # whose start time is estimated (end - 24h) and can be off by a second.
        war = find_war_by_end_time(session, opponent["tag"], end_time)
    if war is None:
        war = War(opponent_tag=opponent["tag"], start_time=start_time)
        session.add(war)
    else:
        war.start_time = start_time          # replace any estimate with the real value

    war.opponent_name = opponent["name"]
    war.team_size = data["teamSize"]
    war.attacks_per_member = data.get("attacksPerMember", 1)   # missing in CWL wars
    war.is_cwl = is_cwl
    war.preparation_start_time = parse_coc_time(data["preparationStartTime"])
    war.end_time = end_time
    war.state = data["state"]
    war.clan_stars = clan["stars"]
    war.clan_destruction = clan["destructionPercentage"]
    war.opponent_stars = opponent["stars"]
    war.opponent_destruction = opponent["destructionPercentage"]

    # Lineup: one participant row per member, keyed by member tag.
    existing = {p.member_tag: p for p in war.participants}
    for m in clan.get("members", []):
        participant = existing.get(m["tag"])
        if participant is None:
            member = _ensure_member(session, m, now)
            participant = WarParticipant(war=war, member=member)
            session.add(participant)
        participant.map_position = m["mapPosition"]
        participant.town_hall = m["townhallLevel"]
        participant.attacks_used = len(m.get("attacks", []))
        participant.attacks_allowed = war.attacks_per_member

    _upsert_attacks(session, war, clan.get("members", []))

    # The result is only final once the war is over; until then it stays None.
    if war.state == "warEnded":
        war.result = war_result(
            war.clan_stars, war.clan_destruction, war.opponent_stars, war.opponent_destruction
        )
    else:
        war.result = None

    return war


def collect(source: WarSource, session: Session, clan_tag: str, now: datetime | None = None) -> War | None:
    """One poll: sync members, then upsert the current war. Commits on success."""
    now = now or utc_now()
    sync_members(session, source.get_clan(clan_tag), now)
    war = upsert_war(session, source.get_current_war(clan_tag), now)
    session.commit()
    return war


if __name__ == "__main__":
    # python -m app.collector  → runs one poll against the real API
    from app.coc_client import CocClient
    from app.config import get_settings
    from app.db import init_db, make_engine, make_session_factory

    settings = get_settings()
    engine = make_engine(settings.database_url)
    init_db(engine)

    from app.cwl import collect_cwl

    with CocClient(settings.coc_api_key) as client, make_session_factory(engine)() as session:
        war = collect(client, session, settings.clan_tag)
        cwl_wars = collect_cwl(client, session, settings.clan_tag)
        members = session.scalar(
            select(func.count()).select_from(Member).where(Member.in_clan.is_(True))
        )
        print(f"Members in clan: {members}")
        if war is None:
            print("Not in war right now.")
        else:
            print(f"{war}  {war.clan_stars}-{war.opponent_stars}  lineup: {len(war.participants)}")
            print(f"Attacks stored: {len(war.attacks)}")
            if war.state == "warEnded":
                for p in war.participants:
                    if p.missed_attacks:
                        print(f"  missed {p.missed_attacks}: {p.member.name}")
        if cwl_wars:
            print(f"CWL wars stored/updated: {len(cwl_wars)}")
            for w in cwl_wars:
                print(f"  {w}  {w.clan_stars}-{w.opponent_stars}  attacks: {len(w.attacks)}")
        else:
            print("Not in CWL right now.")
