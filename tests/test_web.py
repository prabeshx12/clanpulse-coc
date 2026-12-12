"""Tests for the HTML pages in app/web.py. They check what's in the HTML, not how it looks."""
import json
import re
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker

from app import web
from app.models import Member, WarAttack, WarParticipant
from app.coc_client import InvalidIpError, NotFoundError
from tests.factories import T, FakeCoc, make_war


def test_home_redirects_to_wars(client: TestClient) -> None:
    response = client.get("/", follow_redirects=False)
    assert response.status_code == 307
    assert response.headers["location"] == "/wars"


def test_war_history_lists_wars_newest_first(client: TestClient, ids: dict[str, int]) -> None:
    response = client.get("/wars")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    html = response.text
    assert html.index("LIVE") < html.index("OLD")           # newest first
    assert "<title>War history · ClanPulse</title>" in html
    assert 'href="/wars" aria-current="page"' in html       # nav highlights this page
    assert "Supercell" in html                              # footer from base.html


def test_war_history_marks_full_vs_summary(client: TestClient, ids: dict[str, int]) -> None:
    rows = client.get("/wars").text.split("<tr>")[2:]       # skip header row
    assert "full" in rows[0]                                # LIVE has a lineup
    assert "summary" in rows[1]                             # OLD was backfilled


def test_record_line(client: TestClient, factory: sessionmaker[Session]) -> None:
    with factory() as s:
        s.add_all([make_war("A", 10), make_war("B", 11), make_war("C", 12, result="lose"),
                   make_war("D", 13, result=None, state="inWar")])     # running: not counted
        s.commit()

    html = client.get("/wars").text
    assert "2 W" in html and "1 L" in html and "0 T" in html
    assert "67% win rate over 3 wars" in html
    assert "inWar" in html                                  # running war shows its state


def test_paging(client: TestClient, factory: sessionmaker[Session], monkeypatch) -> None:
    monkeypatch.setattr(web, "PAGE_SIZE", 2)
    with factory() as s:
        s.add_all([make_war(f"W{day}", day) for day in range(10, 15)])  # 5 wars
        s.commit()

    first = client.get("/wars").text
    assert "W14" in first and "W13" in first and "W12" not in first
    assert "Older →" in first and "← Newer" not in first

    last = client.get("/wars?page=3").text
    assert "W10" in last and "Older →" not in last and "← Newer" in last


def test_opponent_names_are_escaped(client: TestClient, factory: sessionmaker[Session]) -> None:
    with factory() as s:
        s.add(make_war("<script>alert(1)</script>", 10))
        s.commit()

    html = client.get("/wars").text
    assert "<script>alert(1)</script>" not in html
    assert "&lt;script&gt;" in html


def test_empty_state(client: TestClient) -> None:
    assert "No wars stored yet" in client.get("/wars").text


def test_stylesheet_is_served(client: TestClient) -> None:
    response = client.get("/static/style.css")
    assert response.status_code == 200
    assert "--accent" in response.text



# ---------------------------------------------------------------- war detail page
# Seeded live war: alice (#1) attacked twice (order 1: 2★ 75%, order 4: 3★ 100%),
# bob (#2) never attacked, so he missed 2.

def test_history_links_to_detail(client: TestClient, ids: dict[str, int]) -> None:
    assert f'href="/wars/{ids['live']}"' in client.get("/wars").text


def test_detail_lineup_highlights_missed(client: TestClient, ids: dict[str, int]) -> None:
    html = client.get(f"/wars/{ids['live']}").text

    assert "<title>vs LIVE · ClanPulse</title>" in html
    assert html.index("alice") < html.index("bob")          # by map position
    assert "2 attacks missed." in html
    rows = html.split("<tr")
    bob_row = next(r for r in rows if "bob" in r and "<td" in r)
    alice_row = next(r for r in rows if "alice" in r and "2/2" in r)
    assert 'class="missed"' in bob_row
    assert 'class="missed"' not in alice_row


def test_detail_attacks_in_order_with_stars_and_time(client: TestClient, ids: dict[str, int]) -> None:
    html = client.get(f"/wars/{ids['live']}").text
    attacks = html[html.index("<h2>Attacks</h2>"):]

    assert attacks.index("★★☆") < attacks.index("★★★")      # order 1 (2★) before order 4 (3★)
    assert "#1 alice" in attacks
    assert "2:30" in attacks                                # 150 seconds
    assert "75%" in attacks


