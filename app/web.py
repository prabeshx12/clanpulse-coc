"""HTML pages, rendered on the server with Jinja2 templates from app/templates/.

These read the same database as the JSON API; they just return HTML instead of JSON.
"""
from pathlib import Path

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.deps import get_session
from app.models import War, WarParticipant

# Jinja2Templates turns on autoescaping for .html files: a clan named "<script>"
# is shown as text, never run as code.
templates = Jinja2Templates(directory=Path(__file__).parent / "templates")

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
