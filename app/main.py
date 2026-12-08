"""The ClanPulse HTTP API.

    uvicorn app.main:app --reload

Then open http://127.0.0.1:8000/docs for the interactive docs FastAPI generates.
War endpoints read only from our own database. The player lookup is the one
endpoint that calls the CoC API live (and stores nothing).
"""
import re
from collections.abc import AsyncIterator, Iterable, Iterator
from contextlib import asynccontextmanager
from typing import Any

import httpx
from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query, Request
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload, sessionmaker

from app.coc_client import (
    CocApiError, CocClient, InvalidIpError, MaintenanceError, NotFoundError, RateLimitedError,
)
from app.models import Member, War, WarAttack, WarParticipant
from app.schemas import (
    AttackOut, ClanRef, LeaderboardEntry, MemberWar, ParticipantOut, PlayerOut, UnitOut,
    WarDetail, WarSummary,
)
from app.stats import SortKey, member_stats, rank_members


def get_session(request: Request) -> Iterator[Session]:
    """FastAPI dependency: one session per request, closed when the request finishes."""
    with request.app.state.session_factory() as session:
        yield session


def get_coc(request: Request) -> CocClient:
    """FastAPI dependency: the one CoC client created at startup."""
    return request.app.state.coc


# CoC tags only ever use these characters (no O, no 1, no letters like A or B).
TAG_PATTERN = re.compile(r"^#[0289PYLQGRJCUV]+$")

# What the game shows for each API role name.
ROLE_LABELS = {"leader": "Leader", "coLeader": "Co-Leader", "admin": "Elder", "member": "Member"}


def normalize_tag(tag: str) -> str:
    """Clean up a tag typed by a person: add '#', uppercase, and O -> 0.

    People often type the letter O, but tags only contain the digit 0.
    """
    tag = tag.strip().upper().replace("O", "0")
    return tag if tag.startswith("#") else f"#{tag}"


# A router groups endpoints; create_app() attaches it to the app.
router = APIRouter(prefix="/api")


@router.get("/wars", response_model=list[WarSummary])
def list_wars(
    limit: int = Query(20, ge=1, le=100),     # FastAPI returns 422 outside 1..100
    offset: int = Query(0, ge=0),
    session: Session = Depends(get_session),
) -> list[War]:
    """Wars, newest first. Page with ?limit= and ?offset=."""
    return list(session.scalars(
        select(War).order_by(War.end_time.desc()).limit(limit).offset(offset)
    ))


@router.get("/wars/{war_id}", response_model=WarDetail)
def get_war(war_id: int, session: Session = Depends(get_session)) -> WarDetail:
    """One war with its lineup and every attack."""
    # selectinload fetches participants (+ their members) and attacks in a few
    # extra queries up front, instead of one query per row later (the "N+1" problem).
    war = session.get(War, war_id, options=[
        selectinload(War.participants).selectinload(WarParticipant.member),
        selectinload(War.attacks),
    ])
    if war is None:
        raise HTTPException(status_code=404, detail="War not found")
    return to_war_detail(war)


@router.get("/members/{tag}/wars", response_model=list[MemberWar])
def get_member_wars(tag: str, session: Session = Depends(get_session)) -> list[MemberWar]:
    """Every stored war this member was in, newest first.

    Send the tag URL-encoded (/api/members/%23ABC/wars); FastAPI decodes it back
    to "#ABC". The "#" is optional here: /api/members/ABC/wars works too.
    """
    member = session.get(Member, normalize_tag(tag))
    if member is None:
        raise HTTPException(status_code=404, detail="Member not found")

    participations = session.scalars(
        select(WarParticipant)
        .join(War)
        .where(WarParticipant.member_tag == member.tag)
        .order_by(War.end_time.desc())
        .options(selectinload(WarParticipant.war))
    ).all()

    # All of this member's attacks in those wars, in one query, grouped by war.
    attacks_by_war: dict[int, list[WarAttack]] = {}
    for a in session.scalars(
        select(WarAttack).where(WarAttack.attacker_tag == member.tag).order_by(WarAttack.order)
    ):
        attacks_by_war.setdefault(a.war_id, []).append(a)

    result = []
    for p in participations:
        attacks = attacks_by_war.get(p.war_id, [])
        result.append(MemberWar(
            war_id=p.war_id,
            opponent_name=p.war.opponent_name,
            end_time=p.war.end_time,
            state=p.war.state,
            result=p.war.result,
            map_position=p.map_position,
            town_hall=p.town_hall,
            attacks_used=p.attacks_used,
            attacks_allowed=p.attacks_allowed,
            missed_attacks=p.missed_attacks if p.war.state == "warEnded" else None,
            stars=sum(a.stars for a in attacks),
            attacks=[
                AttackOut(
                    order=a.order, attacker_tag=a.attacker_tag, attacker_name=member.name,
                    defender_tag=a.defender_tag, stars=a.stars,
                    destruction=a.destruction, duration=a.duration,
                )
                for a in attacks
            ],
        ))
    return result


