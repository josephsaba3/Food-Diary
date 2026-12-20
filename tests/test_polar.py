import json
from datetime import date, datetime, timedelta
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.models import HealthDay, PolarAccount, PolarNight
from app.polar import PolarApiError, night_detail, overlay, stage_check, summarize_night
from tests.test_app import login, oauth_grant
from tests.test_garmin import KEY, FakeGarmin

CLIENT_ID, CLIENT_SECRET, CODE, TOKEN = "polar-client-id", "polar-client-secret", "polar-code-1", "polar-access-token-abc"


def today():
    return datetime.now(ZoneInfo("Australia/Sydney")).date()


def polar_sleep(day):
    """A night that ended on `day`: 23:10 to 06:55, 7h 05m asleep (seconds, as Polar gives them)."""
    before = (date.fromisoformat(day) - timedelta(days=1)).isoformat()
    return {"polar_user": "https://www.polaraccesslink.com/v3/users/1", "date": day,
            "sleep_start_time": f"{before}T23:10:12+11:00", "sleep_end_time": f"{day}T06:55:40+11:00",
            "light_sleep": 14400, "deep_sleep": 5400, "rem_sleep": 5400, "unrecognized_sleep_stage": 300,
            "total_interruption_duration": 1500, "sleep_score": 81, "sleep_charge": 3, "continuity": 3.4,
            "sleep_cycles": 5, "sleep_goal": 28800, "hypnogram": HYPNOGRAM,
            "heart_rate_samples": {"23:15": 58, "02:00": 47, "05:30": 52}}


# Each stage lasts until the next mark; light (N1 and N2) adds up to 240 min, deep 90 and REM 90, as the totals say.
HYPNOGRAM = {"23:10": 0, "23:20": 3, "00:20": 4, "01:50": 1, "02:35": 2, "02:40": 3, "04:35": 0, "04:50": 1,
             "05:35": 3, "06:35": 5, "06:40": 0}


def polar_recharge(day):
    return {"date": day, "heart_rate_avg": 52, "beat_to_beat_avg": 1150, "heart_rate_variability_avg": 61,
            "breathing_rate_avg": 13.6, "nightly_recharge_status": 4, "ans_charge": 2.5, "ans_charge_status": 3,
            "hrv_samples": {"00:41": 58, "00:46": 63}, "breathing_samples": {"00:39": 13.4}}


class FakePolar:
    """Stands in for Polar: the token endpoint, user registration, and the sleep and Nightly Recharge lists."""
    def __init__(self):
        self.calls, self.registered, self.deregistered, self.fail = [], False, False, {}
        self.nights = [today().isoformat(), (today() - timedelta(days=1)).isoformat()]

    def exchange(self, client_id, client_secret, code, redirect_uri):
        self.calls.append(("token", code, redirect_uri))
        if (client_id, client_secret) != (CLIENT_ID, CLIENT_SECRET) or code != CODE:
            raise PolarApiError(400, '{"error": "invalid_grant"}')
        return {"access_token": TOKEN, "token_type": "bearer", "expires_in": 315359999, "x_user_id": 4242}

    def register(self, token, member_id):
        assert token == TOKEN and member_id.startswith("food-diary-") and len(member_id) < 40
        self.calls.append(("register", member_id))
        self.registered = True  # a second registration is a 409 at Polar, which register() treats as fine

    def deregister(self, token, user_id):
        self.calls.append(("deregister", user_id))
        self.deregistered = True

    def get(self, token, path):
        self.calls.append(("get", path))
        if token != TOKEN:
            raise PolarApiError(401)
        if path in self.fail:
            raise PolarApiError(self.fail[path])
        if path == "/users/sleep":
            return {"nights": [polar_sleep(d) for d in self.nights]}
        if path == "/users/nightly-recharge":
            return {"recharges": [polar_recharge(d) for d in self.nights]}
        raise PolarApiError(404)


@pytest.fixture
def polar():
    return FakePolar()


@pytest.fixture
def garmin():
    return FakeGarmin()


