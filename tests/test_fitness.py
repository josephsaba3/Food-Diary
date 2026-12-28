import json
import math
from datetime import date, timedelta

import pytest

from app import fitness, health_view
from app.models import HealthActivity
from tests.test_app import oauth_grant
from tests.test_garmin import KEY, RUN, account, app, client, signin, today  # noqa: F401 (fixtures)

# The owner's workouts from 1 August to 27 December 2026: (day, minutes, average heart rate).
WORKOUTS = [("2026-08-05", 90.2, 101), ("2026-08-11", 47.3, 111), ("2026-09-27", 52.7, 106), ("2026-10-04", 50.2, 110),
            ("2026-10-25", 41.8, 98), ("2026-11-01", 48, 108), ("2026-12-13", 47.9, 115), ("2026-12-20", 20.3, 150),
            ("2026-12-27", 14.6, 138)]


def workout(day, minutes, hr=None, kind="lap_swimming", **extra):
    return {"id": 1, "date": day, "name": "Workout", "type": kind, "duration_minutes": minutes, "avg_hr": hr, **extra}


def test_the_owners_check_figures():
    days = fitness.series([workout(*w) for w in WORKOUTS], date(2026, 12, 28))
    assert days[0]["day"] == date(2026, 8, 1) and len(days) == 150
    swim = days[-2]
    assert swim["day"] == date(2026, 12, 27)
    assert [round(swim[k], 1) for k in ("load", "fitness", "fatigue", "form")] == [10.3, 1.2, 2.7, -0.5]
    # The next day's form is the swim day's fitness less its fatigue, and a rest day still decays both.
    rest = days[-1]
    assert rest["load"] == 0 and rest["form"] == swim["fitness"] - swim["fatigue"]
    assert rest["fitness"] == pytest.approx(swim["fitness"] * 41 / 42) and rest["fatigue"] == pytest.approx(swim["fatigue"] * 6 / 7)


def test_load_from_heart_rate():
    assert fitness.load(workout("2026-08-01", 60, 170)) == pytest.approx(100, abs=0.01)
    assert fitness.load(workout("2026-08-01", 60, 195)) == fitness.load(workout("2026-08-01", 60, 180))  # capped
    assert fitness.load(workout("2026-08-01", 60, 60)) == 0  # below resting
    r = (170 - fitness.RESTING_HR) / fitness.HR_RANGE
    assert fitness.LOAD_SCALE == round(100 / (r * math.exp(fitness.HR_WEIGHT * r)), 2)


@pytest.mark.parametrize("kind, hourly", [
    ("lap_swimming", 40), ("open_water_swimming", 54), ("running", 78), ("trail_running", 78), ("treadmill_running", 45),
    ("cycling", 49), ("gravel_cycling", 49), ("mountain_biking", 49), ("road_biking", 54), ("indoor_cycling", 48),
    ("virtual_ride", 48), ("strength_training", 17), ("walking", 15), ("hiking", 10), ("yoga", 30), ("motorcycling", 30), (None, 30)])
def test_load_without_heart_rate_goes_by_sport(kind, hourly):
    assert fitness.load(workout("2026-08-01", 30, None, kind)) == hourly / 2


def test_page_figures_and_charts():
    scores = fitness.series([workout(*w) for w in WORKOUTS], date(2026, 12, 28))[:-1]
    start, end = date(2026, 7, 20), date(2026, 12, 27)
    fit = health_view.fitness_view(scores, end, end, date(2026, 12, 28))
    assert [t["value"] for t in fit["tiles"]] == ["1.2", "2.7", "−0.5", "10.3"] and fit["when"] == "At the end of Sun 27 Dec"
    week = health_view.fitness_view(scores, end - timedelta(days=6), end, end)
    assert week["tiles"][0]["sub"] == "+0.1 in 7 days" and week["when"] == "So far today"
    assert health_view.fitness_view([], date(2026, 7, 20), date(2026, 7, 21), end) is None
    raw = [{"date": (start + timedelta(days=n)).isoformat(), "summary": {}, "activities": []} for n in range((end - start).days + 1)]
    view = health_view.build(raw, start, end, end, scores)
    assert view["fit"][0] is None and "fitness_y" not in view["columns"][0]  # before the score starts
    assert view["fit"][-1] == {"load": "10.3", "fitness": "1.2", "fatigue": "2.7", "form": "−0.5"}
    assert view["columns"][-1]["fit_aria"] == "Sun 27 Dec, fitness 1.2, fatigue 2.7, form −0.5"
    assert all(0 <= c["fatigue_y"] <= 100 and 0 <= c["fitness_y"] <= 100 for c in view["columns"] if "fitness_y" in c)
    for peak in (0, 0.3, 1.2, 7, 99, 100, 640):
        top, lines = health_view._load_scale(peak)
        assert top >= peak and lines[-1] == top and 2 <= len(lines) <= 4
    assert health_view.one_place(-0.04) == "0.0"


RACE = {**RUN, "activityId": 900, "activityName": "Club Tri", "activityType": {"typeKey": "multi_sport"},
        "duration": 5400.0, "averageHR": 150.0}


