"""View models for the Day, Week and Report pages.

Food stays free text and symptoms stay free text: the chips on the pages are only a way of showing and
typing them. food_items() splits a description into chips; symptom text written by the Log sheet's
shortcuts ("Bloating, cramps · severity 2/5 (mild) · Bristol type 5 · notes") reads as plain text anywhere.
"""
import re
from collections import Counter
from datetime import timedelta

from sqlalchemy import select

from .diary import water_between
from .fitness import is_parent, load
from .models import DayNote, Meal
from .schemas import CATEGORIES, IMPORT_FROM
from .training_view import icon_for, noun_for

SPLIT = re.compile(r"\s*(?:\n|;|,|\s\+\s)\s*")
SHORT_DAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
SHORT_SLOTS = {"breakfast": "Brk", "mid_morning_snack": "AM", "lunch": "Lun", "mid_afternoon_snack": "PM",
               "dinner": "Din", "evening_snack": "Eve"}


def food_items(text):
    """A food description as chips: split on new lines, semicolons, commas and ' + '."""
    return [part for part in SPLIT.split(text or "") if part]


def short_food(text, limit=42):
    joined = " + ".join(food_items(text)) or (text or "")
    return joined if len(joined) <= limit else joined[:limit - 1].rstrip(" +,") + "…"


def day_label(d, today):
    if d == today:
        return "Today"
    if d == today - timedelta(days=1):
        return "Yesterday"
    return f"{d:%A}"


def long_date(d):
    return f"{d:%A} {d.day} {d:%B}"


def _meals_between(session, start, end):
    return session.scalars(select(Meal).where(Meal.day >= start, Meal.day <= end)).all()


def symptoms_summary(meals):
    """The Today tile: whether the day's symptoms are recorded. Blank never reads as 'none'."""
    if not meals:
        return {"value": "Nothing logged", "tone": "muted"}
    statuses = [m["symptom_status"] for m in meals]
    reported = statuses.count("reported")
    unrecorded = statuses.count("unrecorded")
    if reported:
        return {"value": f"{reported} reported", "tone": "amber"}
    if unrecorded == len(statuses):
        return {"value": "Not yet recorded", "tone": "amber"}
    if unrecorded:
        return {"value": f"{unrecorded} to record", "tone": "amber"}
    return {"value": "None so far", "tone": "green"}


def suggestions(session, day, today):
    """For the Log sheet, per meal slot: foods often logged there and the most recent one to repeat."""
    since = day - timedelta(days=120)
    rows = session.scalars(select(Meal).where(Meal.day >= since, Meal.day <= day).order_by(Meal.day.desc())).all()
    out = {}
    for key in CATEGORIES:
        mine = [m for m in rows if m.category == key]
        counts, latest = Counter(), {}
        for m in mine:
            k = " ".join(m.food.lower().split())
            counts[k] += 1
            latest.setdefault(k, m.food)
        often = [{"label": short_food(latest[k]), "food": latest[k]} for k, n in counts.most_common(8) if n >= 2][:5]
        previous = next((m for m in mine if m.day < day), None)
        repeat = None
        if previous:
            when = (f"{previous.day:%A}'s" if (day - previous.day).days < 7 else f"{previous.day.day} {previous.day:%b}'s")
            if previous.day == today - timedelta(days=1):
                when = "yesterday's"
            repeat = {"label": f"Repeat {when} {CATEGORIES[key].lower()}", "food": previous.food}
        out[key] = {"often": often, "repeat": repeat}
    return out


def copy_choices(session, day):
    """'Copy from yesterday': yesterday's meals, each into the same slot, and dinner as leftovers for lunch."""
    yesterday = day - timedelta(days=1)
    meals = {m.category: m for m in session.scalars(select(Meal).where(Meal.day == yesterday))}
    choices = [{"target": key, "label": f"{CATEGORIES[key]}", "food": meals[key].food}
               for key in CATEGORIES if key in meals]
    for target, source in IMPORT_FROM.items():
        if target != source and source in meals:
            choices.append({"target": target, "label": f"{CATEGORIES[source]} as today’s {CATEGORIES[target].lower()}",
                            "food": meals[source].food})
    return choices


def watch_note(meal, slots, resting):
    """A measured heart-rate note for the 90 minutes from a meal's time, only when it rose well above resting."""
    if not meal.get("time") or not slots:
        return None
    start = int(meal["time"][:2]) * 60 + int(meal["time"][3:5])
    window = [s for s in slots if s.get("hr_max") is not None and start - 15 <= _minutes(s["time"]) <= start + 90]
    if not window:
        return None
    peak = max(s["hr_max"] for s in window)
    if resting and peak < resting + 20:
        return None
    return f"Watch: heart rate peaked at {peak} bpm around this time"


def _minutes(hhmm):
    return int(hhmm[:2]) * 60 + int(hhmm[3:5])


def water_label(ml):
    """250 ml, 1 L, 1.25 L."""
    return f"{ml} ml" if ml < 1000 else f"{ml / 1000:g} L"


