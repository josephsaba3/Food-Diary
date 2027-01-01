"""The Training and workout pages: a workout's full recording from Garmin, races, a past build, and the two stylesheets."""
import re
from datetime import timedelta

import pytest

from app import garmin, training_view
from app.garmin import summarize_detail
from app.models import ActivityDetail
from tests.test_garmin import KEY, RUN, FakeAccountClient, FakeSignIn, account, app, client, signin, today  # noqa: F401 (fixtures)

KEYS = ("directTimestamp", "sumDistance", "directHeartRate", "directSpeed", "directElevation", "directDoubleCadence")
ZONES = [{"zoneNumber": n, "secsInZone": 360.0, "zoneLowBoundary": low} for n, low in enumerate((95, 114, 133, 152, 171), 1)]


def recording(seconds=1800, step=2, **changes):
    """Garmin's activity details for a made-up run in the middle of the ocean: 3 m/s, heart rate climbing from 100."""
    rows = [{"metrics": [1.7e12 + t * 1000, t * 3.0, 100 + t / 30, 3.0, 20 + t / 100, 170.0]} for t in range(0, seconds + 1, step)]
    return {"metricDescriptors": [{"key": k, "metricsIndex": i} for i, k in enumerate(KEYS)], "activityDetailMetrics": rows,
            "geoPolylineDTO": {"polyline": [{"lat": n / 1000, "lon": 1 + n / 2000} for n in range(1500)]}, **changes}


def test_a_recording_is_kept_compact():
    found = summarize_detail(recording(), ZONES, "running")
    trace = found["trace"]
    assert len(trace["t"]) <= garmin.TRACE_POINTS and trace["t"][-1] == 1800 and trace["d"][-1] == 5400
    assert {len(v) for v in trace.values()} == {len(trace["t"])} and "power" not in trace  # nothing recorded, so no lane
    assert trace["speed"][0] == 10.8 and trace["hr"][0] == 100 and trace["hr"][-1] == 160
    assert 2 <= len(found["route"]) <= garmin.ROUTE_POINTS and found["route"][0] == [0, 1] and found["route"][-1] == [1.499, 1.7495]
    assert [z["seconds"] for z in found["zones"]] == [360] * 5 and not found["zones_estimated"]
    # Without Garmin's zones they're counted from the readings, and marked as estimated.
    counted = summarize_detail(recording(), None, "running")
    assert counted["zones_estimated"] and sum(z["seconds"] for z in counted["zones"]) == pytest.approx(1800, abs=5)


@pytest.mark.parametrize("details", [None, [], {}, "no", {"metricDescriptors": None, "activityDetailMetrics": None},
    {"metricDescriptors": [{"key": "directHeartRate", "metricsIndex": 9}], "activityDetailMetrics": [{"metrics": [1]}, {"metrics": None}, None]},
    {"geoPolylineDTO": {"polyline": [{"lat": 0, "lon": 0}, {"lat": None}]}}])
def test_an_unreadable_recording_is_nothing(details):
    assert summarize_detail(details, {"error": "no"}, "running") is None


def test_gaps_in_the_readings_break_the_line():
    rows = recording(600)["activityDetailMetrics"]
    for row in rows[100:200]:
        row["metrics"][2] = None
    found = summarize_detail({**recording(600), "activityDetailMetrics": rows}, ZONES, "running")
    assert None in found["trace"]["hr"]
    view = training_view.trace_view(found, {"type": "running", "avg_hr": 110, "max_hr": 120})
    heart = next(lane for lane in view["lanes"] if lane["key"] == "hr")
    assert heart["path"].count("M") == 2 and len(view["read"]) == len(view["times"])


def test_a_workouts_page_fetches_its_recording_once(client, app, account):
    client.post("/api/garmin/key", json={"api_key": KEY})
    day = today() - timedelta(days=1)
    account.activities = [{**RUN, "startTimeLocal": f"{day} 06:15:00"}]
    client.post("/api/garmin/sync", json={"start": str(day), "end": str(day)})
    assert not [c for c in account.calls if c[0].endswith(("/details", "/hrTimeInZones"))]  # syncing doesn't ask for it
    client.put(f"/api/days/{day}/meals/breakfast", json={"time": "05:30", "food": "Banana", "symptom_status": "none", "symptoms": "",
                                                          "expected_version": 0})
    url, fetch = f"/training/{RUN['activityId']}", f"/api/activities/{RUN['activityId']}/detail"
    page = client.get(url).text
    assert "Morning Run" in page and "data-auto" in page and "hasn’t been fetched" in page and "Time in heart rate zones" not in page
    assert "Before: breakfast" in page and "Banana" in page and "45m before the start" in page
    refused = client.post(fetch)
    assert refused.status_code == 400 and "Sign in to it in Settings" in refused.json()["detail"]
    account.recordings = {"details": recording(), "hrTimeInZones": ZONES}
    account.calls.clear()
    assert client.post(fetch).json() == {"trace": True, "route": True, "zones": True}
    assert len([c for c in account.calls if c[0].endswith("/details")]) == 1
    page = client.get(url).text
    assert "data-fetch-detail" not in page and "Time in heart rate zones" in page and 'class="route by-speed"' in page and "Route by pace" in page
    assert "The zones are the ones set in Garmin." in page and 'class="lane trace-hr"' in page and 'class="lane trace-elevation"' in page
    # A later edit in Garmin Connect asks for the recording again; deleting the workout removes it.
    account.activities = [{**RUN, "startTimeLocal": f"{day} 06:15:00", "distance": 5000.0}]
    client.post("/api/garmin/sync", json={"start": str(day), "end": str(day)})
    page = client.get(url).text
    assert "was edited in Garmin Connect" in page and "data-auto" in page and "Time in heart rate zones" in page
    account.activities = []
    client.post("/api/garmin/sync", json={"start": str(day), "end": str(day)})
    assert client.get(url).status_code == 404 and "isn’t in the diary" in client.get(url).text
    with app.state.sessions() as db:
        assert db.query(ActivityDetail).count() == 0
    assert client.post(fetch).status_code == 400


