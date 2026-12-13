"""Tests for app/scheduler.py: error tolerance of one poll, and the job settings."""
import logging
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from app.coc_client import CocApiError, InvalidIpError, MaintenanceError, NotFoundError
from app.db import init_db, make_engine, make_session_factory
from app.models import Member
from app.scheduler import build_scheduler, run_poll

CLAN = {"memberList": [{"tag": "#A", "name": "alice", "role": "member", "townHallLevel": 15}]}


@pytest.fixture
def session_factory() -> sessionmaker[Session]:
    """A factory bound to a fresh in-memory database."""
    engine = make_engine("sqlite:///:memory:")
    init_db(engine)
    return make_session_factory(engine)


class FakeSource:
    """Returns the clan, then either a war payload or raises the given error."""

    def __init__(self, war: dict[str, Any] | None = None, error: Exception | None = None) -> None:
        self.war, self.error = war, error

    def get_clan(self, clan_tag: str) -> dict[str, Any]:
        return CLAN

    def get_current_war(self, clan_tag: str) -> dict[str, Any]:
        if self.error:
            raise self.error
        return self.war or {"state": "notInWar"}

    def get_league_group(self, clan_tag: str) -> dict[str, Any]:
        raise NotFoundError(404, "notFound", "not in CWL")      # like the real API

    def get_cwl_war(self, war_tag: str) -> dict[str, Any]:
        raise AssertionError("not in CWL, so no war should be fetched")


def members_in_db(factory: sessionmaker[Session]) -> int:
    with factory() as s:
        return s.scalar(select(func.count()).select_from(Member))


def test_successful_poll(session_factory: sessionmaker[Session], caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.INFO, logger="clanpulse"):
        assert run_poll(FakeSource(), session_factory, "#US") is True
    assert "not in war" in caplog.text
    assert members_in_db(session_factory) == 1


@pytest.mark.parametrize(("error", "level"), [
    (InvalidIpError(403, "accessDenied.invalidIp", "bad IP"), logging.ERROR),
    (MaintenanceError(503, "inMaintenance", "down"), logging.WARNING),
    (CocApiError(500, "unknownException", "oops"), logging.WARNING),
])
def test_api_errors_are_logged_not_raised(
    session_factory: sessionmaker[Session], caplog: pytest.LogCaptureFixture,
    error: Exception, level: int,
) -> None:
    assert run_poll(FakeSource(error=error), session_factory, "#US") is False
    assert caplog.records[-1].levelno == level


def test_unexpected_error_rolls_back_the_poll(
    session_factory: sessionmaker[Session], caplog: pytest.LogCaptureFixture,
) -> None:
    broken_war = {"state": "inWar"}                 # missing every other key -> KeyError
    assert run_poll(FakeSource(war=broken_war), session_factory, "#US") is False

    assert caplog.records[-1].exc_info is not None  # full traceback was logged
    assert members_in_db(session_factory) == 0      # member sync from this poll was discarded


def test_scheduler_job_settings() -> None:
    scheduler = build_scheduler(lambda: None, minutes=10)
    (job,) = scheduler.get_jobs()

    assert job.trigger.interval == timedelta(minutes=10)
    assert job.max_instances == 1
    assert job.coalesce is True
    assert job.next_run_time is not None            # first poll runs right away
