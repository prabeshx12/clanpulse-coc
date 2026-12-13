"""Run the collector on a fixed interval, forever, until Ctrl+C.

    python -m app.scheduler

One poll = the regular war (app.collector.collect) + CWL wars (app.cwl.collect_cwl).
A failed poll is logged and skipped; the next one still runs on schedule.
"""
import logging
import sys
from collections.abc import Callable
from datetime import datetime
from typing import Protocol

from apscheduler.schedulers.blocking import BlockingScheduler
from sqlalchemy.orm import Session, sessionmaker

from app.coc_client import CocApiError, InvalidIpError
from app.collector import WarSource, collect
from app.cwl import CwlCache, CwlSource, collect_cwl

log = logging.getLogger("clanpulse")


class PollSource(WarSource, CwlSource, Protocol):
    """What one poll needs from the API client: regular war + CWL methods."""


def setup_logging(level: int = logging.INFO) -> None:
    """Log to stdout with timestamps. Under systemd/Docker, stdout ends up in the logs."""
    # Opponent and member names often contain Unicode; Windows consoles default to cp1252.
    sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        stream=sys.stdout,
    )
    # APScheduler logs every job start/finish and httpx every request at INFO;
    # our own "Poll ok/failed" line already says what happened.
    logging.getLogger("apscheduler").setLevel(logging.WARNING)
    logging.getLogger("httpx").setLevel(logging.WARNING)


def run_poll(
    source: PollSource, session_factory: sessionmaker[Session], clan_tag: str,
    cwl_cache: CwlCache | None = None,
) -> bool:
    """Run one poll and log the outcome. Never raises, so one bad poll can't stop the schedule.

    Returns True if the poll succeeded (handy for tests).
    """
    try:
        # A new session per poll: if this poll fails, its half-done changes are
        # discarded when the session closes, and the next poll starts clean.
        with session_factory() as session:
            war = collect(source, session, clan_tag)
            if war is None:
                log.info("Poll ok: not in war")
            else:
                log.info(
                    "Poll ok: vs %s [%s] %d-%d, %d attacks stored",
                    war.opponent_name, war.state, war.clan_stars, war.opponent_stars,
                    len(war.attacks),
                )
            # During CWL, /currentwar says "notInWar"; the league wars come from here.
            for cwl in collect_cwl(source, session, clan_tag, cwl_cache):
                log.info(
                    "CWL: vs %s [%s] %d-%d, %d attacks stored",
                    cwl.opponent_name, cwl.state, cwl.clan_stars, cwl.opponent_stars,
                    len(cwl.attacks),
                )
        return True
    except InvalidIpError as exc:
        # Won't fix itself: the key needs the new IP in the developer portal.
        log.error("API key rejected for this IP, update it at developer.clashofclans.com: %s", exc.message)
    except CocApiError as exc:
        # coc_client already retried 429/503; this is what's left after retries.
        log.warning("Poll failed with API error %s %s: %s", exc.status_code, exc.reason, exc.message)
    except Exception:
        # Anything else (DB error, unexpected payload): log the full traceback, keep going.
        log.exception("Poll failed with an unexpected error")
    return False


def build_scheduler(poll: Callable[[], object], minutes: int) -> BlockingScheduler:
    """Create a scheduler that runs `poll` every `minutes`, first run immediately."""
    scheduler = BlockingScheduler(timezone="UTC")
    scheduler.add_job(
        poll,
        "interval",
        minutes=minutes,
        id="collect",
        next_run_time=datetime.now().astimezone(),   # don't wait a full interval for the first poll
        max_instances=1,      # never run two polls at once if one is slow
        coalesce=True,        # after a sleep/pause, run once instead of catching up on every missed run
    )
    return scheduler


def main() -> None:
    """Wire settings, DB and API client together and start polling."""
    from app.coc_client import CocClient
    from app.config import get_settings
    from app.db import init_db, make_engine, make_session_factory

    setup_logging()
    settings = get_settings()    # already refuses POLL_MINUTES < 5
    engine = make_engine(settings.database_url)
    init_db(engine)
    session_factory = make_session_factory(engine)

    # One client for the whole process: the connection is reused across polls.
    # One CWL cache too, so finished and other clans' league wars aren't refetched every poll.
    cwl_cache: CwlCache = {}
    with CocClient(settings.coc_api_key) as client:
        scheduler = build_scheduler(
            lambda: run_poll(client, session_factory, settings.clan_tag, cwl_cache),
            settings.poll_minutes,
        )
        log.info("Polling %s every %d minutes. Ctrl+C to stop.", settings.clan_tag, settings.poll_minutes)
        try:
            scheduler.start()        # blocks here
        except (KeyboardInterrupt, SystemExit):
            log.info("Stopping")


if __name__ == "__main__":
    main()