def test_the_recording_comes_from_the_garmin_account_when_the_personal_api_refuses(client, account, signin, monkeypatch):
    asked = []
    monkeypatch.setattr(FakeAccountClient, "get_activity_details",
                        lambda self, activity_id, chart, poly: asked.append((chart, poly)) or self._data("details", recording()), raising=False)
    monkeypatch.setattr(FakeAccountClient, "get_activity_hr_in_timezones", lambda self, activity_id: self._data("zones", ZONES), raising=False)
    client.post("/api/garmin/key", json={"api_key": KEY})
    client.post("/api/garmin/account/login", json={"email": "me@example.com", "password": FakeSignIn.PASSWORD})
    account.activities = [{**RUN, "startTimeLocal": f"{today()} 00:05:00"}]
    client.post("/api/garmin/sync", json={})
    assert client.post(f"/api/activities/{RUN['activityId']}/detail").json()["trace"] and asked == [(2000, 4000)]
    shared = client.get("/api/garmin").json()["fifteen_minute_data"]
    assert shared["trace"]["result"] == shared["zones"]["result"] == "available from your Garmin account"


def test_a_route_is_coloured_by_speed():
    # 1 km slow, 1 km quick, with the route's points much closer together over the first half than the readings are.
    t, d, speed = [0], [0], [9.0]
    while d[-1] < 2000:
        v = 9.0 if d[-1] < 1000 else 15.0
        t.append(t[-1] + 4); d.append(d[-1] + v / 3.6 * 4); speed.append(v)
    route = [[0, n / 1e5] for n in range(0, 900, 3)] + [[0, n / 1e5] for n in range(900, 1801, 30)]
    found = training_view.route_view({"route": route, "trace": {"t": t, "d": d, "speed": speed}}, "run")["speed"]
    assert found["paths"][0].startswith("M0.00") and found["paths"][4].endswith("L100.00 0.00")
    assert float(found["paths"][4].split()[0][1:]) == pytest.approx(50, abs=2)
    assert [c["text"] for c in found["cuts"]] == ["5:53", "5:16", "4:46", "4:21"] and found["unit"] == "/km"
    assert found["read"][0][2] == "0.0 km · 6:40 /km" and found["read"][-1][2] == "2.0 km · 4:00 /km"
    # A swim without speed readings uses distance over time; the two stay close on a steady swim, so only middle colours show.
    swim = {"route": route, "trace": {"t": list(range(0, 1201, 10)), "d": [n * 10 for n in range(121)]}}
    found = training_view.route_view(swim, "swim")["speed"]
    assert found["read"][-1][2] == "1,200 m · 1:40 /100 m" and [bool(p) for p in found["paths"]] == [False, False, True, False, False]
    assert training_view.route_view(swim, "bike")["speed"]["word"] == "speed"
    for trace in ({}, {"t": [0, 9], "d": [0, 0]}, {"t": [0, 9], "d": [None, None]}, {"t": [0, 9], "speed": [9, 9]}, {"t": [0, 9], "d": [0, 50], "speed": [0, 0]}):
        view = training_view.route_view({"route": route, "trace": trace}, "run")
        assert view["path"] and view["speed"] is None


def test_races_and_a_past_build_are_saved_and_shown(client):
    client.post("/api/garmin/key", json={"api_key": KEY})
    soon, later = today() + timedelta(days=30), today() + timedelta(days=60)
    races = {"races": [{"name": "Club Olympic", "date": str(later), "goal": True}, {"name": "Club sprint", "date": str(soon), "goal": False}]}
    assert client.put("/api/training/races", json=races).json() == {"saved": 2}
    page = client.get("/training").text
    assert page.index("Club sprint") < page.index("Club Olympic") and "<b>30</b><span>days to Club sprint" in page
    build = {"format": "past-build-v1", "name": "Old race", "date": "2020-03-01", "points": [[0, 40], [140, 10], [70, 25]]}
    assert client.put("/api/training/past-build", json=build).status_code == 200
    page = client.get("/training").text
    assert "This build against 2020" in page and "To Old race, 1 March 2020" in page
    assert 'value="Club sprint"' in client.get("/settings").text and "Comparing with Old race" in client.get("/settings").text
    for wrong in ({**build, "format": "other"}, {**build, "points": [[0, 40]]}, {**build, "points": [[0, -5], [3, 9]]}):
        assert client.put("/api/training/past-build", json=wrong).status_code == 422
    assert client.put("/api/training/races", json={"races": [{"name": "", "date": str(soon)}]}).status_code == 422
    assert client.delete("/api/training/past-build").status_code == 204
    assert "This build against 2020" not in client.get("/training").text


def test_only_the_report_prints_with_its_own_stylesheet(client):
    report, day = client.get("/report").text, client.get("/").text
    assert re.search(r'media="screen" href="/static/app\.css', report) and re.search(r'media="print" href="/static/report-print\.css', report)
    assert "report-print.css" not in day and re.search(r'<link rel="stylesheet" href="/static/app\.css', day)
    # Dark colours must never reach paper, and the CSP forbids inline styles and scripts.
    css = client.get("/static/app.css").text
    assert "@media screen{:root[data-theme=dark]{" in css and css.count("data-theme=dark]{") == css.count("@media screen{:root[data-theme=dark]{")
    for page in (report, day, client.get("/training").text, client.get("/health").text, client.get("/settings").text):
        assert ' style="' not in page and "data-theme-toggle" in page
