"""The training plan: saving it, the workouts that tick it off, and where it shows."""
import json
from datetime import date, timedelta

import pytest

from app import plan
from app.models import HealthActivity, PlannedSession
from app.schemas import PlannedSessionInput
from tests.test_app import app, client, oauth_grant  # noqa: F401  (fixtures)
from tests.test_equipment import now

MON = date(2026, 9, 7)  # a made-up week that's over


def planned(offset, sport, title="Session", minutes=40, **more):
    return {"day": str(MON + timedelta(days=offset)), "sport": sport, "title": title, "minutes": minutes, **more}


@pytest.fixture
def workout(app):
    def add(number, kind, day, minutes, **more):
        summary = {"id": number, "date": str(day), "start": f"{day}T07:00", "name": f"Workout {number}", "type": kind, "duration_minutes": minutes, **more}
        with app.state.sessions.begin() as db:
            db.add(HealthActivity(activity_id=number, day=day, summary=json.dumps(summary)))
    return add


def save(app, *items):
    with app.state.sessions() as db:
        return plan.save(db, [PlannedSessionInput(**i) for i in items])


def read(app, today=MON + timedelta(days=30), **between):
    with app.state.sessions() as db:
        return {s["title"]: s for s in plan.listed(db, today, **between)}


def matched(app, **options):
    return {title: (s["status"], s["workout"] and s["workout"]["id"]) for title, s in read(app, **options).items()}


def test_same_day_first_then_the_same_week(app, workout):
    save(app, planned(1, "swim", "Tue swim"), planned(3, "swim", "Thu swim"), planned(2, "bike", "Wed ride", 60), planned(4, "run", "Fri run"),
         planned(5, "run", "Sat run"), planned(6, "bike", "Sun ride", 90), planned(7, "run", "Next week"), planned(0, "rest", "Rest", None))
    workout(1, "lap_swimming", MON + timedelta(days=3), 30)        # Thursday's, though Tuesday's is open too
    workout(2, "road_biking", MON, 12)                             # too short to be another day's ride
    workout(3, "indoor_cycling", MON + timedelta(days=4), 58)      # Wednesday's ride, two days late
    workout(4, "running", MON + timedelta(days=5), 5)              # Saturday's, but barely started
    workout(5, "road_biking", MON + timedelta(days=6), 88)
    workout(6, "walking", MON + timedelta(days=4), 40)
    workout(7, "running", MON - timedelta(days=1), 40)             # the week before
    assert matched(app) == {"Rest": (None, None), "Tue swim": ("not_recorded", None), "Wed ride": ("done", 3), "Thu swim": ("done", 1),
                            "Fri run": ("not_recorded", None), "Sat run": ("partly_done", 4), "Sun ride": ("done", 5), "Next week": ("not_recorded", None)}
    # Reading one day still matches across its week.
    wednesday = MON + timedelta(days=2)
    assert matched(app, start=wednesday, end=wednesday) == {"Wed ride": ("done", 3)}


def test_two_workouts_on_a_day_and_a_second_one_for_later(app, workout):
    save(app, planned(1, "run", "Tue", 30), planned(3, "run", "Thu", 30))
    workout(1, "running", MON + timedelta(days=1), 16)
    workout(2, "running", MON + timedelta(days=1), 29)
    assert matched(app) == {"Tue": ("done", 2), "Thu": ("done", 1)}


@pytest.mark.parametrize("legs", [True, False])
def test_a_race_takes_its_own_entry_and_its_legs(app, workout, legs):
    save(app, planned(6, "race", "Race", None), planned(4, "run", "Fri run", 20))
    sunday = MON + timedelta(days=6)
    workout(1, "multi_sport", sunday, 90)
    if legs:
        for number, kind in enumerate(("open_water_swimming", "road_biking", "running"), 2):
            workout(number, kind, sunday, 30, parent_id=1)
    assert matched(app) == {"Fri run": ("not_recorded", None), "Race": ("done", 1)}


def test_the_owners_word_and_days_ahead(app, workout):
    ids = {s["title"]: s for s in save(app, planned(1, "swim", "A"), planned(2, "swim", "B"), planned(3, "run", "C"))}
    assert matched(app, today=MON + timedelta(days=2)) == {"A": ("not_recorded", None), "B": ("to_do", None), "C": ("planned", None)}
    save(app, {"id": ids["A"]["id"], "expected_version": 1, "mark": "skipped"}, {"id": ids["C"]["id"], "expected_version": 1, "mark": "done"})
    workout(1, "lap_swimming", MON + timedelta(days=1), 40)
    assert matched(app) == {"A": ("skipped", None), "B": ("done", 1), "C": ("done", None)}  # a skipped session takes no workout
    save(app, {"id": ids["A"]["id"], "expected_version": 2, "mark": None})
    assert matched(app)["A"] == ("done", 1)