def leg(leg_id, kind, start, minutes, hr=None):
    numbers = {"startTimeLocal": start, "duration": minutes * 60.0, "distance": 1000.0, "trainingEffect": 3.0}
    return {"activityId": leg_id, "activityName": kind, "activityTypeDTO": {"typeKey": kind},
            "summaryDTO": {**numbers, "averageHR": hr} if hr else numbers}


def test_triathlons_count_their_legs_and_not_the_race_itself(client, app, account):
    client.post("/api/garmin/key", json={"api_key": KEY})
    day = today() - timedelta(days=1)
    account.activities = [{**RACE, "startTimeLocal": f"{day} 07:00:00"}]
    client.post("/api/garmin/sync", json={})
    page = client.get(f"/health?start={day}&end={day}").text
    assert "Not counted, because Garmin hasn’t shared the separate legs: Club Tri." in page
    account.details = {"900": {"activityId": 900, "metadataDTO": {"childIds": [901, 902, 903]}},
                       "901": leg(901, "open_water_swimming", f"{day}T07:00:00.0", 20, 150),
                       "902": leg(902, "transition_v2", f"{day}T07:20:00.0", 3, 140),
                       "903": leg(903, "running", f"{day}T07:23:00.0", 30)}
    client.post("/api/garmin/sync", json={})
    done = client.get(f"/api/health/{day}").json()["activities"]
    assert [a["id"] for a in done] == [900, 901, 903] and done[0]["leg_ids"] == [901, 903] and done[1]["parent_id"] == 900
    with app.state.sessions() as db:
        from app import garmin
        score = garmin.fitness_days(db, day)[-1]
    swim = 20 / 60 * 23.73 * 0.68 * math.exp(1.92 * 0.68)
    assert score["load"] == pytest.approx(swim + 39) and score["missing_legs"] == []
    page = client.get(f"/health?start={day}&end={day}").text
    assert "separate legs" not in page and "Load by workout: open_water_swimming" in page and "2 workouts" in page
    # Kept without asking again, until the race changes; and kept if Garmin then won't answer.
    account.calls.clear()
    client.post("/api/garmin/sync", json={})
    assert not [c for c in account.calls if c[0].startswith("/activity-service/activity/90") and not c[0].endswith("/splits")]
    account.activities[0]["duration"], account.details = 5000.0, {}
    client.post("/api/garmin/sync", json={})
    assert len(client.get(f"/api/health/{day}").json()["activities"]) == 3
    # Deleting the race in Garmin Connect removes its legs.
    account.activities = []
    client.post("/api/garmin/sync", json={})
    assert client.get(f"/api/health/{day}").json()["activities"] == []


def test_late_edited_and_deleted_workouts_count_from_the_next_sync(client, app, account):
    client.post("/api/garmin/key", json={"api_key": KEY})
    day = today() - timedelta(days=10)
    late = {**RUN, "activityId": 77, "startTimeLocal": f"{day} 06:15:00", "duration": 3600.0, "averageHR": 170.0}
    account.activities = [late]
    synced = client.post("/api/garmin/sync", json={"start": str(today()), "end": str(today())}).json()
    assert synced["activities_synced"] == 0 and synced["days_synced"] == 1  # it isn't in the days asked for, but it's kept
    tile = '<span class="tile-label">Load</span><span class="tile-value">{}</span>'
    page = lambda: client.get(f"/health?start={day}&end={day}").text
    assert tile.format("100.0") in page() and "haven’t been synced" in page()
    account.activities = [{**late, "duration": 1800.0}]
    client.post("/api/garmin/sync", json={"start": str(today()), "end": str(today())})
    assert tile.format("50.0") in page()
    account.activities = []
    client.post("/api/garmin/sync", json={"start": str(today()), "end": str(today())})
    assert tile.format("0.0") in page() and "No workout" in page()


def test_fitness_page_and_mcp_tool(client, app):
    with app.state.sessions.begin() as db:
        for n, (day, minutes, hr) in enumerate(WORKOUTS):
            db.add(HealthActivity(activity_id=n, day=date.fromisoformat(day), summary=json.dumps({**workout(day, minutes, hr), "id": n})))
    client.post("/api/garmin/key", json={"api_key": KEY})
    page = client.get("/health?start=2026-08-05&end=2026-08-05").text
    assert 'id="fitness-heading"' in page and "At the end of Wed 5 Aug" in page
    assert 'id="fitness-heading"' not in client.get("/health?start=2026-07-31&end=2026-07-31").text
    token = client.post("/oauth/token", data=oauth_grant(client)).json()["access_token"]
    headers = {"Authorization": "Bearer " + token, "Accept": "application/json, text/event-stream"}

    def call(**arguments):
        return client.post("/mcp", headers=headers, json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                           "params": {"name": "get_fitness", "arguments": arguments}}).json()["result"]
    result = json.loads(call(start="2026-07-01", end="2026-08-05")["content"][0]["text"])
    assert [d["day"] for d in result["days"]] == [f"2026-08-0{n}" for n in range(1, 6)] and result["unsynced_days"] == 5
    assert result["days"][-1]["load"] == pytest.approx(17.86, abs=0.01) and len(result["days"][-1]["workouts"]) == 1
    assert call(start="2026-07-01", end="2026-07-05")["isError"]
