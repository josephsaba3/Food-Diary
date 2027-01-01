"""Swim, bike and run equipment: dates, distance readings, and the Garmin workouts added to them."""
import json
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from app import equipment
from app.models import HealthActivity
from tests.test_app import app, client, oauth_grant  # noqa: F401  (fixtures)

URL = "/api/equipment"


def now():
    return datetime.now(ZoneInfo("Australia/Sydney"))


def gear(sport="run", name="Runners", **changes):
    return {"sport": sport, "name": name, "expected_version": 0, **changes}


@pytest.fixture
def workout(app):
    def add(number, kind, start, km):
        day = start.date()
        summary = {"id": number, "date": day.isoformat(), "start": start.strftime("%Y-%m-%dT%H:%M"), "type": kind, "distance_km": km, "duration_minutes": 30}
        with app.state.sessions.begin() as db:
            db.add(HealthActivity(activity_id=number, day=day, summary=json.dumps(summary)))
    return add


def items(app):
    with app.state.sessions() as db:
        return {i["name"]: i for i in equipment.listed(db, now().date() + timedelta(days=2))}


def test_a_reading_grows_with_later_runs_only(client, app, workout):
    workout(1, "running", now() - timedelta(hours=3), 9)  # already in the reading
    saved = client.post(URL, json=gear(km=185, note="Bought in late 2025")).json()
    assert saved["total_km"] == 185 and saved["day"] is None and saved["workouts_since"] == 0
    workout(2, "trail_running", now() + timedelta(hours=1), 6.04)
    workout(3, "treadmill_running", now() + timedelta(hours=2), 4)
    for number, kind in enumerate(("walking", "road_biking", "multi_sport", "lap_swimming"), 4):
        workout(number, kind, now() + timedelta(hours=3), 50)
    assert items(app)["Runners"]["total_km"] == 195 and items(app)["Runners"]["workouts_since"] == 2
    # Leaving the distance out of an edit keeps the reading and what's been added since; null starts from the date.
    edited = client.put(f"{URL}/{saved['id']}", json=gear(note="Blue pair", expected_version=1)).json()
    assert edited["version"] == 2 and edited["reading_km"] == 185 and edited["reading_at"] == saved["reading_at"]
    assert items(app)["Runners"]["total_km"] == 195
    client.put(f"{URL}/{saved['id']}", json=gear(km=None, day=str(now().date() + timedelta(days=-1)), expected_version=2))
    assert items(app)["Runners"]["reading_km"] is None and items(app)["Runners"]["workouts_since"] == 3


def test_without_a_reading_distance_counts_from_the_date(client, app, workout):
    day = now().date() - timedelta(days=3)
    for offset, number in ((-1, 1), (0, 2), (1, 3)):
        workout(number, "road_biking", datetime.combine(day + timedelta(days=offset), datetime.min.time()).replace(hour=7), 40.5)
    for name, changes in (("Tyres", {"event": "replaced", "day": str(day)}), ("Race wheels", {"day": str(day), "count_workouts": False}), ("Helmet", {})):
        assert client.post(URL, json=gear("bike", name, **changes)).status_code == 200
    found = items(app)
    assert found["Tyres"]["total_km"] == 81 and found["Tyres"]["workouts_since"] == 2
    assert found["Race wheels"]["total_km"] is None and found["Helmet"]["total_km"] is None


def test_checks_conflicts_and_removal(client):
    assert client.post(URL, json=gear(day=str(now().date() + timedelta(days=1)))).status_code == 400
    for wrong in ({"sport": "row"}, {"name": " "}, {"km": -1}, {"event": "lost"}):
        assert client.post(URL, json=gear(**wrong)).status_code == 422
    saved = client.post(URL, json=gear()).json()
    assert client.put(f"{URL}/{saved['id']}", json=gear(name="Racers", expected_version=1)).json()["version"] == 2
    assert client.put(f"{URL}/{saved['id']}", json=gear(name="Stale", expected_version=1)).status_code == 409
    assert client.delete(f"{URL}/{saved['id']}?version=1").status_code == 409
    assert client.delete(f"{URL}/{saved['id']}?version=2").status_code == 204
    client.headers.pop("X-CSRF-Token")
    assert client.post(URL, json=gear()).status_code == 403


def test_the_training_page_shows_equipment_as_of_now(client):
    assert client.get("/training").text.count("Nothing added yet.") == 3
    client.post(URL, json=gear("swim", "Briefs <b>", day="2026-09-28"))
    client.post(URL, json=gear(km=1185.5, note="Bought in late 2025"))
    page = client.get("/training").text
    assert "Briefs &lt;b&gt;" in page and "Bought 28 Sep 2026 · 0 swims since" in page
    assert "<b>1,185.5</b> km" in page and "Bought in late 2025" in page and page.count("Nothing added yet.") == 1
    assert 'id="equipment"' not in client.get(f"/training?end={now().date() - timedelta(days=5)}").text


def test_claude_reads_and_saves_equipment(client):
    token = client.post("/oauth/token", data=oauth_grant(client)).json()["access_token"]
    headers = {"Authorization": "Bearer " + token, "Accept": "application/json, text/event-stream"}

    def tool(name, arguments):
        result = client.post("/mcp", headers=headers, json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                             "params": {"name": name, "arguments": arguments}}).json()["result"]
        return None if result.get("isError") else [json.loads(part["text"]) for part in result["content"]]
    saved, = tool("save_equipment", {"item": gear(km=185)})
    edited, = tool("save_equipment", {"id": saved["id"], "item": gear(note="Blue", expected_version=1)})
    assert edited["reading_km"] == 185 and edited["note"] == "Blue"  # km left out, so it's kept
    assert tool("get_equipment", {}) == [edited]
    assert tool("save_equipment", {"id": saved["id"], "item": gear(expected_version=1)}) is None  # stale
    assert tool("save_equipment", {"item": gear(day=str(now().date() + timedelta(days=1)))}) is None