def make_app(tmp_path, monkeypatch, polar, garmin, configured=True):
    url = "sqlite:///" + (tmp_path / "diary.db").as_posix()
    monkeypatch.setenv("DATABASE_URL", url)
    command.upgrade(Config("alembic.ini"), "head")
    extra = {"polar_client_id": CLIENT_ID, "polar_client_secret": CLIENT_SECRET} if configured else {}
    app = create_app(Settings(url, "a-private-test-password", "s" * 40, "http://localhost:8000", **extra),
                     garmin_http=garmin, polar_http=polar)
    app.state.garmin.sleep = lambda seconds: None
    return app


@pytest.fixture
def app(tmp_path, monkeypatch, polar, garmin):
    return make_app(tmp_path, monkeypatch, polar, garmin)


@pytest.fixture
def client(app):
    with TestClient(app, base_url="http://localhost:8000") as client:
        login(client)
        yield client


def link(client):
    started = client.get("/polar/connect", follow_redirects=False)
    assert started.status_code == 303
    target = urlparse(started.headers["location"])
    query = parse_qs(target.query)
    assert f"{target.scheme}://{target.netloc}{target.path}" == "https://flow.polar.com/oauth2/authorization"
    assert query["client_id"] == [CLIENT_ID] and query["response_type"] == ["code"]
    assert query["redirect_uri"] == ["http://localhost:8000/polar/callback"] and query["scope"] == ["accesslink.read_all"]
    return client.get("/polar/callback", params={"code": CODE, "state": query["state"][0]})


def test_a_polar_night_in_the_diarys_shape():
    day = today().isoformat()
    night = summarize_night(polar_sleep(day), polar_recharge(day))
    sleep = night["sleep"]
    assert sleep["source"] == "polar" and sleep["start"].endswith("T23:10") and sleep["end"] == f"{day}T06:55"
    assert sleep["total_minutes"] == 425 and sleep["deep_minutes"] == 90 and sleep["awake_minutes"] == 25
    assert sleep["score"] == 81 and sleep["sleep_charge"] == "usual" and sleep["cycles"] == 5
    assert sleep["avg_hr"] == 52 and sleep["lowest_hr"] == 47 and sleep["avg_overnight_hrv"] == 61
    assert night["hrv"] == {"source": "polar", "last_night_avg": 61}
    assert night["nightly_recharge"] == {"status": "OK", "status_level": 4, "ans_charge": 2.5, "ans_charge_status": "usual",
                                         "heart_rate_avg": 52, "hrv_avg": 61, "beat_to_beat_avg": 1150, "breathing_rate_avg": 13.6}
    # Sleep alone (Nightly Recharge needs a few nights to start): no HRV section, sleeping HR from the samples.
    alone = summarize_night(polar_sleep(day))
    assert "hrv" not in alone and "nightly_recharge" not in alone and alone["sleep"]["avg_hr"] == 52
    assert summarize_night() == {}


def test_polar_takes_the_night_and_garmin_keeps_the_day():
    garmin = {"steps": {"total": 9000}, "heart_rate": {"resting": 50},
              "sleep": {"total_minutes": 400, "score": 70, "avg_spo2": 95, "avg_stress": 18, "body_battery_change": 55},
              "hrv": {"last_night_avg": 48, "status": "BALANCED"}, "spo2": {"average": 96}}
    day = today().isoformat()
    joined = overlay(garmin, summarize_night(polar_sleep(day), polar_recharge(day)))
    assert joined["steps"] == {"total": 9000} and joined["heart_rate"] == {"resting": 50} and joined["spo2"] == {"average": 96}
    assert joined["sleep"]["source"] == "polar" and joined["sleep"]["total_minutes"] == 425 and joined["sleep"]["score"] == 81
    assert joined["sleep"]["avg_spo2"] == 95 and joined["sleep"]["avg_stress"] == 18 and joined["sleep"]["body_battery_change"] == 55
    assert joined["hrv"] == {"source": "polar", "last_night_avg": 61} and joined["nightly_recharge"]["status"] == "OK"
    # No HRV from Polar that night: Garmin's stays. No Polar night at all: the day is Garmin's as it was.
    assert overlay(garmin, summarize_night(polar_sleep(day)))["hrv"] == garmin["hrv"]
    assert overlay(garmin, None) is garmin