def test_detail_running_war_highlights_nothing(
    client: TestClient, factory: sessionmaker[Session], ids: dict[str, int],
) -> None:
    with factory() as s:
        war = make_war("RUNNING", 26, state="inWar", result=None)
        war.participants = [WarParticipant(
            member_tag="#B", map_position=1, town_hall=14, attacks_used=0, attacks_allowed=2,
        )]
        s.add(war)
        s.commit()
        war_id = war.id

    html = client.get(f"/wars/{war_id}").text
    assert 'class="missed"' not in html
    assert "War in progress" in html
    assert "No attacks yet." in html


def test_detail_backfilled_war_says_summary_only(client: TestClient, ids: dict[str, int]) -> None:
    html = client.get(f"/wars/{ids['old']}").text
    assert "Summary only" in html
    assert "<h2>Lineup</h2>" not in html


def test_detail_unknown_war_is_html_404(client: TestClient) -> None:
    response = client.get("/wars/9999")
    assert response.status_code == 404
    assert response.headers["content-type"].startswith("text/html")
    assert "isn't in the database" in response.text


def test_template_filters() -> None:
    assert web.stars_filter(0) == "☆☆☆"
    assert web.stars_filter(3) == "★★★"
    assert web.duration_filter(65) == "1:05"
    assert web.duration_filter(180) == "3:00"



# ---------------------------------------------------------------- member page

def chart_data(html: str) -> dict:
    """Pull the JSON the page hands to Chart.js out of its <script> tag."""
    match = re.search(r'<script id="chart-data" type="application/json">(.*?)</script>', html, re.S)
    assert match, "no chart data on the page"
    return json.loads(match.group(1))


def test_member_page_stats_and_chart(client: TestClient, ids: dict[str, int]) -> None:
    html = client.get("/members/A").text

    assert "<title>alice · ClanPulse</title>" in html
    assert "2.50" in html and "50%" in html                # avg stars, triple rate
    data = chart_data(html)
    assert data["stars"] == [5]                            # 2★ + 3★ in the LIVE war
    assert data["max_stars"] == [6]
    assert data["destruction"] == [87.5]                   # (75 + 100) / 2
    assert data["missed"] == [0]
    assert f'href="/wars/{ids['live']}"' in html


def test_member_page_highlights_missed(client: TestClient, ids: dict[str, int]) -> None:
    html = client.get("/members/%23B").text                # encoded "#" works too
    assert 'class="missed"' in html
    assert 'class="tile bad"' in html
    assert chart_data(html)["missed"] == [2]


def test_running_war_listed_but_not_charted(
    client: TestClient, factory: sessionmaker[Session], ids: dict[str, int],
) -> None:
    with factory() as s:
        war = make_war("RUNNING", 26, state="inWar", result=None)
        war.participants = [WarParticipant(
            member_tag="#A", map_position=1, town_hall=15, attacks_used=1, attacks_allowed=2,
        )]
        war.attacks = [WarAttack(attacker_tag="#A", defender_tag="#D", stars=1,
                                 destruction=40, order=1, duration=60)]
        s.add(war)
        s.commit()

    html = client.get("/members/A").text
    assert "RUNNING" in html                               # in the table
    assert chart_data(html)["stars"] == [5]                # but not in the chart


def test_member_without_tracked_wars(client: TestClient, factory: sessionmaker[Session]) -> None:
    with factory() as s:
        s.add(Member(tag="#C", name="carol", town_hall=12, role="admin", first_seen=T, last_seen=T))
        s.commit()

    html = client.get("/members/C").text
    assert "Elder" in html                                 # role shown with its game label
    assert "No tracked wars yet" in html
    assert "stars-chart" not in html


def test_chart_data_cannot_break_out_of_script(
    client: TestClient, factory: sessionmaker[Session], ids: dict[str, int],
) -> None:
    evil = "</script><script>alert(1)</script>"
    with factory() as s:
        war = make_war("X", 12)
        war.opponent_name = evil
        war.participants = [WarParticipant(
            member_tag="#A", map_position=1, town_hall=15, attacks_used=0, attacks_allowed=2,
        )]
        s.add(war)
        s.commit()

    html = client.get("/members/A").text
    assert evil not in html
    assert any(evil in label for label in chart_data(html)["labels"])   # still intact as data


def test_unknown_member_is_html_404(client: TestClient) -> None:
    response = client.get("/members/NOPE")
    assert response.status_code == 404
    assert "That member isn't in the database" in response.text


def test_war_detail_links_to_member_pages(client: TestClient, ids: dict[str, int]) -> None:
    assert 'href="/members/A"' in client.get(f"/wars/{ids['live']}").text



