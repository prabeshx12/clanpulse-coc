"""Tests for the HTTP API in app/main.py, using FastAPI's TestClient (no real server)."""
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker

from app.coc_client import InvalidIpError, MaintenanceError, NotFoundError
from app.db import init_db, make_engine, make_session_factory
from app.main import create_app
from app.models import Member, War, WarAttack, WarParticipant

T = datetime(2026, 11, 20, 18, 0)


def make_war(opponent: str, end_day: int, **extra: object) -> War:
    end = datetime(2026, 11, end_day, 18, 0)
    return War(
        opponent_tag=f"#{opponent}", opponent_name=opponent, team_size=2, attacks_per_member=2,
        preparation_start_time=extra.pop("prep", T), start_time=end.replace(day=end_day - 1),
        end_time=end, state=extra.pop("state", "warEnded"), result="win", clan_stars=5, opponent_stars=3, **extra,
    )


def seed(session: Session) -> dict[str, int]:
    """Two wars: one tracked live (lineup + attacks), one backfilled (summary only)."""
    alice = Member(tag="#A", name="alice", town_hall=15, role="member", first_seen=T, last_seen=T)
    bob = Member(tag="#B", name="bob", town_hall=14, role="admin", first_seen=T, last_seen=T)

    live = make_war("LIVE", 24)
    live.participants = [
        WarParticipant(member=bob, map_position=2, town_hall=14, attacks_used=0, attacks_allowed=2),
        WarParticipant(member=alice, map_position=1, town_hall=15, attacks_used=2, attacks_allowed=2),
    ]
    live.attacks = [
        WarAttack(attacker_tag="#A", defender_tag="#X1", stars=3, destruction=100, order=4, duration=90),
        WarAttack(attacker_tag="#A", defender_tag="#X2", stars=2, destruction=75, order=1, duration=150),
    ]
    old = make_war("OLD", 10, prep=None)
    session.add_all([alice, bob, live, old])
    session.commit()
    return {"live": live.id, "old": old.id}


@pytest.fixture
def factory(tmp_path: Path) -> sessionmaker[Session]:
    # A real file, not ":memory:": FastAPI runs sync endpoints in worker threads,
    # and each thread would otherwise get its own empty in-memory database.
    engine = make_engine(f"sqlite:///{tmp_path / 'test.db'}")
    init_db(engine)
    return make_session_factory(engine)


@pytest.fixture
def ids(factory: sessionmaker[Session]) -> dict[str, int]:
    with factory() as s:
        return seed(s)


class FakeCoc:
    """Stands in for CocClient: returns `player` or raises `error`, records tags asked for."""

    def __init__(self) -> None:
        self.player: dict[str, Any] = {}
        self.error: Exception | None = None
        self.asked: list[str] = []

    def get_player(self, tag: str) -> dict[str, Any]:
        self.asked.append(tag)
        if self.error:
            raise self.error
        return self.player


@pytest.fixture
def coc() -> FakeCoc:
    return FakeCoc()


@pytest.fixture
def client(factory: sessionmaker[Session], coc: FakeCoc) -> Iterator[TestClient]:
    # `with` runs the app's lifespan (startup), like a real server would.
    with TestClient(create_app(factory, coc=coc)) as c:
        yield c


def test_list_wars_newest_first(client: TestClient, ids: dict[str, int]) -> None:
    response = client.get("/api/wars")

    assert response.status_code == 200
    wars = response.json()
    assert [w["opponent_name"] for w in wars] == ["LIVE", "OLD"]
    assert wars[0]["result"] == "win"
    assert "participants" not in wars[0]          # summaries only in the list


def test_list_wars_paging(client: TestClient, ids: dict[str, int]) -> None:
    assert [w["opponent_name"] for w in client.get("/api/wars?limit=1").json()] == ["LIVE"]
    assert [w["opponent_name"] for w in client.get("/api/wars?limit=1&offset=1").json()] == ["OLD"]


@pytest.mark.parametrize("query", ["limit=0", "limit=101", "offset=-1", "limit=abc"])
def test_list_wars_rejects_bad_query(client: TestClient, query: str) -> None:
    assert client.get(f"/api/wars?{query}").status_code == 422


def test_war_detail_has_lineup_and_attacks(client: TestClient, ids: dict[str, int]) -> None:
    war = client.get(f"/api/wars/{ids['live']}").json()

    assert [p["name"] for p in war["participants"]] == ["alice", "bob"]   # by map position
    assert war["participants"][1]["missed_attacks"] == 2
    assert [a["order"] for a in war["attacks"]] == [1, 4]                  # by attack order
    assert war["attacks"][0]["attacker_name"] == "alice"


def test_backfilled_war_has_empty_lists(client: TestClient, ids: dict[str, int]) -> None:
    war = client.get(f"/api/wars/{ids['old']}").json()

    assert war["participants"] == [] and war["attacks"] == []
    assert war["preparation_start_time"] is None


def test_unknown_war_is_404(client: TestClient) -> None:
    response = client.get("/api/wars/9999")
    assert response.status_code == 404
    assert response.json() == {"detail": "War not found"}


# ---------------------------------------------------------------- members & leaderboard
# Seeded live war: alice attacked twice (3★ + 2★), bob never attacked (2 missed).

