"""Backfill past war results from /warlog.

    python -m app.backfill

The war log only has summaries (result, stars, destruction): no lineup and no
attacks. So backfilled wars have no participants; the collector fills those in
only for wars it sees live. Safe to run again: known wars are skipped.
"""
from collections import Counter
from collections.abc import Iterator
from datetime import datetime, timedelta
from typing import Any, Protocol

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.collector import parse_coc_time
from app.models import War

# Regular war battle days are always 24h; the war log has no start time, so we derive it.
BATTLE_DAY = timedelta(hours=24)

# The war log's endTime can differ from /currentwar's by a second or so,
# so an existing war matches if its end_time is within this window.
MATCH_WINDOW = timedelta(minutes=10)


class WarLogSource(Protocol):
    """Anything with get_war_log, e.g. CocClient or a fake in tests."""

    def get_war_log(
        self, clan_tag: str, limit: int | None = None, after: str | None = None,
    ) -> dict[str, Any]: ...


def iter_war_log(
    source: WarLogSource, clan_tag: str, page_size: int = 50, max_pages: int = 20,
) -> Iterator[dict[str, Any]]:
    """Yield war log entries newest first, following the `after` cursor page by page."""
    after = None
    for _ in range(max_pages):
        page = source.get_war_log(clan_tag, limit=page_size, after=after)
        yield from page.get("items", [])
        # No "after" cursor means this was the last page.
        after = page.get("paging", {}).get("cursors", {}).get("after")
        if not after:
            return


def find_existing_war(session: Session, opponent_tag: str, end_time: datetime) -> War | None:
    """Find a stored war against this opponent that ended at (about) this time."""
    return session.scalars(
        select(War).where(
            War.opponent_tag == opponent_tag,
            War.end_time.between(end_time - MATCH_WINDOW, end_time + MATCH_WINDOW),
        )
    ).first()


def backfill_entry(session: Session, entry: dict[str, Any]) -> str:
    """Store one war log entry. Returns "added", "exists" or "skipped"."""
    clan, opponent = entry["clan"], entry["opponent"]

    # CWL shows up as one summary entry for the whole league week:
    # no opponent tag, no result. It isn't a single war, so skip it.
    if "tag" not in opponent or entry.get("result") is None:
        return "skipped"

    end_time = parse_coc_time(entry["endTime"])
    war = find_existing_war(session, opponent["tag"], end_time)
    if war is not None:
        # Already stored (probably by the live collector, with full detail): keep it.
        if war.result is None:
            war.result = entry["result"]
        return "exists"

    session.add(War(
        opponent_tag=opponent["tag"],
        opponent_name=opponent["name"],
        team_size=entry["teamSize"],
        attacks_per_member=entry.get("attacksPerMember", 2),  # very old entries lack it
        preparation_start_time=None,                         # not in the war log
        start_time=end_time - BATTLE_DAY,
        end_time=end_time,
        state="warEnded",
        result=entry["result"],
        clan_stars=clan["stars"],
        clan_destruction=clan["destructionPercentage"],
        opponent_stars=opponent["stars"],
        opponent_destruction=opponent["destructionPercentage"],
    ))
    return "added"


def backfill(
    source: WarLogSource, session: Session, clan_tag: str,
    page_size: int = 50, max_pages: int = 20,
) -> Counter[str]:
    """Backfill the whole war log in one transaction. Returns counts per outcome."""
    counts: Counter[str] = Counter()
    for entry in iter_war_log(source, clan_tag, page_size, max_pages):
        counts[backfill_entry(session, entry)] += 1
    session.commit()
    return counts


if __name__ == "__main__":
    from app.coc_client import AccessDeniedError, CocClient, InvalidIpError
    from app.config import get_settings
    from app.db import init_db, make_engine, make_session_factory

    settings = get_settings()
    engine = make_engine(settings.database_url)
    init_db(engine)

    with CocClient(settings.coc_api_key) as client, make_session_factory(engine)() as session:
        try:
            counts = backfill(client, session, settings.clan_tag)
        except InvalidIpError as exc:           # before AccessDeniedError: it's a subclass
            raise SystemExit(f"API key rejected for this IP: {exc.message}")
        except AccessDeniedError:
            raise SystemExit("War log is private. Make it public in the clan settings.")

    print(f"added {counts['added']}, already stored {counts['exists']}, skipped {counts['skipped']}")
