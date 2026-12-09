"""FastAPI dependencies shared by the JSON API (main.py) and the HTML pages (web.py)."""
from collections.abc import Iterator

from fastapi import Request
from sqlalchemy.orm import Session

from app.coc_client import CocClient


def get_session(request: Request) -> Iterator[Session]:
    """One database session per request, closed when the request finishes."""
    with request.app.state.session_factory() as session:
        yield session


def get_coc(request: Request) -> CocClient:
    """The one CoC client created at startup."""
    return request.app.state.coc
