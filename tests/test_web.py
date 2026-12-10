"""Tests for the HTML pages in app/web.py. They check what's in the HTML, not how it looks."""
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker

from app import web
from app.models import WarParticipant
from tests.factories import make_war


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
