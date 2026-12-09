"""pytest fixtures shared by every test file (pytest finds this file automatically)."""
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker

from app.db import init_db, make_engine, make_session_factory
from app.main import create_app
from tests.factories import FakeCoc, seed


@pytest.fixture
def factory(tmp_path: Path) -> sessionmaker[Session]:
    """Session factory for a fresh SQLite file in a temp folder.

    A real file, not ":memory:": FastAPI runs sync endpoints in worker threads,
    and each thread would otherwise get its own empty in-memory database.
    """
    engine = make_engine(f"sqlite:///{tmp_path / 'test.db'}")
    init_db(engine)
    return make_session_factory(engine)


@pytest.fixture
def ids(factory: sessionmaker[Session]) -> dict[str, int]:
    """Seed the standard two wars and return their ids."""
    with factory() as s:
        return seed(s)


@pytest.fixture
def coc() -> FakeCoc:
    return FakeCoc()


@pytest.fixture
def client(factory: sessionmaker[Session], coc: FakeCoc) -> Iterator[TestClient]:
    # `with` runs the app's lifespan (startup), like a real server would.
    with TestClient(create_app(factory, coc=coc)) as c:
        yield c