def test_settings_explain_setup_until_the_server_has_a_polar_client(tmp_path, monkeypatch, polar, garmin):
    app = make_app(tmp_path, monkeypatch, polar, garmin, configured=False)
    with TestClient(app, base_url="http://localhost:8000") as client:
        login(client)
        page = client.get("/settings").text
        assert "admin.polaraccesslink.com" in page and "http://localhost:8000/polar/callback" in page and "POLAR_CLIENT_ID" in page
        assert 'href="/polar/connect"' not in page
        assert client.get("/polar/connect", follow_redirects=False).headers["location"] == "/settings#polar"


def test_partial_polar_settings_are_refused(monkeypatch):
    monkeypatch.setenv("APP_PASSWORD", "a-private-test-password")
    monkeypatch.setenv("SESSION_SECRET", "s" * 40)
    monkeypatch.setenv("POLAR_CLIENT_ID", CLIENT_ID)
    monkeypatch.delenv("POLAR_CLIENT_SECRET", raising=False)
    with pytest.raises(RuntimeError, match="POLAR_CLIENT_SECRET"):
        Settings.from_env()


def test_linking_needs_the_diary_sign_in_and_the_same_browsers_state(app, polar):
    with TestClient(app, base_url="http://localhost:8000") as anonymous:
        assert anonymous.get("/polar/connect", follow_redirects=False).headers["location"].startswith("/login")
        assert anonymous.get("/polar/callback?code=x&state=y", follow_redirects=False).headers["location"].startswith("/login")
        client = anonymous
        login(client)
        client.get("/polar/connect", follow_redirects=False)
        # A callback someone else started (their code, a state this browser never got) links nothing.
        page = client.get("/polar/callback", params={"code": CODE, "state": "forged"}).text
        assert "didn’t start from this diary" in page and not any(c[0] == "token" for c in polar.calls)
        # Polar's "Deny" comes back with an error and no code.
        started = client.get("/polar/connect", follow_redirects=False)
        query = parse_qs(urlparse(started.headers["location"]).query)
        assert "access wasn’t granted" in client.get("/polar/callback", params={"error": "access_denied", "state": query["state"][0]}).text
        assert not app.state.polar.connected()


def test_link_stores_the_token_encrypted_registers_and_brings_in_nights(client, app, polar):
    page = link(client).text
    assert "Polar linked. 2 nights of sleep brought in." in page and "Linked with Polar Flow — 2 nights so far" in page
    assert ("token", CODE, "http://localhost:8000/polar/callback") in polar.calls and polar.registered
    with app.state.sessions() as db:
        account = db.get(PolarAccount, 1)
        assert account.user_id == "4242" and TOKEN not in account.access_token
        assert app.state.polar.decrypt(account.access_token) == TOKEN
        night = db.get(PolarNight, today())
        assert json.loads(night.summary)["sleep"]["total_minutes"] == 425
        assert json.loads(night.raw)["sleep"]["sleep_score"] == 81
    assert TOKEN not in page
    # The flash shows once.
    assert "Polar linked. 2 nights" not in client.get("/settings").text


def test_a_rejected_code_explains_what_to_check(client, polar):
    started = client.get("/polar/connect", follow_redirects=False)
    state = parse_qs(urlparse(started.headers["location"]).query)["state"][0]
    page = client.get("/polar/callback", params={"code": "wrong", "state": state}).text
    assert "redirect URL is exactly http://localhost:8000/polar/callback" in page and not polar.registered