TYPICAL = {"breakfast": 480, "mid_morning_snack": 630, "lunch": 750, "mid_afternoon_snack": 930, "dinner": 1110, "evening_snack": 1230}
NUMBERS = ("No", "One", "Two", "Three", "Four", "Five", "Six")


def _join(parts):
    return parts[0] if len(parts) == 1 else f"{', '.join(parts[:-1])} and {parts[-1]}"


def day_sentence(meals, workouts):
    """The day in one line, from what's logged and measured: "Three meals, no symptoms, and a 15 minute swim"."""
    count = len(meals)
    parts = [f"{NUMBERS[count] if count < len(NUMBERS) else count} meal{'' if count == 1 else 's'} logged" if count else "Nothing logged yet"]
    statuses = [m["symptom_status"] for m in meals]
    if "reported" in statuses:
        parts.append(f"symptoms after {NUMBERS[statuses.count('reported')].lower()}")
    elif count and "unrecorded" not in statuses:
        parts.append("no symptoms")
    elif count:
        parts.append("symptoms still to record")
    for w in workouts[:2]:
        minutes = round(w.get("duration_minutes") or 0)
        noun = noun_for(w.get("type"))
        parts.append(f"{'an' if str(minutes)[0] == '8' or minutes in (11, 18) else 'a'} {minutes} minute {noun}" if minutes else f"a {noun}")
    return _join(parts) + "."


def _workout_item(a):
    start = _minutes(a["start"][11:16]) if len(a.get("start") or "") >= 16 else None
    facts = [f"{a['avg_hr']} bpm average" if a.get("avg_hr") else None, f"load {load(a):.0f}" if load(a) >= 1 else None]
    minutes = f", {round(a['duration_minutes'])} minutes" if a.get("duration_minutes") else ""
    return {"workout": True, "id": a["id"], "at": start, "time": a["start"][11:16] if start is not None else "",
            "name": (a.get("name") or "Workout") + minutes, "sub": ", ".join(f for f in facts if f), "icon": icon_for(a.get("type"))}


