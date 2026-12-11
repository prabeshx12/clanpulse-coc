"""HTML pages, rendered on the server with Jinja2 templates from app/templates/.

These read the same database as the JSON API; they just return HTML instead of JSON.
"""
from dataclasses import dataclass, field
from pathlib import Path

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.clash import normalize_tag, role_label
from app.deps import get_session
from app.models import Member, War, WarAttack, WarParticipant
from app.queries import load_war_with_details, member_war_history
from app.stats import member_stats

# Jinja2Templates turns on autoescaping for .html files: a clan named "<script>"
# is shown as text, never run as code.
templates = Jinja2Templates(directory=Path(__file__).parent / "templates")



def stars_filter(stars: int) -> str:
    """2 -> "★★☆". Used in templates as {{ attack.stars | stars }}."""
    return "★" * stars + "☆" * (3 - stars)


def duration_filter(seconds: int) -> str:
    """150 -> "2:30". Used in templates as {{ attack.duration | duration }}."""
    return f"{seconds // 60}:{seconds % 60:02d}"


# Custom filters: plain Python functions the templates can call with `|`.
templates.env.filters["stars"] = stars_filter
templates.env.filters["duration"] = duration_filter

router = APIRouter(include_in_schema=False)   # pages don't belong in the /docs API list

PAGE_SIZE = 25


@router.get("/")
def home() -> RedirectResponse:
    """The war history is the home page for now."""
    return RedirectResponse("/wars")


@router.get("/wars", response_class=HTMLResponse)
def war_history(
    request: Request,
    page: int = Query(1, ge=1),
    session: Session = Depends(get_session),
) -> HTMLResponse:
    """All stored wars, newest first, PAGE_SIZE per page."""
    # Ask for one extra row: if it comes back, there is a next page.
    # Cheaper than a separate COUNT(*) query just to draw a "Next" link.
    rows = list(session.scalars(
        select(War)
        .order_by(War.end_time.desc())
        .limit(PAGE_SIZE + 1)
        .offset((page - 1) * PAGE_SIZE)
    ))
    has_next = len(rows) > PAGE_SIZE
    wars = rows[:PAGE_SIZE]

    # Which of these wars have a lineup (tracked live) vs summary only (backfilled).
    # One query for the whole page; `war.participants` in the template would run one per row.
    with_lineup = set(session.scalars(
        select(WarParticipant.war_id)
        .where(WarParticipant.war_id.in_([w.id for w in wars]))
        .distinct()
    ))

    # Win/lose/tie totals for the summary line, counted by the database.
    record = dict(session.execute(
        select(War.result, func.count()).where(War.result.is_not(None)).group_by(War.result)
    ).all())

    return templates.TemplateResponse(request, "wars.html", {
        "wars": wars,
        "with_lineup": with_lineup,
        "page": page,
        "has_next": has_next,
        "record": record,
    })


@dataclass
class LineupRow:
    """One member's line in the war detail page."""

    map_position: int
    name: str
    tag: str
    town_hall: int
    attacks_used: int
    attacks_allowed: int
    stars: int
    missed: int | None          # None while the war is still running
    attacks: list[WarAttack] = field(default_factory=list)


@router.get("/wars/{war_id}", response_class=HTMLResponse)
def war_detail(
    request: Request, war_id: int, session: Session = Depends(get_session),
) -> HTMLResponse:
    """One war: score, lineup with missed attacks highlighted, and every attack in order."""
    war = load_war_with_details(session, war_id)
    if war is None:
        return templates.TemplateResponse(
            request, "not_found.html", {"what": "war"}, status_code=404,
        )

    ended = war.state == "warEnded"
    attacks_by_tag: dict[str, list[WarAttack]] = {}
    for a in war.attacks:                       # already in attack order
        attacks_by_tag.setdefault(a.attacker_tag, []).append(a)

    lineup = []
    for p in sorted(war.participants, key=lambda p: p.map_position):
        attacks = attacks_by_tag.get(p.member_tag, [])
        lineup.append(LineupRow(
            map_position=p.map_position, name=p.member.name, tag=p.member_tag,
            town_hall=p.town_hall, attacks_used=p.attacks_used,
            attacks_allowed=p.attacks_allowed, stars=sum(a.stars for a in attacks),
            missed=p.missed_attacks if ended else None, attacks=attacks,
        ))

    # For the attack list: who attacked, shown as "#3 alice".
    by_tag = {row.tag: row for row in lineup}

    return templates.TemplateResponse(request, "war_detail.html", {
        "war": war,
        "ended": ended,
        "lineup": lineup,
        "by_tag": by_tag,
        "total_missed": sum(row.missed or 0 for row in lineup),
    })


@router.get("/members/{tag}", response_class=HTMLResponse)
def member_page(
    request: Request, tag: str, session: Session = Depends(get_session),
) -> HTMLResponse:
    """One member's war performance: totals, a stars-per-war chart, and every war."""
    member = session.get(Member, normalize_tag(tag))
    if member is None:
        return templates.TemplateResponse(
            request, "not_found.html", {"what": "member"}, status_code=404,
        )

    history = member_war_history(session, member.tag)       # newest first
    stats = next((s for s in member_stats(session) if s.tag == member.tag), None)

    # Chart: ended wars only (a running war's stars aren't final), oldest -> newest
    # so time reads left to right.
    ended = [(p, attacks) for p, attacks in reversed(history) if p.war.state == "warEnded"]
    chart = {
        "labels": [f"{p.war.end_time:%b %d} vs {p.war.opponent_name}" for p, _ in ended],
        "stars": [sum(a.stars for a in attacks) for _, attacks in ended],
        "max_stars": [p.attacks_allowed * 3 for p, _ in ended],
        "destruction": [
            round(sum(a.destruction for a in attacks) / len(attacks), 1) if attacks else None
            for _, attacks in ended
        ],
        "missed": [p.missed_attacks for p, _ in ended],
    }

    return templates.TemplateResponse(request, "member.html", {
        "member": member,
        "role": role_label(member.role),
        "stats": stats,
        "history": history,
        "chart": chart,
    })