def test_polar_and_garmin_syncs_never_overwrite_each_other(client, app, polar, garmin):
    day = today()
    assert client.post("/api/garmin/key", json={"api_key": KEY}).status_code == 200
    assert client.post("/api/garmin/sync", json={"start": day.isoformat(), "end": day.isoformat()}).status_code == 200
    link(client)
    with app.state.sessions() as db:
        garmin_sleep = json.loads(db.get(HealthDay, day).summary)["sleep"]
    # Garmin syncs again after Polar: Garmin's own row is replaced, the Polar night isn't touched.
    assert client.post("/api/garmin/sync", json={"start": day.isoformat(), "end": day.isoformat()}).status_code == 200
    health = client.get(f"/api/health/{day}").json()
    s = health["summary"]
    assert health["polar_night"] is True and s["sleep"]["source"] == "polar" and s["sleep"]["total_minutes"] == 425
    assert s["hrv"] == {"source": "polar", "last_night_avg": 61} and s["nightly_recharge"]["ans_charge"] == 2.5
    assert s["steps"]["total"] == 11234 and s["heart_rate"]["resting"] == 49 and s["body_battery"]["highest"] == 88
    assert s["spo2"]["average"] == 96 and "avg_spo2" not in s["sleep"]  # Garmin's test night had no SpO2 to keep
    with app.state.sessions() as db:  # Garmin's own copy still holds Garmin's night
        assert json.loads(db.get(HealthDay, day).summary)["sleep"] == garmin_sleep
    # The Health page shows the night as Polar's next to Garmin's day.
    page = client.get(f"/health?start={day}&end={day}").text
    assert "Nightly Recharge" in page and "Sleeping heart rate" in page and "sleep, overnight HRV and Nightly Recharge from your Polar" in page
    assert 'data-polar="1"' in page and 'data-garmin="1"' in page
    # A night Polar doesn't have stays Garmin's.
    earlier = day - timedelta(days=5)
    client.post("/api/garmin/sync", json={"start": earlier.isoformat(), "end": earlier.isoformat()})
    assert client.get(f"/api/health/{earlier}").json()["summary"]["sleep"].get("source") is None


def test_sync_errors_unlink_and_csrf(client, app, polar):
    link(client)
    client.headers.pop("X-CSRF-Token")
    assert client.post("/api/polar/sync").status_code == 403
    assert client.post("/api/polar/disconnect").status_code == 403
    login(client)
    # Nightly Recharge failing on its own keeps the sleep and the saved recharge.
    polar.fail = {"/users/nightly-recharge": 500}
    result = client.post("/api/polar/sync").json()
    assert result["nights_synced"] == 2 and result["warnings"] == ["nightly recharge unavailable (HTTP 500)"]
    assert client.get(f"/api/health/{today()}").json()["summary"]["nightly_recharge"]["status"] == "OK"
    # Access removed in Polar Flow: the sync stops and Settings says to link again.
    polar.fail = {"/users/sleep": 401}
    rejected = client.post("/api/polar/sync")
    assert rejected.status_code == 400 and "Link Polar again" in rejected.json()["detail"]
    assert "Link Polar again" in client.get("/settings").text
    polar.fail = {}
    assert client.post("/api/polar/disconnect").json() == {"connected": False}
    assert ("deregister", "4242") in polar.calls and not app.state.polar.connected()
    # Nights already synced stay, still shown as Polar's.
    assert client.get(f"/api/health/{today()}").json()["summary"]["sleep"]["source"] == "polar"
    page = client.get("/settings").text
    assert 'href="/polar/connect"' in page


def test_mcp_reads_polar_nights_and_can_sync_them(client, app, polar):
    link(client)
    token = client.post("/oauth/token", data=oauth_grant(client)).json()["access_token"]
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json, text/event-stream"}

    def tool(name, args):
        response = client.post("/mcp", headers=headers, json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                                              "params": {"name": name, "arguments": args}})
        assert response.status_code == 200, response.text
        result = response.json()["result"]
        assert not result.get("isError"), result
        return json.loads(result["content"][0]["text"])

    status = tool("get_polar_status", {})
    assert status["connected"] and status["nights"]["count"] == 2 and "2 nights" in status["last_answers"]["sleep"]["answer"]
    assert tool("sync_polar", {})["nights_synced"] == 2
    day = tool("get_health_day", {"day": today().isoformat(), "include_raw": True})
    assert day["summary"]["sleep"]["source"] == "polar" and day["raw_polar"]["sleep"]["sleep_score"] == 81
    assert day["raw_polar"]["sleep"]["hypnogram"] == "[11 samples omitted]"


def test_the_hypnogram_becomes_timed_stages_that_match_polars_totals():
    day = today().isoformat()
    night = night_detail(polar_sleep(day))
    assert night["start"] == "23:10" and night["end"] == "06:55" and round(night["length"]) == 465
    stages = [(seg["stage"], round(seg["to"] - seg["from"])) for seg in night["segments"]]
    # N1 at 02:35 and N2 at 02:40 are both light sleep, joined into one stretch.
    assert stages == [("awake", 10), ("light", 60), ("deep", 90), ("rem", 45), ("light", 120), ("awake", 15),
                      ("rem", 45), ("light", 60), ("unknown", 5), ("awake", 16)]
    assert night["heart"][1] == [169.8, 47]  # 02:00 is 169.8 minutes after 23:10:12
    assert stage_check(polar_sleep(day)) == "matches Polar's stage totals"
    assert stage_check({**polar_sleep(day), "deep_sleep": 1800}).startswith("differs")
    assert night_detail({"sleep_start_time": "nonsense"}) is None