@pytest.mark.parametrize("tag", ["%23A", "A", "a"])     # encoded "#", no "#", lowercase
def test_member_wars(client: TestClient, ids: dict[str, int], tag: str) -> None:
    response = client.get(f"/api/members/{tag}/wars")

    assert response.status_code == 200
    (war,) = response.json()                       # only the live war has a lineup
    assert war["war_id"] == ids["live"]
    assert war["stars"] == 5
    assert [a["order"] for a in war["attacks"]] == [1, 4]
    assert war["missed_attacks"] == 0


def test_member_wars_missed_is_none_while_war_runs(
    client: TestClient, factory: sessionmaker[Session], ids: dict[str, int],
) -> None:
    with factory() as s:
        running = make_war("RUNNING", 26, state="inWar")
        running.participants = [WarParticipant(
            member_tag="#B", map_position=1, town_hall=14, attacks_used=0, attacks_allowed=2,
        )]
        s.add(running)
        s.commit()

    wars = client.get("/api/members/%23B/wars").json()
    assert [w["opponent_name"] for w in wars] == ["RUNNING", "LIVE"]   # newest first
    assert wars[0]["missed_attacks"] is None       # may still attack
    assert wars[1]["missed_attacks"] == 2


def test_unknown_member_is_404(client: TestClient) -> None:
    assert client.get("/api/members/%23NOPE/wars").status_code == 404


def test_leaderboard_by_stars(client: TestClient, ids: dict[str, int]) -> None:
    board = client.get("/api/leaderboard").json()

    assert [(r["rank"], r["name"]) for r in board] == [(1, "alice"), (2, "bob")]
    assert board[0]["avg_stars"] == 2.5
    assert board[1]["avg_stars"] is None           # never attacked -> last


def test_leaderboard_by_missed_and_min_attacks(client: TestClient, ids: dict[str, int]) -> None:
    assert client.get("/api/leaderboard?sort=missed").json()[0]["name"] == "bob"
    assert [r["name"] for r in client.get("/api/leaderboard?min_attacks=1").json()] == ["alice"]


def test_leaderboard_rejects_unknown_sort(client: TestClient) -> None:
    assert client.get("/api/leaderboard?sort=trophies").status_code == 422


# ---------------------------------------------------------------- live player lookup

PLAYER = {
    "tag": "#JQ80R2J9", "name": "Prabesh12", "townHallLevel": 17, "expLevel": 223,
    "trophies": 36, "bestTrophies": 5202, "warStars": 1342, "warPreference": "in",
    "role": "coLeader", "donations": 10, "donationsReceived": 20,
    "clan": {"tag": "#YQPUY28V", "name": "Nepali Solo", "clanLevel": 22},
    "leagueTier": {"id": 1, "name": "Dragon League 29"},
    "heroes": [
        {"name": "Barbarian King", "level": 99, "maxLevel": 115, "village": "home"},
        {"name": "Battle Machine", "level": 30, "maxLevel": 35, "village": "builderBase"},
    ],
    "troops": [
        {"name": "Barbarian", "level": 12, "maxLevel": 14, "village": "home"},
        {"name": "Raged Barbarian", "level": 18, "maxLevel": 20, "village": "builderBase"},
    ],
    "spells": [{"name": "Lightning Spell", "level": 9, "maxLevel": 14, "village": "home"}],
    "achievements": [{"name": "Bigger Coffers"}],          # dropped from our response
}


def test_player_lookup_trims_and_renames(client: TestClient, coc: FakeCoc) -> None:
    coc.player = PLAYER
    p = client.get("/api/players/%23JQ80R2J9").json()

    assert (p["name"], p["town_hall"], p["league"], p["role"]) == ("Prabesh12", 17, "Dragon League 29", "Co-Leader")
    assert p["clan"] == {"tag": "#YQPUY28V", "name": "Nepali Solo"}
    assert [h["name"] for h in p["heroes"]] == ["Barbarian King"]      # builder base dropped
    assert [t["name"] for t in p["troops"]] == ["Barbarian"]
    assert p["spells"][0]["max_level"] == 14
    assert "achievements" not in p


@pytest.mark.parametrize("typed", ["%23JQ80R2J9", "JQ80R2J9", "jq80r2j9", "JQ8OR2J9"])  # last: letter O
def test_player_tag_is_normalized(client: TestClient, coc: FakeCoc, typed: str) -> None:
    coc.player = PLAYER
    assert client.get(f"/api/players/{typed}").status_code == 200
    assert coc.asked == ["#JQ80R2J9"]


def test_player_without_clan(client: TestClient, coc: FakeCoc) -> None:
    coc.player = {k: v for k, v in PLAYER.items() if k not in ("clan", "role", "leagueTier")}
    p = client.get("/api/players/JQ80R2J9").json()
    assert p["clan"] is None and p["role"] is None and p["league"] is None


def test_invalid_tag_is_rejected_without_calling_api(client: TestClient, coc: FakeCoc) -> None:
    response = client.get("/api/players/ABC123")          # A, B, 1 never appear in tags
    assert response.status_code == 400
    assert coc.asked == []


@pytest.mark.parametrize(("error", "status"), [
    (NotFoundError(404, "notFound", "nope"), 404),
    (InvalidIpError(403, "accessDenied.invalidIp", "IP 1.2.3.4 not allowed"), 503),
    (MaintenanceError(503, "inMaintenance", "down"), 503),
    (httpx.ConnectTimeout("timed out"), 502),
])
def test_player_api_errors_map_to_http_status(
    client: TestClient, coc: FakeCoc, error: Exception, status: int,
) -> None:
    coc.error = error
    response = client.get("/api/players/JQ80R2J9")
    assert response.status_code == status
    assert "1.2.3.4" not in response.text                 # never leak our server's IP