@router.get("/leaderboard", response_model=list[LeaderboardEntry])
def get_leaderboard(
    sort: SortKey = "stars",                     # anything else -> 422, checked by FastAPI
    min_attacks: int = Query(0, ge=0),
    include_left: bool = False,
    session: Session = Depends(get_session),
) -> list[LeaderboardEntry]:
    """Members ranked by avg stars, triple rate, or missed attacks (ended wars only)."""
    ranked = rank_members(member_stats(session), sort, min_attacks, include_left)
    return [
        LeaderboardEntry.model_validate({**vars(s), "rank": i, "avg_stars": s.avg_stars,
                                         "triple_rate": s.triple_rate})
        for i, s in enumerate(ranked, start=1)
    ]


@router.get("/players/{tag}", response_model=PlayerOut)
def get_player(tag: str, coc: CocClient = Depends(get_coc)) -> PlayerOut:
    """Live lookup of any player by tag. Fetched from the CoC API on every request."""
    tag = normalize_tag(tag)
    if not TAG_PATTERN.match(tag):
        # Catch typos here instead of spending an API call on a guaranteed 404.
        raise HTTPException(status_code=400, detail=f"{tag} is not a valid player tag")

    try:
        data = coc.get_player(tag)
    except NotFoundError:
        raise HTTPException(status_code=404, detail="Player not found")
    except InvalidIpError:
        # Our server's problem, not the caller's. Don't echo the CoC message: it contains our IP.
        raise HTTPException(status_code=503, detail="CoC API key is not allowed from this server's IP")
    except (RateLimitedError, MaintenanceError):
        raise HTTPException(status_code=503, detail="CoC API is busy or under maintenance, try again later")
    except (CocApiError, httpx.TransportError):
        # 502 Bad Gateway: we're a proxy and the server behind us failed.
        raise HTTPException(status_code=502, detail="CoC API request failed")
    return to_player_out(data)


def _units(items: Iterable[dict[str, Any]]) -> list[UnitOut]:
    """Keep only name and levels from the API's unit entries."""
    return [UnitOut(name=i["name"], level=i["level"], max_level=i["maxLevel"]) for i in items]


def to_player_out(data: dict[str, Any]) -> PlayerOut:
    """Convert the raw /players/{tag} JSON into our trimmed PlayerOut."""
    clan = data.get("clan")
    role = data.get("role")
    league = data.get("leagueTier") or data.get("league")     # newer and older field names
    return PlayerOut(
        tag=data["tag"],
        name=data["name"],
        town_hall=data["townHallLevel"],
        exp_level=data["expLevel"],
        trophies=data["trophies"],
        best_trophies=data["bestTrophies"],
        war_stars=data["warStars"],
        war_preference=data.get("warPreference"),
        league=league["name"] if league else None,
        clan=ClanRef(tag=clan["tag"], name=clan["name"]) if clan else None,
        role=ROLE_LABELS.get(role, role) if role else None,
        donations=data.get("donations", 0),
        donations_received=data.get("donationsReceived", 0),
        heroes=_units(h for h in data.get("heroes", []) if h.get("village") == "home"),
        troops=_units(t for t in data.get("troops", []) if t.get("village") == "home"),
        spells=_units(data.get("spells", [])),
    )


def to_war_detail(war: War) -> WarDetail:
    """Convert a War (with lineup and attacks loaded) into the API response."""
    names = {p.member_tag: p.member.name for p in war.participants}
    participants = [
        ParticipantOut(
            member_tag=p.member_tag, name=p.member.name, map_position=p.map_position,
            town_hall=p.town_hall, attacks_used=p.attacks_used,
            attacks_allowed=p.attacks_allowed, missed_attacks=p.missed_attacks,
        )
        for p in sorted(war.participants, key=lambda p: p.map_position)
    ]
    attacks = [
        AttackOut(
            order=a.order, attacker_tag=a.attacker_tag,
            attacker_name=names.get(a.attacker_tag, a.attacker_tag),
            defender_tag=a.defender_tag, stars=a.stars,
            destruction=a.destruction, duration=a.duration,
        )
        for a in war.attacks                       # already ordered by `order` (see models)
    ]
    summary = WarSummary.model_validate(war)       # reads the shared fields off the object
    return WarDetail(
        **summary.model_dump(),
        attacks_per_member=war.attacks_per_member,
        preparation_start_time=war.preparation_start_time,
        participants=participants,
        attacks=attacks,
    )


def create_app(
    session_factory: sessionmaker[Session] | None = None, coc: Any = None,
) -> FastAPI:
    """Build the app. Tests pass their own session_factory and a fake coc client;
    normally both are built from .env at startup."""

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        # Runs once at startup, before the first request.
        own_client = None
        if session_factory is None or coc is None:
            from app.config import get_settings
            from app.db import init_db, make_engine, make_session_factory

            settings = get_settings()
        if session_factory is None:
            engine = make_engine(settings.database_url)
            init_db(engine)
            app.state.session_factory = make_session_factory(engine)
        else:
            app.state.session_factory = session_factory
        if coc is None:
            # One client for the app's lifetime (connection reuse). Only 1 retry:
            # someone is waiting on this request, so fail fast instead of backing off for 7s.
            own_client = CocClient(settings.coc_api_key, max_retries=1)
            app.state.coc = own_client
        else:
            app.state.coc = coc

        yield

        # Shutdown: close the client only if we created it.
        if own_client is not None:
            own_client.close()

    app = FastAPI(title="ClanPulse", lifespan=lifespan)
    app.include_router(router)
    return app


app = create_app()