# ---------------------------------------------------------------- player lookup page

PLAYER = {
    "tag": "#JQ80R2J9", "name": "Prabesh12", "townHallLevel": 17, "expLevel": 223,
    "trophies": 36, "bestTrophies": 5202, "warStars": 1342, "warPreference": "in",
    "role": "coLeader", "donations": 10, "donationsReceived": 20,
    "clan": {"tag": "#YQPUY28V", "name": "Nepali Solo"},
    "leagueTier": {"name": "Dragon League 29"},
    "heroes": [{"name": "Barbarian King", "level": 99, "maxLevel": 115, "village": "home"}],
    "troops": [{"name": "Barbarian", "level": 14, "maxLevel": 14, "village": "home"}],
    "spells": [],
}


def test_player_page_without_search(client: TestClient, coc: FakeCoc) -> None:
    html = client.get("/players").text
    assert '<form class="search" method="get" action="/players">' in html
    assert "Enter a player tag" in html
    assert 'href="/players" aria-current="page"' in html
    assert coc.asked == []                                   # no API call yet


def test_player_page_shows_profile(client: TestClient, coc: FakeCoc) -> None:
    coc.player = PLAYER
    html = client.get("/players?tag=jq8or2j9").text          # lowercase + letter O

    assert coc.asked == ["#JQ80R2J9"]
    assert "<title>Prabesh12 · ClanPulse</title>" in html
    assert "Co-Leader of Nepali Solo" in html
    assert "TH17" in html and "1342" in html
    assert "Barbarian King" in html and "99/115" in html
    assert 'class="unit maxed"' in html                      # Barbarian 14/14
    assert "<h2>Spells</h2>" not in html                     # empty list: no section
    assert "war history" not in html                         # not one of our members


def test_player_page_links_tracked_members(
    client: TestClient, coc: FakeCoc, factory: sessionmaker[Session],
) -> None:
    with factory() as s:
        s.add(Member(tag="#JQ80R2J9", name="Prabesh12", town_hall=17, role="coLeader",
                     first_seen=T, last_seen=T))
        s.commit()
    coc.player = PLAYER
    assert 'href="/members/JQ80R2J9"' in client.get("/players?tag=JQ80R2J9").text


def test_player_page_invalid_tag(client: TestClient, coc: FakeCoc) -> None:
    response = client.get("/players?tag=ABC")
    assert response.status_code == 400
    assert "#ABC is not a valid player tag" in response.text
    assert 'value="ABC"' in response.text                    # what they typed stays in the box
    assert coc.asked == []


def test_player_page_api_errors(client: TestClient, coc: FakeCoc) -> None:
    coc.error = NotFoundError(404, "notFound", "nope")
    response = client.get("/players?tag=2PP")
    assert response.status_code == 404
    assert "No player with tag #2PP" in response.text

    coc.error = InvalidIpError(403, "accessDenied.invalidIp", "IP 1.2.3.4 not allowed")
    response = client.get("/players?tag=2PP")
    assert response.status_code == 503
    assert "1.2.3.4" not in response.text


# ---------------------------------------------------------------- "last updated"

@pytest.mark.parametrize(("seconds", "text"), [
    (5, "just now"), (60 * 12, "12 min ago"), (3600 * 3, "3 h ago"),
    (86400, "1 day ago"), (86400 * 9, "9 days ago"),
])
def test_ago(seconds: int, text: str) -> None:
    now = datetime(2026, 12, 12, 12, 0)
    assert web.ago(now - timedelta(seconds=seconds), now) == text


def test_never_updated_when_no_poll_has_run(client: TestClient) -> None:
    html = client.get("/wars").text
    assert "Never updated" in html
    assert 'class="updated stale"' in html


def test_last_updated_from_newest_member_sync(
    client: TestClient, factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch,
) -> None:
    polled = datetime(2026, 12, 12, 12, 0)
    with factory() as s:
        s.add(Member(tag="#A", name="a", town_hall=15, role="member", first_seen=T, last_seen=T))
        s.add(Member(tag="#B", name="b", town_hall=15, role="member", first_seen=T, last_seen=polled))
        s.commit()

    monkeypatch.setattr(web, "utc_now", lambda: polled + timedelta(minutes=12))
    html = client.get("/wars").text
    assert "Updated 12 min ago" in html
    assert 'class="updated"' in html                         # fresh: no warning

    monkeypatch.setattr(web, "utc_now", lambda: polled + timedelta(hours=5))
    assert 'class="updated stale"' in client.get("/wars").text
