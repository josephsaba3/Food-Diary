"""Fitness score: each workout's load, and the fitness, fatigue and form that follow from it day by day.

Nothing here is stored. The whole run from START is worked out again from the cached workouts whenever it's read,
so a workout that arrives late, is edited or is deleted counts from the next sync onwards.

The same formula is used outside the diary, in the owner's training plan. Change a number below only together with
that copy, or the two sets of scores stop matching.
"""
import math
from datetime import date, timedelta

# Estimates, not from a fitness test. An hour at THRESHOLD_HR scores 100, which is what LOAD_SCALE is for: after
# changing any heart rate or HR_WEIGHT, it's 100 / (r * e^(HR_WEIGHT * r)) with r = (170 - RESTING_HR) / HR_RANGE.
RESTING_HR = 65
MAX_HR = 190
HR_RANGE = MAX_HR - RESTING_HR
HR_CAP = 180
THRESHOLD_HR = 170
HR_WEIGHT = 1.92
LOAD_SCALE = 23.73

FITNESS_DAYS, FATIGUE_DAYS = 42, 7
START = date(2026, 8, 1)                      # the first day worked out...
START_FITNESS, START_FATIGUE = 1.12, 0.84     # ...from these, at the end of the day before

# Load per hour for a workout with no heart rate.
HOURLY = {"pool_swim": 40, "open_water": 54, "run": 78, "treadmill": 45, "ride": 49, "road_ride": 54,
          "indoor_ride": 48, "strength": 17, "walk": 15, "hike": 10, "other": 30}
MULTISPORT = "multi_sport"


def sport(kind):
    """Garmin's activity type (lap_swimming, trail_running...) as one of the HOURLY sports."""
    words = set((kind or "").split("_"))
    if words & {"swimming", "swim"}:
        return "open_water" if "open" in words else "pool_swim"
    if words & {"running", "run"}:
        return "treadmill" if "treadmill" in words else "run"
    if words & {"cycling", "biking", "bike", "ride"}:
        return "indoor_ride" if words & {"indoor", "virtual"} else "road_ride" if "road" in words else "ride"
    for name, word in (("strength", "strength"), ("walk", "walking"), ("hike", "hiking")):
        if word in words:
            return name
    return "other"


def is_parent(activity):
    """A triathlon's own entry. Its legs are workouts too, so counting both would count it twice."""
    return activity.get("type") == MULTISPORT


def load(activity):
    if is_parent(activity):
        return 0.0
    hours = (activity.get("duration_minutes") or 0) / 60
    if not activity.get("avg_hr"):
        return hours * HOURLY[sport(activity.get("type"))]
    r = max(0.0, (min(activity["avg_hr"], HR_CAP) - RESTING_HR) / HR_RANGE)
    return hours * LOAD_SCALE * r * math.exp(HR_WEIGHT * r)


def series(activities, end):
    """Every day from START to end, rest days included, oldest first, with nothing rounded."""
    by_day = {}
    for activity in activities:
        by_day.setdefault(activity.get("date"), []).append(activity)
    days, fitness, fatigue = [], START_FITNESS, START_FATIGUE
    for offset in range((end - START).days + 1):
        day = START + timedelta(days=offset)
        done = by_day.get(day.isoformat(), [])
        workouts = [{"id": a.get("id"), "name": a.get("name"), "type": a.get("type"), "load": load(a)}
                    for a in done if not is_parent(a)]
        total = sum(w["load"] for w in workouts)
        form = fitness - fatigue  # yesterday's
        fitness += (total - fitness) / FITNESS_DAYS
        fatigue += (total - fatigue) / FATIGUE_DAYS
        legs = {a.get("parent_id") for a in done}
        days.append({"day": day, "load": total, "fitness": fitness, "fatigue": fatigue, "form": form, "workouts": workouts,
                     # A triathlon whose legs Garmin hasn't shared adds nothing, so say so.
                     "missing_legs": [a.get("name") or "Multisport" for a in done if is_parent(a) and a.get("id") not in legs]})
    return days