def today_view(session, day, today, now, meals, health_summary, slots, water=None, activities=()):
    """Everything the Day page shows for one day."""
    ends = today - timedelta(days=(today - day).days // 7 * 7)  # seven days ending today, or an earlier such block
    recent = week_view(session, ends, today)
    strip = []
    for row in recent["rows"]:
        states = [c["state"] for c in row["cells"]]
        logged, bad = len(states) - states.count("empty"), states.count("symptom")
        strip.append({"iso": row["iso"], "name": row["name"], "num": row["date"].day, "states": states, "selected": row["date"] == day,
                      "label": long_date(row["date"]) + (f", {logged} logged" if logged else ", nothing logged")
                      + (f", {bad} with symptoms" if bad else "")})
    summary = health_summary or {}
    resting = (summary.get("heart_rate") or {}).get("resting")
    workouts = [a for a in sorted(activities, key=lambda a: a.get("start") or "") if not is_parent(a)]
    pending = [_workout_item(a) for a in workouts]
    items, last_done, at = [], -1, 0
    for key, label in CATEGORIES.items():
        meal = meals.get(key)
        at = max(at, _minutes(meal["time"]) if meal and meal.get("time") else TYPICAL[key])
        while pending and pending[0]["at"] is not None and pending[0]["at"] < at:
            last_done = len(items)
            items.append(pending.pop(0))
        item = {"key": key, "label": label, "meal": meal, "water": (water or {}).get(key, 0)}
        if meal:
            item.update(chips=food_items(meal["food"]), watch=watch_note(meal, slots, resting))
            last_done = len(items)
        items.append(item)
    if pending:
        items += pending
        last_done = len(items) - 1
    logged = list(meals.values())
    steps, goal = ((summary.get("steps") or {}).get(k) for k in ("total", "goal"))
    recorded = sum(1 for m in logged if m["symptom_status"] != "unrecorded")
    watch = [{"label": label, "value": value, "tone": tone} for label, value, tone in (
        ("Resting", resting, "b"), ("Battery", (summary.get("body_battery") or {}).get("highest"), "g"),
        ("Stress", (summary.get("stress") or {}).get("average"), "a")) if value is not None]
    return {
        "strip": strip, "earlier": ends - timedelta(days=7), "later": min(ends + timedelta(days=7), today) if ends < today else None,
        "timeline": items, "now_at": last_done + 1 if day == today else None, "now": now,  # the "Now" line follows the last thing done
        "count": len(logged), "slots": len(CATEGORIES), "symptoms": symptoms_summary(logged), "recorded": recorded,
        "sentence": day_sentence(logged, workouts),
        "steps": f"{steps:,}" if steps is not None else None, "steps_goal": f"{goal:,}" if goal else None,
        "steps_share": min(100, round(steps / goal * 100)) if steps is not None and goal else None,
        "water_total": sum((water or {}).values()), "watch": watch, "recent": recent,
    }


def week_view(session, end, today):
    """Seven days ending on `end`: what was logged in each slot and whether symptoms were recorded."""
    start = end - timedelta(days=6)
    meals = _meals_between(session, start, end)
    notes = {n.day for n in session.scalars(select(DayNote).where(DayNote.day >= start, DayNote.day <= end)) if n.text.strip()}
    rows = []
    for i in range(7):
        d = start + timedelta(days=i)
        mine = {m.category: m for m in meals if m.day == d}
        cells = []
        for key, label in CATEGORIES.items():
            m = mine.get(key)
            state = "empty" if not m else "symptom" if m.symptom_status == "reported" else "logged"
            cells.append({"state": state, "label": f"{label}: " + ("not logged" if not m else short_food(m.food, 60)
                          + (", with symptoms" if state == "symptom" else ""))})
        rows.append({"date": d, "iso": d.isoformat(), "name": "Today" if d == today else SHORT_DAYS[d.weekday()],
                     "short": f"{d.day} {d:%b}", "cells": cells, "note": d in notes, "future": d > today})
    recorded = sum(1 for m in meals if m.symptom_status != "unrecorded")
    first_gap = min((m.day for m in meals if m.symptom_status == "unrecorded"), default=None)
    foods = Counter()
    names = {}
    for m in meals:
        for item in food_items(m.food):
            k = item.lower()
            foods[k] += 1
            names.setdefault(k, item[:1].upper() + item[1:])
    top = foods.most_common(6)
    peak = top[0][1] if top else 1
    return {
        "start": start, "end": end, "rows": rows, "slots": [SHORT_SLOTS[k] for k in CATEGORIES],
        "label": f"{start.day} {start:%B} – {end.day} {end:%B}" if start.month != end.month else f"{start.day} – {end.day} {end:%B}",
        "title": "This week" if end == today else "Week",
        "meal_count": len(meals), "days_logged": len({m.day for m in meals}), "recorded": recorded,
        "gap_day": first_gap, "unrecorded": len(meals) - recorded,
        "foods": [{"name": names[k], "count": n, "width": round(n / peak * 100)} for k, n in top if n >= 2][:5],
        "prev": start - timedelta(days=1), "next": min(end + timedelta(days=7), today) if end < today else None,
    }


REPORT_PARTS = (("meals", "Meals and times", "Grouped by day, in the order eaten", True),
                ("symptoms", "Symptoms", "Beside each meal, as written", True),
                ("notes", "Day notes", "Off by default: may hold private details", False),
                ("watch", "Watch summary", "Steps, resting heart rate, stress", False))


def report_view(session, start, end, include, health_days):
    """The dietitian report: meals by day in time order, symptoms as written, optional notes and watch figures."""
    meals = _meals_between(session, start, end)
    notes = {n.day: n.text for n in session.scalars(select(DayNote).where(DayNote.day >= start, DayNote.day <= end)) if n.text.strip()}
    health = {h["date"]: h.get("summary") or {} for h in health_days}
    water = water_between(session, start, end)
    order = list(CATEGORIES)
    days = []
    for i in range((end - start).days + 1):
        d = start + timedelta(days=i)
        mine = sorted((m for m in meals if m.day == d), key=lambda m: (m.time or "99:99", order.index(m.category)))
        s = health.get(d.isoformat(), {})
        watch = None
        if include.get("watch") and s:
            parts = []
            if (s.get("steps") or {}).get("total") is not None:
                parts.append(f"{s['steps']['total']:,} steps")
            if (s.get("heart_rate") or {}).get("resting") is not None:
                parts.append(f"resting heart rate {s['heart_rate']['resting']} bpm")
            if (s.get("stress") or {}).get("average") is not None:
                parts.append(f"stress {s['stress']['average']} average")
            watch = ", ".join(parts) or None
        drunk = water.get(d, {})
        water_text = (f"{water_label(sum(drunk.values()))} (" + ", ".join(
            f"{CATEGORIES[k].lower()} {water_label(drunk[k])}" for k in order if k in drunk) + ")") if drunk else None
        if not mine and not drunk and not (include.get("notes") and d in notes) and not watch:
            continue
        days.append({"title": long_date(d), "meals": [{
            "time": m.time or "–", "slot": CATEGORIES[m.category], "food": m.food,
            "symptoms": m.symptoms if m.symptom_status == "reported" else "None" if m.symptom_status == "none" else "Not recorded",
            "status": m.symptom_status} for m in mine],
            "water": water_text, "note": notes.get(d) if include.get("notes") else None, "watch": watch})
    unrecorded = sum(1 for m in meals if m.symptom_status == "unrecorded")
    return {"start": start, "end": end, "days": days, "meal_count": len(meals), "unrecorded": unrecorded,
            "span": (end - start).days + 1,
            "label": f"{start.day} {start:%b} – {end.day} {end:%b %Y}" if start != end else f"{end.day} {end:%b %Y}",
            "parts": [{"key": k, "label": label, "sub": sub, "on": bool(include.get(k))} for k, label, sub, _ in REPORT_PARTS]}