def test_a_day_shows_the_night_by_stage(client, app, polar, garmin):
    link(client)
    page = client.get("/health").text
    assert 'id="sleep-heading">Sleep</h2>' in page and "7h 05m <small>asleep</small>" in page
    assert "23:10–06:55 · score 81 · sleep charge usual · from your Polar" in page
    assert page.count('class="hypno-row"') == 4 and page.count('class="sseg s-light"') == 3
    assert 'data-tip="00:20–01:50 · Deep · 1h 30m"' in page and "Heart rate<small>avg 52</small><small>low 47</small>" in page
    assert "Not recognised" in page and "Every stage" in page  # the table view, with Polar's unscored 5 minutes
    assert '<span>Deep</span><b>1h 30m</b><small>20%</small>' in page  # share of 465 minutes in bed after falling asleep
    # Garmin nights have stage totals but no timeline.
    assert client.post("/api/garmin/key", json={"api_key": KEY}).status_code == 200
    earlier = today() - timedelta(days=4)
    client.post("/api/garmin/sync", json={"start": earlier.isoformat(), "end": earlier.isoformat()})
    page = client.get(f"/health?start={earlier}&end={earlier}").text
    assert "from your Garmin" in page and "Garmin’s nights show totals only" in page and 'class="hypno"' not in page
    assert "<span>REM</span><b>1h 40m</b>" in page
    # Settings says whether the timeline adds up to Polar's own totals.
    assert "Stage timeline matches Polar&#39;s stage totals (2 nights)" in client.get("/settings").text


def test_longer_periods_chart_each_nights_stages(client, app, polar, garmin):
    link(client)
    client.post("/api/garmin/key", json={"api_key": KEY})
    client.post("/api/garmin/sync", json={"days": 7})
    page = client.get("/health?period=7").text
    assert "<h3>Sleep</h3>" in page and page.count('class="sleep-stack"') == 7  # Polar's 2 nights, Garmin's for the rest
    assert 'class="sstack s-deep" data-pos="bottom:0.00%' in page and "7h 24m asleep on average over 7 nights" in page  # (2 × 425 + 5 × 452) / 7
    assert "7h 05m<small> asleep</small>" in page


def test_dates_can_be_stepped_and_picked(client, app, polar, garmin):
    link(client)
    day = today()
    yesterday = day - timedelta(days=1)
    page = client.get("/health").text
    assert '<input type="date" id="health-date" value="%s" max="%s" data-days="1"' % (day, day) in page
    assert f'href="/health?start={yesterday}&amp;end={yesterday}" aria-label="Previous day"' in page
    assert 'aria-disabled="true" aria-label="Next day"' in page and "date-today" not in page
    page = client.get(f"/health?start={yesterday}&end={yesterday}").text
    assert "<span>Yesterday</span>" in page and f'href="/health?start={day}&amp;end={day}" aria-label="Next day"' in page
    assert 'class="link-btn date-today" href="/health?period=1"' in page
    # Week, Month and 90 days keep the chosen date as their last day; Day is still marked as chosen.
    assert f'href="/health?start={yesterday - timedelta(days=6)}&amp;end={yesterday}" >Week</a>' in page
    assert f'href="/health?start={yesterday}&amp;end={yesterday}" aria-current="page">Day</a>' in page
    week = client.get(f"/health?start={day - timedelta(days=13)}&end={day - timedelta(days=7)}").text
    assert f"Up to {(day - timedelta(days=7)):%a} {(day - timedelta(days=7)).day}" in week
    assert f'href="/health?start={day - timedelta(days=6)}&amp;end={day}" aria-label="Next week"' in week
    assert '>Week</a>' in week and 'aria-current="page">Week</a>' in week
    # Nothing after today: the next step stops at today.
    late = client.get(f"/health?start={day - timedelta(days=9)}&end={day - timedelta(days=3)}").text
    assert f'href="/health?start={day - timedelta(days=6)}&amp;end={day}" aria-label="Next week"' in late
