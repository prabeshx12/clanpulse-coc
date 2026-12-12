"""Live player lookup, shared by the JSON API and the player page. Nothing is stored."""
from collections.abc import Iterable
from typing import Any, Protocol

import httpx

from app.clash import TAG_PATTERN, normalize_tag, role_label
from app.coc_client import (
    CocApiError, InvalidIpError, MaintenanceError, NotFoundError, RateLimitedError,
)
from app.schemas import ClanRef, PlayerOut, UnitOut


class PlayerSource(Protocol):
    """Anything with get_player, e.g. CocClient or a fake in tests."""

    def get_player(self, player_tag: str) -> dict[str, Any]: ...


class PlayerLookupError(Exception):
    """A lookup that failed, with the HTTP status and message to show the user."""

    def __init__(self, status_code: int, detail: str) -> None:
        self.status_code = status_code
        self.detail = detail
        super().__init__(f"{status_code}: {detail}")


def fetch_player(coc: PlayerSource, raw_tag: str) -> PlayerOut:
    """Clean up the tag, fetch the player live, and trim the result.

    Raises PlayerLookupError with a status code a web response can use directly.
    """
    tag = normalize_tag(raw_tag)
    if not TAG_PATTERN.match(tag):
        # Catch typos here instead of spending an API call on a guaranteed 404.
        raise PlayerLookupError(400, f"{tag} is not a valid player tag")

    try:
        data = coc.get_player(tag)
    except NotFoundError:
        raise PlayerLookupError(404, f"No player with tag {tag}")
    except InvalidIpError:
        # Our server's problem, not the caller's. Don't echo the CoC message: it contains our IP.
        raise PlayerLookupError(503, "CoC API key is not allowed from this server's IP")
    except (RateLimitedError, MaintenanceError):
        raise PlayerLookupError(503, "CoC API is busy or under maintenance, try again later")
    except (CocApiError, httpx.TransportError):
        # 502 Bad Gateway: we're a proxy and the server behind us failed.
        raise PlayerLookupError(502, "CoC API request failed")
    return to_player_out(data)


def _units(items: Iterable[dict[str, Any]]) -> list[UnitOut]:
    """Keep only name and levels from the API's unit entries."""
    return [UnitOut(name=i["name"], level=i["level"], max_level=i["maxLevel"]) for i in items]


def to_player_out(data: dict[str, Any]) -> PlayerOut:
    """Convert the raw /players/{tag} JSON into our trimmed PlayerOut."""
    clan = data.get("clan")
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
        role=role_label(data.get("role")),
        donations=data.get("donations", 0),
        donations_received=data.get("donationsReceived", 0),
        heroes=_units(h for h in data.get("heroes", []) if h.get("village") == "home"),
        troops=_units(t for t in data.get("troops", []) if t.get("village") == "home"),
        spells=_units(data.get("spells", [])),
    )
