from datetime import date, timedelta

from tests.test_app import app, client, meal  # noqa: F401  (fixtures)

URL = "/api/days/2026-09-24/water/"


def test_water_adds_up_per_slot_and_never_goes_negative(client):
    assert client.post(URL + "mid_afternoon_snack", json={"ml": 250}).json() == {
        "date": "2026-09-24", "category": "mid_afternoon_snack", "ml": 250, "total_ml": 250}
    assert client.post(URL + "mid_afternoon_snack", json={"ml": 250}).json()["ml"] == 500
    assert client.post(URL + "lunch", json={"ml": 250}).json()["total_ml"] == 750
    assert client.post(URL + "lunch", json={"ml": -250}).json() == {"date": "2026-09-24", "category": "lunch", "ml": 0, "total_ml": 500}
    assert client.post(URL + "lunch", json={"ml": -250}).json()["ml"] == 0  # stays at 0
    assert client.post(URL + "dinner", json={"ml": -250}).json()["ml"] == 0  # taking from nothing
    for _ in range(25):
        client.post(URL + "dinner", json={"ml": 250})
    assert client.post(URL + "dinner", json={"ml": 250}).json()["ml"] == 5000  # capped per slot
    day = client.get("/api/days/2026-09-24").json()
    assert day["water"] == {"mid_afternoon_snack": 500, "dinner": 5000} and day["water_total_ml"] == 5500
    assert client.post(URL + "lunch", json={"ml": 0}).status_code == 422
    assert client.post(URL + "brunch", json={"ml": 250}).status_code == 422
    assert client.post(f"/api/days/{date.today() + timedelta(days=2)}/water/lunch", json={"ml": 250}).status_code == 400
    client.headers.pop("X-CSRF-Token")
    assert client.post(URL + "lunch", json={"ml": 250}).status_code == 403


def test_today_page_shows_water_buttons_and_totals(client):
    page = client.get("/?date=2026-09-24").text
    assert page.count('data-water-step="250"') == 6 and "No water yet" in page
    client.put("/api/days/2026-09-24/meals/lunch", json=meal("Salad"))
    client.post(URL + "lunch", json={"ml": 750})
    client.post(URL + "mid_afternoon_snack", json={"ml": 500})
    page = client.get("/?date=2026-09-24").text
    assert page.count('data-water-step="250"') == 6 and "1.25 L" in page and 'data-ml="750"' in page and "750 ml" in page


def test_water_exports_imports_and_reports(client):
    client.put("/api/days/2026-09-24/meals/lunch", json=meal("Salad"))
    client.post(URL + "lunch", json={"ml": 500})
    client.post(URL + "evening_snack", json={"ml": 250})
    exported = client.get("/export?start=2026-09-24&end=2026-09-24").json()
    assert exported["days"][0]["water"] == {"lunch": 500, "evening_snack": 250}
    report = client.get("/report?start=2026-09-24&end=2026-09-24").text
    assert "750 ml (lunch 500 ml, evening snack 250 ml)" in report
    # Importing again keeps what's there; a new day's water comes in.
    exported["days"].append({"date": "2026-09-23", "meals": [], "notes": "", "water": {"breakfast": 250}})
    assert client.post("/api/import", json=exported).json()["water_added"] == 1
    assert client.get("/api/days/2026-09-24").json()["water"] == {"lunch": 500, "evening_snack": 250}
    assert client.get("/api/days/2026-09-23").json()["water"] == {"breakfast": 250}


def test_health_water_summary_view_model():
    from app import health_view
    from app.schemas import CATEGORIES
    start, end = date(2026, 11, 1), date(2026, 11, 7)
    drunk = {date(2026, 11, 2): {"breakfast": 250, "lunch": 500}, date(2026, 11, 5): {"dinner": 1500}, date(2026, 11, 6): {"lunch": 250}}
    w = health_view.water(drunk, start, end, CATEGORIES)
    assert w["logged"] == 3 and [t["value"] for t in w["tiles"]] == ["833 ml", "2.5 L", "1.5 L"]  # averages skip days not logged
    assert w["tiles"][1]["sub"] == "3 of 7 days logged" and w["tiles"][2]["sub"] == "Thu 5 Nov"
    assert [c["h"] is None for c in w["columns"]] == [True, False, True, True, False, False, True]
    assert w["columns"][0]["read"] == "Sun 1 Nov · not logged" and w["latest"] == "Fri 6 Nov · 250 ml"
    assert [g["label"] for g in w["lines"]] == ["500 ml", "1 L", "1.5 L", "2 L"]
    day = health_view.water(drunk, date(2026, 11, 2), date(2026, 11, 2), CATEGORIES)
    assert day["total"] == "750 ml" and [s["text"] for s in day["slots"]] == ["250 ml", "–", "500 ml", "–", "–", "–"]
    assert day["slots"][2]["width"] == 100 and day["slots"][0]["width"] == 50
    assert health_view.water({}, start, end, CATEGORIES)["logged"] == 0
    assert health_view.litres(1333.4) == "1.33 L" and health_view.water_scale(5200) == (6000, [1000, 2000, 3000, 4000, 5000, 6000])


def test_water_lane_in_the_day_chart():
    from app import health_view
    slots = [{"time": f"{h:02d}:00", "hr": 70, "hr_min": 65, "hr_max": 80} for h in range(7, 15)]
    meals = {"breakfast": {"time": "07:30"}, "lunch": {"time": "12:30"}, "dinner": {"time": "19:00"}, "evening_snack": {"time": None}}
    water = {"breakfast": 500, "lunch": 1500, "dinner": 250, "evening_snack": 250}
    lane = health_view.day_chart(date(2026, 11, 19), slots, meals=meals, water=water, labels={"breakfast": "Breakfast", "lunch": "Lunch"})["water"]
    assert lane["total"] == "2.5 L" and [b["text"] for b in lane["bars"]] == ["500 ml", "1.5 L"]
    assert lane["bars"][1]["height"] == 70 and lane["bars"][0]["minute"] == 450
    assert lane["off"] == "Not on the chart: 250 ml outside these hours, 250 ml with no meal time."
    assert health_view.day_chart(date(2026, 11, 19), slots)["water"] == {"total": None, "bars": [], "off": None}