def test_changes_keep_what_is_left_out_and_save_together(app):
    first, second = save(app, planned(1, "run", "One", target="Under 150 bpm", detail="Easy"), planned(2, "run", "Two"))
    save(app, {"id": first["id"], "expected_version": 1, "day": "2026-09-10"})
    one = read(app)["One"]
    assert (one["day"], one["minutes"], one["target"], one["detail"], one["version"]) == ("2026-09-10", 40, "Under 150 bpm", "Easy", 2)
    with pytest.raises(plan.ConflictError):  # the second is stale, so the first isn't saved either
        save(app, {"id": second["id"], "expected_version": 1, "minutes": 5}, {"id": first["id"], "expected_version": 1, "minutes": 5})
    with pytest.raises(plan.ConflictError):
        save(app, planned(5, "run", "Three"), planned(2, "run", "Two"))  # a repeat of one already there
    found = read(app)
    assert set(found) == {"One", "Two"} and found["Two"]["minutes"] == 40
    for wrong in ({"sport": "run", "title": "No day"}, planned(1, "row"), planned(1, "run", " "), {**planned(1, "run"), "expected_version": 2}):
        with pytest.raises(ValueError):
            PlannedSessionInput(**wrong)


def test_a_plan_file_never_lands_on_another_plan(client, app):
    url, body = "/api/training/plan", {"format": "training-plan-v1", "sessions": [planned(1, "run"), planned(8, "swim")]}
    assert "Import plan" in client.get("/settings").text
    assert client.post(url, json={**body, "format": "x"}).status_code == 422
    assert client.post(url, json={**body, "sessions": [{"id": 1, **planned(1, "run")}]}).status_code == 422
    assert client.post(url, json=body).json() == {"saved": 2}
    assert client.post(url, json=body).status_code == 409
    assert "2 sessions, 8 September 2026 to 15 September 2026" in client.get("/settings").text
    token = client.headers.pop("X-CSRF-Token")
    assert client.post(url, json=body).status_code == 403 and client.delete(url).status_code == 403
    client.headers["X-CSRF-Token"] = token
    assert client.delete(url).status_code == 204
    with app.state.sessions() as db:
        assert db.query(PlannedSession).count() == 0


def test_day_and_training_show_the_plan_and_the_report_doesnt(client, app, workout):
    assert "Planned training" not in client.get("/").text and 'id="plan"' not in client.get("/training").text
    today = now().date()
    week = plan.monday(today)
    save(app, {"day": str(today), "sport": "run", "title": "Run <1> min", "minutes": 24, "target": "Under 150 bpm"},
         {"day": str(week - timedelta(days=7)), "sport": "swim", "title": "Old swim"},
         {"day": str(week + timedelta(days=9)), "sport": "swim", "title": "Time trial", "test": True},
         {"day": str(week + timedelta(days=20)), "sport": "race", "title": "Big race"})
    page = client.get("/").text
    assert "Planned training" in page and "Run &lt;1&gt; min" in page and "24 min · Under 150 bpm" in page and "To do" in page
    assert "Time trial" not in page
    workout(5, "running", today, 25, distance_km=3, avg_hr=148)
    page = client.get("/").text
    assert "3 km, 25 min, 148 bpm" in page and '<a href="/training/5" class="plan-row done">' in page
    page = client.get("/training").text
    assert "<b>Week 2</b>" in page and "1 of 1 done" in page and "1 earlier week" in page and "Weeks ahead" in page
    assert page.count('class="plan-week"') == 3 and ">Test</em>" in page and ">Race</em>" in page
    assert 'id="plan"' not in client.get(f"/training?end={today - timedelta(days=3)}").text
    assert "Under 150 bpm" not in client.get("/report?notes=1&watch=1").text


def test_before_and_after_the_plan():
    one = [{"id": 1, "day": str(MON), "sport": "run", "title": "x", "minutes": 90, "target": "", "detail": "", "test": False, "status": "planned", "workout": None}]
    before, after = plan.view(one, MON - timedelta(days=5)), plan.view(one, MON + timedelta(days=7))
    assert before["current"]["n"] == 1 and not before["started"] and not before["ahead"] and before["current"]["hours"] == "1h 30m"
    assert after["current"] is None and len(after["past"]) == 1
    assert plan.view([], MON) is None


def test_claude_loads_reads_and_moves_sessions(client):
    token = client.post("/oauth/token", data=oauth_grant(client)).json()["access_token"]
    headers = {"Authorization": "Bearer " + token, "Accept": "application/json, text/event-stream"}

    def tool(name, arguments):
        result = client.post("/mcp", headers=headers, json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                             "params": {"name": name, "arguments": arguments}}).json()["result"]
        return None if result.get("isError") else [json.loads(part["text"]) for part in result["content"]]
    saved = tool("save_training_sessions", {"items": [planned(1, "swim", "Swim"), planned(2, "bike", "Ride")]})
    assert [s["title"] for s in saved] == ["Swim", "Ride"]
    assert tool("save_training_sessions", {"items": [{"id": saved[0]["id"], "expected_version": 1, "day": str(MON + timedelta(days=4))}]})[0]["version"] == 2
    found, = tool("get_training_plan", {"start": str(MON), "end": str(MON + timedelta(days=6))})
    assert [(s["title"], s["status"]) for s in found["sessions"]] == [("Ride", "not_recorded"), ("Swim", "not_recorded")]
    assert found["plan_start"] == str(MON + timedelta(days=2)) and found["plan_end"] == str(MON + timedelta(days=4))
    assert tool("save_training_sessions", {"items": []}) is None
    assert tool("save_training_sessions", {"items": [{"id": saved[0]["id"], "expected_version": 1, "minutes": 5}]}) is None  # stale
