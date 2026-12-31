"""Garmin Connect Personal API: an encrypted API key, short-lived tokens and a daily health cache.

Garmin's Personal API (developer.garmin.com/gc-developer-program/personal) lets an
owner read their own Garmin Connect data with a key created at
connect.garmin.com/app/settings/personalApiToken. The key is exchanged for a bearer
token that lasts up to 24 hours, the same flow as Garmin's official Python client.
Both are stored Fernet-encrypted with a key derived from SESSION_SECRET. Synced days
are cached in the diary database so the UI and Claude read them without calling
Garmin each time.
"""
import base64
import hashlib
import json
import logging
import os
import threading
import time
from datetime import date, datetime, timedelta, timezone

import requests
from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy import delete, func, or_, select

from . import fitness, polar
from .models import ActivityDetail, AuthRecord, GarminAccount, HealthActivity, HealthDay, HealthTimeline, utcnow

BASE_URL = os.getenv("GARMIN_PERSONAL_API_BASE_URL", "https://personal.connectapi.garmin.com").rstrip("/")
TOKEN_PATH = "/personalapitoken-service/personal-api/personal-api-key/token"
KEY_PAGE = "https://connect.garmin.com/app/settings/personalApiToken"
TOKEN_REFRESH_WINDOW = 3600  # Get a fresh token when less than an hour remains, as Garmin's client does.
ACTIVITY_PAGE_SIZE = 100
CHUNK_DAYS = 31        # Most days one sync request may cover (Garmin's Body Battery report limit).
BATCH_DAYS = 7         # Background downloads fetch this many days, then pause.
BATCH_PAUSE = float(os.getenv("GARMIN_BATCH_PAUSE", "20"))   # seconds between batches
REQUEST_GAP = float(os.getenv("GARMIN_REQUEST_GAP", "1"))    # seconds between requests in background downloads
QUICK_GAP = 0.3        # ...and in a sync someone is waiting on
BACKOFF = (60, 120, 240, 480, 900, 900)  # waits when Garmin says to slow down: about 45 minutes in all
MAX_HISTORY_DAYS = 731 # Two years.
RECHECK_DAYS = 28      # A sync up to today or yesterday lists this many days' workouts again, for late and edited ones.
SLOT_MINUTES = 15     # Heart rate, Body Battery, stress and steps are kept through the day in slots this long.
TIMELINE_VERSION = 2  # Bump when timelines gain data, so downloads fetch older days again.
ACCOUNT_TIMELINE_VERSION = 3  # ...and this one marks days fetched with the Garmin account (steps and stress)
MFA_SECONDS = 600     # how long a Garmin sign-in waits for its MFA code
TRACE_POINTS = 480    # readings kept along a workout (Garmin gives up to 2,000)
ROUTE_POINTS = 600    # ...and points kept along its route
DETAIL_WAIT = 20      # seconds a request for one workout's detail waits for a running sync

log = logging.getLogger("food_diary.garmin")


class GarminError(RuntimeError):
    """A failure with a message that is safe and useful to show the user."""


class ApiError(Exception):
    def __init__(self, status, text="", retry_after=None):
        super().__init__(f"Garmin returned HTTP {status}")
        self.status, self.text, self.retry_after = status, text, retry_after
        self.path = None     # the Garmin path that answered, set by GarminLink for logs and messages
        self.fatal = False   # set when no later request can succeed either (the key exchange failed)


def detail(error):
    """One log line on what Garmin answered: status, path and the start of its reply (never the token or key)."""
    text = " ".join(str(getattr(error, "text", "") or "").split())[:300]
    return f"HTTP {getattr(error, 'status', None)} from {getattr(error, 'path', None) or 'an unknown path'}" + \
        (f": {text}" if text else " (empty reply)")


def retry_after(response):
    try:
        return max(0, min(3600, int(response.headers.get("Retry-After", ""))))
    except ValueError:
        return None


class GarminHTTP:
    """The two calls the Personal API needs: swap the key for a token, then GET with it."""
    def __init__(self, base_url=BASE_URL, timeout=30):
        self.base_url, self.timeout = base_url, timeout
        self.session = requests.Session()

    def exchange(self, api_key):
        try:
            response = self.session.post(self.base_url + TOKEN_PATH, timeout=self.timeout,
                                         headers={"Accept": "*/*", "Authorization": f"ApiKey {api_key}"})
        except requests.RequestException as error:
            raise ApiError(0, str(error)) from error
        if not response.ok:
            raise ApiError(response.status_code, response.text[:500], retry_after(response))
        return response.text.strip()

    def get(self, token, path, params=None):
        try:
            response = self.session.get(self.base_url + path, params=params, timeout=self.timeout,
                                        headers={"Accept": "application/json", "Authorization": f"Bearer {token}"})
        except requests.RequestException as error:
            raise ApiError(0, str(error)) from error
        if not response.ok:
            raise ApiError(response.status_code, response.text[:500], retry_after(response))
        return response.json() if response.content else None


def token_expiry(token):
    """Read the JWT exp claim without verifying it (Garmin verifies; we only schedule renewal)."""
    try:
        payload = token.split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        return int(claims["exp"])
    except (IndexError, KeyError, TypeError, ValueError):
        return int(time.time()) + 23 * 3600


def describe(error):
    if isinstance(error, GarminError):
        return error
    status = getattr(error, "status", None)
    if status in (401, 403):
        return GarminError(f"Garmin rejected the Personal API key. It may have expired or been deleted. Create a new key at {KEY_PAGE} and paste it in Settings.")
    if status == 429:
        return GarminError("Garmin is limiting requests right now. Wait a few minutes and try again.")
    if status == 0:
        return GarminError("Couldn’t reach Garmin Connect. Try again shortly.")
    path = getattr(error, "path", None)
    where = (" when exchanging your Personal API key for an access token" if path == TOKEN_PATH
             else f" to {path}" if path else "")
    return GarminError(f"Garmin returned an unexpected response (HTTP {status}){where}. Try again shortly.")


def is_fatal(error):
    """Errors that should stop a sync rather than skip one data set."""
    return getattr(error, "fatal", False) or getattr(error, "status", None) in (0, 401, 403, 429)


def trim(value, limit=40):
    """Keep raw payloads small: drop long sample arrays (heart rate every 2 minutes, sleep levels...)."""
    if isinstance(value, dict):
        return {k: trim(v, limit) for k, v in value.items()}
    if isinstance(value, list):
        return [trim(v, limit) for v in value] if len(value) <= limit else f"[{len(value)} samples omitted]"
    return value


# ---- summarising Garmin payloads -------------------------------------------------

def dig(data, *path):
    for key in path:
        if isinstance(data, dict):
            data = data.get(key)
        elif isinstance(data, list) and isinstance(key, int) and -len(data) <= key < len(data):
            data = data[key]
        else:
            return None
    return data


def prune(value):
    """Drop empty values so Claude and the UI only see what the watch recorded."""
    if isinstance(value, dict):
        cleaned = {k: prune(v) for k, v in value.items()}
        return {k: v for k, v in cleaned.items() if v not in (None, {}, [], "")}
    if isinstance(value, list):
        return [prune(v) for v in value if v not in (None, {}, [], "")]
    return value


def local_stamp(ms):
    """Garmin '*TimestampLocal' values are wall-clock milliseconds expressed as if UTC."""
    if not isinstance(ms, (int, float)):
        return None
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M")


def rounded(value, places=1):
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return None
    return round(value) if places == 0 else round(value, places)


def summarize_day(stats=None, sleep=None, hrv=None, readiness=None, max_metrics=None):
    stats, sleep, hrv = stats or {}, sleep or {}, hrv or {}
    dto = sleep.get("dailySleepDTO") or (sleep if "sleepTimeSeconds" in sleep else {})
    hrv_summary = hrv.get("hrvSummary") or {}
    latest = None
    if isinstance(readiness, list) and readiness:
        latest = max((r for r in readiness if isinstance(r, dict)), key=lambda r: str(r.get("timestamp") or ""), default=None)
    elif isinstance(readiness, dict):
        latest = readiness
    vo2 = dig(max_metrics, 0, "generic") if isinstance(max_metrics, list) else dig(max_metrics, "generic")
    return prune({
        "steps": {"total": stats.get("totalSteps"), "goal": stats.get("dailyStepGoal"),
                  "distance_km": rounded((stats.get("totalDistanceMeters") or 0) / 1000, 2) if stats.get("totalDistanceMeters") else None,
                  "floors_climbed": rounded(stats.get("floorsAscended"), 0)},
        "calories": {"total": stats.get("totalKilocalories"), "active": stats.get("activeKilocalories"),
                     "resting": stats.get("bmrKilocalories")},
        "heart_rate": {"resting": stats.get("restingHeartRate"), "min": stats.get("minHeartRate"),
                       "max": stats.get("maxHeartRate"), "resting_7_day_avg": stats.get("lastSevenDaysAvgRestingHeartRate")},
        "intensity_minutes": {"moderate": stats.get("moderateIntensityMinutes"),
                              "vigorous": stats.get("vigorousIntensityMinutes"),
                              "weekly_goal": stats.get("intensityMinutesGoal")},
        "stress": {"average": stats.get("averageStressLevel") if (stats.get("averageStressLevel") or -1) >= 0 else None,
                   "max": stats.get("maxStressLevel") if (stats.get("maxStressLevel") or -1) >= 0 else None,
                   "rest_minutes": _minutes(stats.get("restStressDuration")),
                   "low_minutes": _minutes(stats.get("lowStressDuration")),
                   "medium_minutes": _minutes(stats.get("mediumStressDuration")),
                   "high_minutes": _minutes(stats.get("highStressDuration"))},
        "body_battery": {"highest": stats.get("bodyBatteryHighestValue"), "lowest": stats.get("bodyBatteryLowestValue"),
                         "charged": stats.get("bodyBatteryChargedValue"), "drained": stats.get("bodyBatteryDrainedValue"),
                         "at_wake": stats.get("bodyBatteryAtWakeTime"), "latest": stats.get("bodyBatteryMostRecentValue")},
        "sleep": {"start": local_stamp(dto.get("sleepStartTimestampLocal")), "end": local_stamp(dto.get("sleepEndTimestampLocal")),
                  "total_minutes": _minutes(dto.get("sleepTimeSeconds")), "deep_minutes": _minutes(dto.get("deepSleepSeconds")),
                  "light_minutes": _minutes(dto.get("lightSleepSeconds")), "rem_minutes": _minutes(dto.get("remSleepSeconds")),
                  "awake_minutes": _minutes(dto.get("awakeSleepSeconds")), "nap_minutes": _minutes(dto.get("napTimeSeconds")),
                  "score": dig(dto, "sleepScores", "overall", "value"),
                  "quality": dig(dto, "sleepScores", "overall", "qualifierKey"),
                  "avg_stress": rounded(dto.get("avgSleepStress")),
                  "avg_respiration": rounded(dto.get("averageRespirationValue")),
                  "avg_spo2": rounded(dto.get("averageSpO2Value") or dto.get("avgSpO2")),
                  "avg_overnight_hrv": rounded(sleep.get("avgOvernightHrv") or dto.get("avgOvernightHrv")),
                  "body_battery_change": sleep.get("bodyBatteryChange") or dto.get("bodyBatteryChange")},
        "hrv": {"last_night_avg": hrv_summary.get("lastNightAvg"), "last_night_5_min_high": hrv_summary.get("lastNight5MinHigh"),
                "weekly_avg": hrv_summary.get("weeklyAvg"), "status": hrv_summary.get("status"),
                "baseline_low": dig(hrv_summary, "baseline", "balancedLow"),
                "baseline_high": dig(hrv_summary, "baseline", "balancedUpper")},
        "spo2": {"average": stats.get("averageSpo2"), "lowest": stats.get("lowestSpo2")},
        "respiration": {"waking_avg": rounded(stats.get("avgWakingRespirationValue")),
                        "lowest": rounded(stats.get("lowestRespirationValue")),
                        "highest": rounded(stats.get("highestRespirationValue"))},
        "training_readiness": {"score": dig(latest, "score"), "level": dig(latest, "level"),
                               "feedback": dig(latest, "feedbackShort"),
                               "recovery_hours": rounded((dig(latest, "recoveryTime") or 0) / 60) if dig(latest, "recoveryTime") else None},
        "vo2max": rounded(dig(vo2, "vo2MaxPreciseValue") or dig(vo2, "vo2MaxValue")),
    })


def _minutes(seconds):
    return round(seconds / 60) if isinstance(seconds, (int, float)) and seconds >= 0 else None


def first(data, *keys):
    """The first of several names Garmin uses for one value (they differ between its services)."""
    return next((data[k] for k in keys if isinstance(data, dict) and data.get(k) is not None), None)


def clock_time(seconds):
    """Seconds as m:ss, or h:mm:ss from an hour."""
    seconds = round(seconds)
    hours, rest = divmod(seconds, 3600)
    return f"{hours}:{rest // 60:02d}:{rest % 60:02d}" if hours else f"{rest // 60}:{rest % 60:02d}"


def is_swim(kind):
    return "swim" in (kind or "")


def pool_length_m(activity):
    """The pool's length in metres: Garmin gives it in centimetres, with the unit the watch was set to."""
    length = activity.get("poolLength")
    if not isinstance(length, (int, float)) or length <= 0:
        return None
    factor = dig(activity, "unitOfPoolLength", "factor") or 100
    return rounded(length / factor * (0.9144 if dig(activity, "unitOfPoolLength", "unitKey") == "yard" else 1), 1)


def fastest_splits(activity):
    """Garmin's fastest stretches in the workout, such as its quickest 1 km or 5 km, as {metres: seconds}."""
    out = {}
    for key, value in activity.items():
        if key.startswith("fastestSplit_") and isinstance(value, (int, float)) and value > 0:
            metres = key.removeprefix("fastestSplit_")
            if metres.isdigit():
                out[metres] = rounded(value, 1)
    return out or None


def summarize_activity(activity):
    kind = dig(activity, "activityType", "typeKey") or "activity"
    distance = activity.get("distance") or 0
    duration = activity.get("movingDuration") or activity.get("duration") or 0
    pace = None
    if distance > 0 and duration > 0 and any(word in kind for word in ("running", "walking", "hiking")):
        per_km = duration / (distance / 1000)
        pace = f"{clock_time(per_km)} /km"
    elif distance > 0 and duration > 0 and is_swim(kind):
        pace = f"{clock_time(duration / (distance / 100))} /100 m"
    speed = activity.get("averageSpeed")
    max_speed = activity.get("maxSpeed")
    cycling = any(word in kind for word in ("cycling", "biking", "ride"))
    start = activity.get("startTimeLocal") or ""
    return prune({
        "id": activity.get("activityId"), "date": start[:10] or None, "start": start[:16].replace(" ", "T") or None,
        "name": activity.get("activityName"), "type": kind,
        "duration_minutes": rounded((activity.get("duration") or 0) / 60) if activity.get("duration") else None,
        "moving_minutes": rounded((activity.get("movingDuration") or 0) / 60) if activity.get("movingDuration") else None,
        "distance_km": rounded(distance / 1000, 2) if distance else None, "pace": pace,
        "calories": rounded(activity.get("calories"), 0), "avg_hr": rounded(activity.get("averageHR"), 0),
        "max_hr": rounded(activity.get("maxHR"), 0), "elevation_gain_m": rounded(activity.get("elevationGain"), 0),
        "avg_cadence": rounded(activity.get("averageRunningCadenceInStepsPerMinute"), 0),
        "avg_power": rounded(activity.get("avgPower"), 0), "steps": activity.get("steps"),
        "aerobic_training_effect": rounded(activity.get("aerobicTrainingEffect")),
        "anaerobic_training_effect": rounded(activity.get("anaerobicTrainingEffect")),
        "training_effect_label": activity.get("trainingEffectLabel"),
        "training_load": rounded(activity.get("activityTrainingLoad"), 0),
        "vo2max": activity.get("vO2MaxValue"), "sets": activity.get("totalSets"), "reps": activity.get("totalReps"),
        "avg_speed_kmh": rounded(speed * 3.6) if isinstance(speed, (int, float)) and speed > 0 and distance else None,
        "max_speed_kmh": rounded(max_speed * 3.6) if isinstance(max_speed, (int, float)) and max_speed > 0 and cycling else None,
        "bike_cadence": rounded(activity.get("averageBikingCadenceInRevPerMinute"), 0),
        "normalized_power": rounded(activity.get("normPower"), 0), "max_power": rounded(activity.get("maxPower"), 0),
        "stride_m": rounded(activity.get("avgStrideLength") / 100, 2) if isinstance(activity.get("avgStrideLength"), (int, float)) else None,
        "laps_recorded": activity.get("lapCount"),
        "fastest": fastest_splits(activity),
        "pool_length_m": pool_length_m(activity), "lengths": activity.get("activeLengths"),
        "strokes": rounded(activity.get("strokes"), 0), "strokes_per_length": rounded(activity.get("avgStrokes")),
        "swolf": rounded(first(activity, "averageSwolf", "averageSWOLF", "avgSwolf"), 0),
        "swim_cadence": rounded(activity.get("averageSwimCadenceInStrokesPerMinute"), 0),
    })


def leg_activity(detail):
    """One leg of a triathlon as the activity list would give it. Legs are only served one by one, in another shape."""
    if not isinstance(detail, dict) or not isinstance(detail.get("summaryDTO"), dict):
        return None
    numbers = detail["summaryDTO"]
    return {**numbers, "activityId": detail.get("activityId"), "activityName": detail.get("activityName"),
            "activityType": detail.get("activityTypeDTO"), "aerobicTrainingEffect": numbers.get("trainingEffect")}


def summarize_laps(splits, kind=""):
    """Garmin's laps for one workout, compact: auto laps (each km of a run, each 5 km of a ride, as the watch
    is set) or a pool swim's intervals with their lengths. None when the answer isn't readable."""
    laps = splits.get("lapDTOs") if isinstance(splits, dict) else splits
    if not isinstance(laps, list):
        return None
    swim, out = is_swim(kind), []
    for index, lap in enumerate([lap for lap in laps if isinstance(lap, dict)], start=1):
        distance = lap.get("distance") or 0
        seconds = first(lap, "duration", "elapsedDuration")
        speed = first(lap, "averageMovingSpeed", "averageSpeed") if not swim else None
        row = {"n": index, "distance_m": rounded(distance), "seconds": rounded(seconds),
               "rest": True if lap.get("intensityType") == "REST" or (swim and not distance) else None,
               "avg_hr": rounded(lap.get("averageHR"), 0), "max_hr": rounded(lap.get("maxHR"), 0),
               "elevation_gain_m": rounded(lap.get("elevationGain"), 0),
               "avg_speed_kmh": rounded(speed * 3.6) if isinstance(speed, (int, float)) and speed > 0 else None,
               "cadence": rounded(first(lap, "averageRunCadence", "averageBikeCadence", "averageBikingCadenceInRevPerMinute"), 0),
               "power": rounded(lap.get("averagePower"), 0)}
        if swim:
            lengths = [{"seconds": rounded(first(x, "duration", "elapsedDuration")),
                        "strokes": rounded(x.get("totalNumberOfStrokes"), 0),
                        "stroke": (x.get("swimStroke") or "").lower() or None,
                        "swolf": rounded(first(x, "averageSwolf", "averageSWOLF"), 0)}
                       for x in lap.get("lengthDTOs") or [] if isinstance(x, dict) and x.get("intensityType") != "REST"]
            row.update({"lengths": first(lap, "numberOfActiveLengths") or (len(lengths) or None),
                        "stroke": (lap.get("swimStroke") or "").lower() or None,
                        "strokes": rounded(lap.get("totalNumberOfStrokes"), 0),
                        "swolf": rounded(first(lap, "averageSwolf", "averageSWOLF"), 0), "length_list": lengths})
        out.append(prune(row))
    return out


def _thin(items, limit):
    """At most `limit` items, evenly spaced, always with the last one."""
    if len(items) <= limit:
        return items
    return [items[round(i * (len(items) - 1) / (limit - 1))] for i in range(limit)]


def _mean(values, places=0):
    values = [v for v in values if v is not None]
    return rounded(sum(values) / len(values), places) if values else None


def summarize_detail(details, zones, kind=""):
    """A workout's readings along the way, time in heart rate zones and route, compact. None when Garmin gave none of them.

    trace: {"t" seconds, "d" metres, "hr" bpm, "speed" km/h, "elevation" metres, "cadence", "power" watts}, one list
    each, with None where the watch had no reading. Readings are averaged into at most TRACE_POINTS steps. zones are
    Garmin's own; without them they're counted from the readings against the estimated maximum heart rate."""
    details = details if isinstance(details, dict) else {}
    index = {d["key"]: d["metricsIndex"] for d in details.get("metricDescriptors") or []
             if isinstance(d, dict) and isinstance(d.get("key"), str) and isinstance(d.get("metricsIndex"), int) and d["metricsIndex"] >= 0}
    rows = [r["metrics"] for r in details.get("activityDetailMetrics") or [] if isinstance(r, dict) and isinstance(r.get("metrics"), list)]

    def column(low, high, *keys):
        at = [index[k] for k in keys if k in index]
        return [next((v for v in (_number(row[i], low, high) if i < len(row) else None for i in at) if v is not None), None) for row in rows]

    stamps = column(0, 1e14, "directTimestamp")
    elapsed = column(0, 1e6, "sumElapsedDuration", "sumDuration")
    begin = next((s for s in stamps if s is not None), None)
    seconds = [(s - begin) / 1000 if s is not None else e for s, e in zip(stamps, elapsed)]
    keep = [i for i, t in enumerate(seconds) if t is not None and t >= 0]
    distance = column(0, 1e6, "sumDistance")
    heart = column(20, 250, "directHeartRate")
    moving = column(0, 60, "directSpeed")
    cadence_keys = ("directSwimCadence",) if is_swim(kind) else ("directBikeCadence", "directDoubleCadence")
    others = {"elevation": column(-500, 9000, "directElevation"), "cadence": column(0, 300, *cadence_keys), "power": column(0, 3000, "directPower")}
    trace = {}
    if len(keep) >= 2:
        size = max(1, -(-len(keep) // TRACE_POINTS))
        groups = [keep[i:i + size] for i in range(0, len(keep), size)]
        last = lambda values, group: next((values[i] for i in reversed(group) if values[i] is not None), None)
        trace = {"t": [round(seconds[g[-1]]) for g in groups], "d": [rounded(last(distance, g), 0) for g in groups],
                 "hr": [_mean([heart[i] for i in g]) for g in groups],
                 "speed": [_mean([moving[i] * 3.6 if moving[i] is not None else None for i in g], 1) for g in groups],
                 **{k: [_mean([v[i] for i in g], 1 if k == "elevation" else 0) for g in groups] for k, v in others.items()}}
        trace = {k: v for k, v in trace.items() if k == "t" or sum(x is not None for x in v) >= 2 and any(v_ for v_ in v if v_)}

    points = [(p.get("lat"), p.get("lon")) for p in dig(details, "geoPolylineDTO", "polyline") or [] if isinstance(p, dict)]
    if len(points) < 2:
        points = list(zip(column(-90, 90, "directLatitude"), column(-180, 180, "directLongitude")))
    points = [(lat, lon) for lat, lon in points
              if _number(lat, -90, 90) is not None and _number(lon, -180, 180) is not None and (lat, lon) != (0, 0)]
    route = [[round(lat, 5), round(lon, 5)] for lat, lon in _thin(points, ROUTE_POINTS)] if len(points) >= 2 else []

    timed = [{"zone": z.get("zoneNumber"), "seconds": round(_number(z.get("secsInZone"), 0, 1e6) or 0), "low": rounded(z.get("zoneLowBoundary"), 0)}
             for z in zones or [] if isinstance(z, dict) and isinstance(z.get("zoneNumber"), int) and z.get("zoneLowBoundary")] if isinstance(zones, list) else []
    timed.sort(key=lambda z: z["zone"])
    estimated = False
    if not any(z["seconds"] for z in timed) and any(heart):
        edges, spent = [round(fitness.MAX_HR * share) for share in (.5, .6, .7, .8, .9)], [0.0] * 5
        for a, b in zip(keep, keep[1:]):
            if heart[a] is not None and heart[a] >= edges[0]:
                spent[sum(heart[a] >= e for e in edges) - 1] += min(30, max(0, seconds[b] - seconds[a]))  # skip long pauses
        timed, estimated = [{"zone": n + 1, "seconds": round(s), "low": e} for n, (s, e) in enumerate(zip(spent, edges))], True
    if not any(z["seconds"] for z in timed):
        timed = []
    if not any(k in trace for k in ("hr", "speed", "elevation", "cadence", "power")):
        trace = {}
    if not trace and not route and not timed:
        return None
    return {"trace": trace, "route": route, "zones": timed, "zones_estimated": estimated and bool(timed)}


# ---- through the day: heart rate and Body Battery in 15-minute slots -------------

def utc_moment(value):
    """Garmin timestamps arrive as epoch milliseconds, zone-less ISO strings in UTC, or {"date": "..."} objects."""
    if isinstance(value, dict):
        value = value.get("date")
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value / 1000, tz=timezone.utc)
    if isinstance(value, str) and value:
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
        return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed.astimezone(timezone.utc)
    return None


def wall_clock(value):
    """A '*TimestampLocal' string as naive wall-clock time."""
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "")).replace(tzinfo=None)
    except ValueError:
        return None


def local_clock(payload, tz):
    """Map UTC moments to the watch's wall clock for one day.

    The response's start times give the watch's UTC offset that day. When it matches the diary's
    timezone, that zone is used so a daylight-saving change mid-day lands correctly; otherwise
    (travelling) the watch's fixed offset is used.
    """
    start_utc = utc_moment((payload or {}).get("startTimestampGMT"))
    start_local = wall_clock((payload or {}).get("startTimestampLocal"))
    if start_utc and start_local:
        offset = start_local - start_utc.replace(tzinfo=None)
        if start_utc.astimezone(tz).utcoffset() != offset:
            return lambda moment: (moment + offset).replace(tzinfo=None)
    return lambda moment: moment.astimezone(tz).replace(tzinfo=None)


def value_rows(payload, values_key, descriptors_key, index_key, name_key):
    """Yield each sample row as {column name: value}, using Garmin's column descriptors."""
    columns = {}
    for item in (payload or {}).get(descriptors_key) or []:
        if isinstance(item, dict) and isinstance(item.get(index_key), int) and item.get(name_key):
            columns[str(item[name_key])] = item[index_key]
    for row in (payload or {}).get(values_key) or []:
        if isinstance(row, list):
            yield row, {name: row[i] if 0 <= i < len(row) else None for name, i in columns.items()}


def _number(value, low, high):
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) and low <= value <= high else None


def battery_readings(report):
    """(UTC moment, level) pairs from a Body Battery report, oldest first."""
    readings = []
    for row, named in value_rows(report, "bodyBatteryValuesArray", "bodyBatteryValueDescriptorDTOList",
                                 "bodyBatteryValueDescriptorIndex", "bodyBatteryValueDescriptorKey"):
        stamp = named.get("timestamp", row[0] if row else None)
        if "bodyBatteryLevel" in named:
            level = named["bodyBatteryLevel"]
        else:  # undescribed rows are [timestamp, level] or [timestamp, status, level, version]
            level = row[2] if len(row) >= 4 else row[1] if len(row) > 1 else None
        level, moment = _number(level, 0, 100), utc_moment(stamp)
        if level is not None and moment is not None:
            readings.append((moment, level))
    return sorted(readings)


def build_timeline(day, heart=None, battery=None, tz=timezone.utc, stress=None, steps=None):
    """Fold Garmin's heart rate, Body Battery, stress and step readings into 15-minute slots of the watch's local day.

    Each slot has the average, lowest and highest heart rate, the last Body Battery reading, the average
    and highest stress level (0-100; Garmin's negative 'no score' readings are skipped) and the steps in it.
    Slots with no readings are left out.
    """
    slots = {}

    def slot(moment, clock):
        if moment is None:
            return None
        local = clock(moment)
        if local.date() != day:
            return None
        return slots.setdefault((local.hour * 60 + local.minute) // SLOT_MINUTES, {"hr": [], "bb": [], "stress": [], "steps": []})

    if isinstance(heart, dict):
        clock = local_clock(heart, tz)
        for row, named in value_rows(heart, "heartRateValues", "heartRateValueDescriptors", "index", "key"):
            stamp = named.get("timestamp", row[0] if row else None)
            bpm = _number(named.get("heartrate", row[1] if len(row) > 1 else None), 20, 250)
            target = slot(utc_moment(stamp), clock) if bpm is not None else None
            if target is not None:
                target["hr"].append(bpm)
    if isinstance(battery, dict):
        clock = local_clock(battery, tz)
        for moment, level in battery_readings(battery):
            target = slot(moment, clock)
            if target is not None:
                target["bb"].append(level)
    if isinstance(stress, dict):
        clock = local_clock(stress, tz)
        for row, named in value_rows(stress, "stressValuesArray", "stressValueDescriptorsDTOList", "index", "key"):
            stamp = named.get("timestamp", row[0] if row else None)
            level = _number(named.get("stressLevel", row[1] if len(row) > 1 else None), 0, 100)
            target = slot(utc_moment(stamp), clock) if level is not None else None
            if target is not None:
                target["stress"].append(level)
    if isinstance(steps, list):
        # 15-minute buckets with UTC start times only; the day's offset comes from the other responses.
        clock = local_clock(heart if isinstance(heart, dict) else battery if isinstance(battery, dict) else {}, tz)
        for bucket in steps:
            count = _number((bucket or {}).get("steps") if isinstance(bucket, dict) else None, 0, 100000)
            target = slot(utc_moment(bucket.get("startGMT")), clock) if count is not None else None
            if target is not None:
                target["steps"].append(count)
    out = []
    for index in sorted(slots):
        hr, bb, levels, counts = (slots[index][k] for k in ("hr", "bb", "stress", "steps"))
        if not hr and not bb and not levels and not any(counts):
            continue  # nothing recorded (zero steps alone means the watch wasn't moving, or wasn't worn)
        minutes = index * SLOT_MINUTES
        entry = {"time": f"{minutes // 60:02d}:{minutes % 60:02d}"}
        if hr:
            entry.update(hr=round(sum(hr) / len(hr)), hr_min=round(min(hr)), hr_max=round(max(hr)))
        if bb:
            entry["body_battery"] = round(bb[-1])
        if levels:
            entry.update(stress=round(sum(levels) / len(levels)), stress_max=round(max(levels)))
        if counts:
            entry["steps"] = round(sum(counts))
        out.append(entry)
    return out


def battery_events(day, battery, tz=timezone.utc):
    """Garmin's timed Body Battery events (stress, recovery, activity, sleep, nap) that fall on the day, in local time."""
    events = []
    start_of_day = datetime.combine(day, datetime.min.time())
    end_of_day = start_of_day + timedelta(days=1)

    def clock(moment):
        return "24:00" if moment >= end_of_day else moment.strftime("%H:%M")

    found = battery.get("bodyBatteryActivityEvent") if isinstance(battery, dict) else None
    for event in found if isinstance(found, list) else []:
        if not isinstance(event, dict):
            continue
        kind = str(event.get("eventType") or "").lower()
        start = utc_moment(event.get("eventStartTimeGmt"))
        length = _number(event.get("durationInMilliseconds"), 0, 2 * 86400000)
        if not kind or start is None or not length:
            continue
        offset = _number(event.get("timezoneOffset"), -16 * 3600000, 16 * 3600000)
        local = (start + timedelta(milliseconds=offset)).replace(tzinfo=None) if offset is not None else start.astimezone(tz).replace(tzinfo=None)
        finish = local + timedelta(milliseconds=length)
        if finish <= start_of_day or local >= end_of_day:
            continue
        events.append(prune({"type": kind, "start": clock(max(local, start_of_day)), "end": clock(min(finish, end_of_day)),
                             "body_battery_impact": event.get("bodyBatteryImpact"),
                             "feedback": event.get("shortFeedback")}))
    return sorted(events, key=lambda e: e["start"])

# ---- reading the cache ----------------------------------------------------------

def activities_between(session, start, end):
    rows = session.scalars(select(HealthActivity).where(HealthActivity.day >= start, HealthActivity.day <= end)
                           .order_by(HealthActivity.day, HealthActivity.activity_id)).all()
    return [json.loads(row.summary) for row in rows]


def fingerprint(activity):
    """What identifies a version of a workout: the figures that change when it's edited in Garmin Connect."""
    return "|".join(str(activity.get(k)) for k in ("start", "type", "duration_minutes", "distance_km", "calories", "elevation_gain_m"))[:80]


def activity(session, activity_id):
    row = session.get(HealthActivity, activity_id)
    return json.loads(row.summary) if row else None


def activity_detail(session, activity):
    """A workout's stored detail (see summarize_detail), with whether the workout has been edited since. None: not fetched."""
    row = session.get(ActivityDetail, activity["id"])
    if row is None:
        return None
    return {**json.loads(row.data), "fetched_at": row.fetched_at.isoformat(), "current": row.fingerprint == fingerprint(activity)}


def fitness_days(session, end):
    """The fitness score for every day from its start to `end`, from the workouts cached now."""
    return fitness.series(activities_between(session, fitness.START, end), end)


def unsynced_days(session, start, end):
    """How many days in a range have never been synced, so any workouts on them are unknown."""
    if end < start:
        return 0
    return (end - start).days + 1 - session.scalar(select(func.count()).select_from(HealthDay)
                                                   .where(HealthDay.day >= start, HealthDay.day <= end))


def health_day(session, day, include_raw=False):
    """A day's Garmin summary with the night before it from Polar, when Polar has it (see polar.overlay)."""
    row = session.get(HealthDay, day)
    night = polar.nights_between(session, day, day).get(day)
    result = {"date": day.isoformat(), "synced": row is not None,
              "synced_at": row.synced_at.isoformat() if row else None,
              "summary": polar.overlay(json.loads(row.summary) if row else {}, night),
              "activities": activities_between(session, day, day)}
    if night:
        result["polar_night"] = True
    if include_raw:
        result["raw"] = json.loads(row.raw) if row and row.raw else {}
        if night:
            result["raw_polar"] = polar.raw_night(session, day)
    return result


def health_range(session, start, end):
    rows = {r.day: r for r in session.scalars(select(HealthDay).where(HealthDay.day >= start, HealthDay.day <= end))}
    nights = polar.nights_between(session, start, end)
    activities = {}
    for activity in activities_between(session, start, end):
        activities.setdefault(activity.get("date"), []).append(activity)
    days = []
    for offset in range((end - start).days + 1):
        day = start + timedelta(days=offset)
        row = rows.get(day)
        entry = {"date": day.isoformat(), "synced": row is not None,
                 "synced_at": row.synced_at.isoformat() if row else None,
                 "summary": polar.overlay(json.loads(row.summary) if row else {}, nights.get(day)),
                 "activities": activities.get(day.isoformat(), [])}
        if day in nights:
            entry["polar_night"] = True
        days.append(entry)
    return days


def health_timeline(session, day, start=None, end=None):
    """A day's 15-minute slots, optionally only those starting between two HH:MM times (inclusive)."""
    row = session.get(HealthTimeline, day)
    slots = json.loads(row.slots) if row else []
    if start:
        slots = [s for s in slots if s["time"] >= start]
    if end:
        slots = [s for s in slots if s["time"] <= end]
    events = json.loads(row.events or "[]") if row else []
    if start:
        events = [e for e in events if e["end"] > start]
    if end:
        events = [e for e in events if e["start"] <= end]
    return {"date": day.isoformat(), "available": row is not None,
            "synced_at": row.synced_at.isoformat() if row else None,
            "interval_minutes": SLOT_MINUTES, "slots": slots, "events": events}

# ---- describing Garmin's answers (for the diagnostics in the Garmin status) --------

def _keys(value):
    if isinstance(value, dict):
        names = [f"{k}[{len(v)}]" if isinstance(v, list) else str(k) for k, v in sorted(value.items(), key=lambda kv: str(kv[0]))]
        return "keys " + ", ".join(names[:20]) + (" …" if len(names) > 20 else "")
    if isinstance(value, list):
        return f"a list of {len(value)}"
    return type(value).__name__


def describe_answer(data):
    """The shape of a Garmin answer (field names, list lengths, value types), never its values."""
    if data is None:
        return "an empty answer"
    if isinstance(data, list):
        first = next((item for item in data if item is not None), None)
        return f"a list of {len(data)}" + (f"; first item has {_keys(first)}" if first is not None else "")
    if isinstance(data, dict):
        return f"an object with {_keys(data)}"
    return f"a {type(data).__name__}"


def describe_error(error):
    text = " ".join(str(getattr(error, "text", "") or "").split())[:160]
    return f"HTTP {error.status}" + (f": {text}" if text else "")


class _SignedOut(Exception):
    """Garmin rejected the saved account sign-in."""


class _Failed:
    def __init__(self, message):
        self.message = message


# ---- the link -------------------------------------------------------------------

class GarminLink:
    def __init__(self, settings, sessions, http=None):
        self.settings, self.sessions = settings, sessions
        self.http = http or GarminHTTP()
        key = hashlib.sha256(b"food-diary/garmin-tokens/" + settings.session_secret.encode()).digest()
        self.fernet = Fernet(base64.urlsafe_b64encode(key))
        self.lock = threading.Lock()
        # Data Garmin keeps but doesn't list for the Personal API: kind -> working candidate, or False once refused.
        self.battery_chunks = None  # whether Garmin's 15-minute Body Battery answer is readable (None: not asked yet)
        self.account_factory, self.account_client, self.account_tokens, self.account_retry_at = None, None, None, 0.0
        # Where each workout's laps come from: the Personal API (None: not asked yet, False: it refused) and the
        # signed-in account (False once it failed); laps_paused stops asking for the rest of one sync.
        self.laps_api, self.laps_account, self.laps_paused = None, None, False
        self.detail_refused = set()  # kinds of workout detail the Personal API has said it doesn't share
        self.probes = {}  # what Garmin answered when each kind of 15-minute data was first tried, for the status
        # Request pacing. Background downloads space requests out and wait out Garmin's rate limit
        # ("patient"); a sync someone is waiting on uses a short gap and reports the limit at once.
        self.sleep, self.gap, self.patient, self.last_request = time.sleep, QUICK_GAP, False, 0.0
        self.job = None

    def encrypt(self, value):
        return self.fernet.encrypt(value.encode()).decode()

    def decrypt(self, value):
        try:
            return self.fernet.decrypt(value.encode()).decode() if value else None
        except InvalidToken:
            return None

    def zone(self):
        from zoneinfo import ZoneInfo
        return ZoneInfo(self.settings.timezone)

    def today(self):
        return datetime.now(self.zone()).date()

    def connected(self):
        with self.sessions() as db:
            return db.get(GarminAccount, 1) is not None

    def status(self):
        with self.sessions() as db:
            account = db.get(GarminAccount, 1)
            first, last, count = db.execute(select(func.min(HealthDay.day), func.max(HealthDay.day), func.count(HealthDay.day))).one()
            return {
                "connected": account is not None,
                "key_page": KEY_PAGE,
                "connected_at": account.connected_at.isoformat() if account else None,
                "last_sync_at": account.last_sync_at.isoformat() if account and account.last_sync_at else None,
                "last_error": (account.last_error or None) if account else None,
                "synced_days": {"count": count, "first": first.isoformat() if first else None, "last": last.isoformat() if last else None},
                "history_download": self.job_status(),
                "account": self.account_status(),
                "fifteen_minute_data": self.probe_report(),
            }

    def save_key(self, api_key):
        """Check the key by exchanging it for a token, then store both encrypted."""
        api_key = "".join((api_key or "").split())
        if api_key.lower().startswith("apikey"):
            api_key = api_key[6:]
        if len(api_key) < 16:
            raise GarminError(f"Paste the Personal API key Garmin showed when you created it at {KEY_PAGE}.")
        try:
            token = self.http.exchange(api_key)
        except ApiError as error:
            error.path = TOKEN_PATH
            log.warning("Garmin didn't accept the Personal API key: %s", detail(error))
            raise describe(error) from error
        with self.sessions.begin() as db:
            account = db.get(GarminAccount, 1) or GarminAccount(id=1)
            account.api_key = self.encrypt(api_key)
            account.access_token = self.encrypt(token)
            account.token_expires_at = token_expiry(token)
            account.connected_at = utcnow()
            account.last_error = ""
            db.merge(account)
        return {"connected": True}

    def disconnect(self):
        """Forget the key. Synced health days stay; they are the owner's data."""
        with self.sessions.begin() as db:
            db.execute(delete(GarminAccount))
        return {"connected": False}

    # Tokens -------------------------------------------------------------------

    def _token(self, force=False):
        with self.sessions() as db:
            account = db.get(GarminAccount, 1)
            if account is None:
                raise GarminError("Garmin isn’t connected. Add your Personal API key in the diary’s Settings first.")
            api_key, token = self.decrypt(account.api_key), self.decrypt(account.access_token)
            expires = account.token_expires_at or 0
        if not api_key:
            raise GarminError("The saved Garmin key can’t be read (the session secret changed). Paste your Personal API key again in Settings.")
        if token and not force and expires - time.time() > TOKEN_REFRESH_WINDOW:
            return token
        try:
            token = self.http.exchange(api_key)
        except ApiError as error:
            # Without a token every request would fail the same way: stop rather than try each one.
            error.path, error.fatal = TOKEN_PATH, True
            raise
        with self.sessions.begin() as db:
            account = db.get(GarminAccount, 1)
            if account:
                account.access_token, account.token_expires_at = self.encrypt(token), token_expiry(token)
        return token

    def _get(self, path, params=None, renew=True):
        return self._paced(lambda: self._fetch(path, params, renew))

    def _paced(self, request):
        """Run a Garmin request with pacing; in background downloads, wait and retry when Garmin says to slow down."""
        attempt = 0
        while True:
            wait = self.last_request + self.gap - time.monotonic()
            if wait > 0:
                self.sleep(wait)
            self.last_request = time.monotonic()
            try:
                return request()
            except ApiError as error:
                if error.status != 429 or not self.patient or attempt >= len(BACKOFF):
                    raise
                pause = max(BACKOFF[attempt], error.retry_after or 0)
                attempt += 1
                self._set_job(waiting_until=(utcnow() + timedelta(seconds=pause)).isoformat(),
                              waits=(self.job or {}).get("waits", 0) + 1)
                self.sleep(pause)
                self._set_job(waiting_until=None)

    def _fetch(self, path, params, renew):
        token = self._token()
        try:
            return self._call(token, path, params)
        except ApiError as error:
            if error.status != 401 or not renew:
                raise
        # A token can be revoked before it expires; get a new one once.
        return self._call(self._token(force=True), path, params)

    def _call(self, token, path, params):
        try:
            return self.http.get(token, path, params)
        except ApiError as error:
            error.path = path
            raise

    def _set_job(self, **values):
        if self.job and self.job.get("state") == "running":
            self.job.update(values)

    def _record_error(self, message):
        with self.sessions.begin() as db:
            account = db.get(GarminAccount, 1)
            if account:
                account.last_error = message

    # Syncing ------------------------------------------------------------------

    def sync(self, start, end, max_days=31):
        today = self.today()
        end = min(end, today)
        if end < start:
            raise GarminError("Choose dates up to today, with the end on or after the start.")
        if (end - start).days + 1 > max_days:
            raise GarminError(f"Sync at most {max_days} days at a time.")
        if not self.lock.acquire(blocking=False):
            raise GarminError("A Garmin sync is already running. Try again in a minute.")
        try:
            recheck = today - timedelta(days=RECHECK_DAYS - 1)
            return self._sync(start, end, workouts_from=min(start, recheck) if end >= today - timedelta(days=1) else start)
        finally:
            self.lock.release()

    def _optional(self, warnings, label, path, params=None):
        try:
            return self._get(path, params)
        except ApiError as error:
            if is_fatal(error):
                raise
            if error.status not in (204, 404):
                log.warning("Garmin %s unavailable: %s", label, detail(error))
                warnings.append(f"{label} unavailable (HTTP {error.status})")
            return None

    def _probed(self, kind, result, attempts):
        self.probes[kind] = {"result": result, "checked_at": utcnow().isoformat(), "attempts": attempts}

    def probe_report(self):
        """What Garmin answered when 15-minute data was first fetched since the server started.
        Shapes only (field names, list lengths), never values."""
        report = {"body_battery": self.probes.get("body_battery", {"result": "not tried since the server started"})}
        linked = self.account_status()["linked"]
        for kind in ("steps", "stress"):
            report[kind] = self.probes.get(kind) or {"result": "not tried since the server started" if linked else
                                                     "needs your Garmin account: Garmin’s Personal API answers HTTP 404"}
        for kind in ("laps", "trace", "zones"):
            report[kind] = self.probes.get(kind, {"result": "not tried since the server started"})
        return report

    # Garmin account sign-in (steps and stress every 15 minutes) ----------------------

    def account_status(self):
        with self.sessions() as db:
            account = db.get(GarminAccount, 1)
            linked = bool(account and account.account_tokens)
            return {"linked": linked,
                    "linked_at": account.account_linked_at.isoformat() if linked and account.account_linked_at else None,
                    "error": (account.account_error or None) if linked else None}

    def _new_account_client(self, **values):
        if self.account_factory:
            return self.account_factory(**values)
        from garminconnect import Garmin
        return Garmin(retry_attempts=1, **values)

    @staticmethod
    def _account_error(error):
        """A GarminError with a message for the person signing in, from the Garmin library's exceptions."""
        name = type(error).__name__
        if name == "GarminConnectTooManyRequestsError":
            return GarminError("Garmin is limiting sign-ins right now. Wait 15 minutes or so and try again.")
        if name == "GarminConnectAuthenticationError":
            return GarminError("Garmin didn’t accept that email and password, or the code. Check them and try again.")
        return GarminError("Couldn’t sign in to Garmin. Garmin may be blocking sign-ins from this server; try again later.")

    def account_login(self, email, password):
        """Sign in with the Garmin account's email and password. The password goes to Garmin only and isn't kept.
        Returns {"needs_mfa": True} when Garmin sends a code; finish with account_mfa."""
        if not self.connected():
            raise GarminError("Link your Personal API key first.")
        email, password = (email or "").strip(), password or ""
        if "@" not in email or not password:
            raise GarminError("Enter the email and password you use for Garmin Connect.")
        client = self._new_account_client(email=email, password=password, return_on_mfa=True)
        try:
            status, state = client.login()
        except Exception as error:
            raise self._account_error(error) from None
        finally:
            password = None
        if status == "needs_mfa":
            with self.sessions.begin() as db:
                db.merge(AuthRecord(key="garmin-account-mfa", kind="garmin-mfa", payload=self.encrypt(json.dumps(state)),
                                    expires_at=int(time.time()) + MFA_SECONDS))
            return {"needs_mfa": True}
        self._save_account(client)
        return {"linked": True}

    def account_mfa(self, code):
        code = "".join((code or "").split())
        if not code.isdigit():
            raise GarminError("Enter the code Garmin sent you.")
        with self.sessions() as db:
            record = db.get(AuthRecord, "garmin-account-mfa")
            state = self.decrypt(record.payload) if record and record.expires_at > time.time() else None
        if not state:
            raise GarminError("That sign-in has expired. Start again with your email and password.")
        client = self._new_account_client(return_on_mfa=True)
        try:
            client.resume_login(json.loads(state), code)
        except Exception as error:
            raise self._account_error(error) from None
        with self.sessions.begin() as db:
            db.execute(delete(AuthRecord).where(AuthRecord.key == "garmin-account-mfa"))
        self._save_account(client)
        return {"linked": True}

    def account_unlink(self):
        with self.sessions.begin() as db:
            account = db.get(GarminAccount, 1)
            if account:
                account.account_tokens, account.account_linked_at, account.account_error = None, None, ""
        self.account_client, self.account_tokens = None, None
        return {"linked": False}

    def _save_account(self, client):
        tokens = client.client.dumps()
        with self.sessions.begin() as db:
            account = db.get(GarminAccount, 1)
            if account is None:
                raise GarminError("Link your Personal API key first.")
            account.account_tokens = self.encrypt(tokens)
            account.account_linked_at, account.account_error = utcnow(), ""
        self.account_client, self.account_tokens, self.account_retry_at = client, tokens, 0.0
        self.probes.pop("steps", None)
        self.probes.pop("stress", None)
        if self.laps_account is False:
            self.laps_account = None

    def _account_problem(self, message):
        with self.sessions.begin() as db:
            account = db.get(GarminAccount, 1)
            if account and account.account_tokens:
                account.account_error = message

    def _account(self):
        """The signed-in Garmin account client for this sync, or None. Tokens refresh themselves; _keep_account saves them."""
        if self.account_client is not None:
            return self.account_client
        with self.sessions() as db:
            account = db.get(GarminAccount, 1)
            tokens = self.decrypt(account.account_tokens) if account and account.account_tokens else None
        if not tokens:
            return None
        if time.monotonic() < self.account_retry_at:
            return None  # it failed a moment ago; don't sign in again for every day of a download
        client = self._new_account_client()
        try:
            result = self._paced(lambda: self._account_call(lambda: client.login(tokenstore=tokens)))
        except _SignedOut:
            self._account_problem("Garmin signed the diary out of your account. Sign in again in Settings to keep "
                                  "steps and stress every 15 minutes.")
            return None
        if isinstance(result, _Failed):
            self.account_retry_at = time.monotonic() + 900
            for kind in ("steps", "stress"):
                self._probed(kind, "error", [{"request": "Garmin account: login(saved tokens)", "answer": result.message}])
            return None
        self.account_client, self.account_tokens = client, tokens
        return client

    def _keep_account(self):
        """Save refreshed sign-in tokens so the next start doesn't need a new sign-in."""
        client = self.account_client
        if client is None:
            return
        try:
            tokens = client.client.dumps()
        except Exception:
            return
        if tokens != self.account_tokens:
            with self.sessions.begin() as db:
                account = db.get(GarminAccount, 1)
                if account and account.account_tokens:
                    account.account_tokens = self.encrypt(tokens)
            self.account_tokens = tokens

    def _account_call(self, call):
        """Run a Garmin library call, turning its exceptions into the sync's own: rate limits become HTTP 429 (so
        background downloads wait them out), 'not found' means no data, a rejected sign-in stops account use."""
        try:
            return call()
        except Exception as error:
            name = type(error).__name__
            if name == "GarminConnectTooManyRequestsError":
                raise ApiError(429) from None
            if name == "GarminConnectNotFoundError":
                return None
            if name == "GarminConnectAuthenticationError":
                raise _SignedOut() from None
            return _Failed(f"{name}: {' '.join(str(error).split())[:160]}")

    def _account_data(self, kind, iso, valid):
        """Steps or stress for a day from the Garmin account, or None."""
        client = self._account()
        if client is None:
            return None
        method = client.get_steps_data if kind == "steps" else client.get_stress_data
        try:
            data = self._paced(lambda: self._account_call(lambda: method(iso)))
        except _SignedOut:
            self.account_client = None
            self._account_problem("Garmin signed the diary out of your account. Sign in again in Settings to keep "
                                  "steps and stress every 15 minutes.")
            return None
        request = f"Garmin account: {'get_steps_data' if kind == 'steps' else 'get_stress_data'}(date)"
        if isinstance(data, _Failed):
            if kind not in self.probes:
                self._probed(kind, "error", [{"request": request, "answer": data.message}])
            return None
        if kind not in self.probes:
            self._probed(kind, "available" if valid(data) else "unexpected answer",
                         [{"request": request, "answer": describe_answer(data)}])
        return data if valid(data) else None

    def _laps(self, activity_id, kind):
        """One workout's laps (each km or 5 km as the watch split it, a swim's intervals and lengths), or None
        when Garmin doesn't share them. Tries the Personal API, then the signed-in Garmin account."""
        if self.laps_paused:
            return None
        path = f"/activity-service/activity/{activity_id}/splits"
        if self.laps_api is not False:
            try:
                data = self._get(path)
            except ApiError as error:
                if error.status in (0, 429) or error.fatal:
                    self.laps_paused = True  # keep the workouts themselves; ask for laps again next sync
                    return None
                if error.status not in (401, 403, 404, 405, 501):
                    log.warning("Garmin laps for workout %s unavailable: %s", activity_id, detail(error))
                    return None
                self.laps_api = False
                self._probed("laps", "not shared by the Personal API",
                             [{"request": "/activity-service/activity/{id}/splits", "answer": describe_error(error)}])
            else:
                laps = summarize_laps(data, kind)
                if self.laps_api is None:
                    self._probed("laps", "available" if laps is not None else "unexpected answer",
                                 [{"request": "/activity-service/activity/{id}/splits", "answer": describe_answer(data)}])
                if laps is not None:
                    self.laps_api = True
                    return laps
                self.laps_api = False
        if self.laps_account is False:
            return None
        client = self._account()
        if client is None or not hasattr(client, "get_activity_splits"):
            return None
        request = "Garmin account: get_activity_splits(id)"
        try:
            data = self._paced(lambda: self._account_call(lambda: client.get_activity_splits(activity_id)))
        except _SignedOut:
            self.account_client, self.laps_account = None, False
            return None
        except ApiError:
            self.laps_paused = True
            return None
        laps = None if isinstance(data, _Failed) else summarize_laps(data, kind)
        if self.laps_account is None:
            answer = data.message if isinstance(data, _Failed) else describe_answer(data)
            self._probed("laps", "available from your Garmin account" if laps is not None else "error",
                         [*self.probes.get("laps", {}).get("attempts", []), {"request": request, "answer": answer}])
        # One workout without readable laps doesn't stop the others being asked for once laps have worked.
        self.laps_account = laps is not None or self.laps_account is True
        return laps

    def _detail_part(self, kind, activity_id, ending, method, valid, params=None):
        """One part of a workout's detail from the Personal API, or else the signed-in Garmin account; None when neither
        shares it. Rate limits, lost connections and a rejected key are raised."""
        attempts = []
        request = f"/activity-service/activity/{{id}}/{ending}"

        def tried(source, asked, data=None, answer=None):
            attempts.append({"request": asked, "answer": answer or describe_answer(data)})
            if answer is None and valid(data):
                self._probed(kind, source, attempts)
                return True
            self._probed(kind, "not shared", attempts)
            return False

        if kind not in self.detail_refused:
            try:
                data = self._get(request.replace("{id}", str(activity_id)), params)
            except ApiError as error:
                if error.status in (0, 429) or error.fatal:
                    raise
                if error.status in (401, 403, 405, 501):  # a 404 may only be this one workout
                    self.detail_refused.add(kind)
                tried(None, request, answer=describe_error(error))
            else:
                if tried("available", request, data):
                    return data
        client = self._account()
        if client is None or not hasattr(client, method):
            return None
        arguments = [int(v) for v in (params or {}).values()]
        try:
            data = self._paced(lambda: self._account_call(lambda: getattr(client, method)(activity_id, *arguments)))
        except _SignedOut:
            self.account_client = None
            self._account_problem("Garmin signed the diary out of your account. Sign in again in Settings.")
            return None
        failed = data.message if isinstance(data, _Failed) else None
        return data if tried("available from your Garmin account", f"Garmin account: {method}(id)", data, failed) else None

    def workout_detail(self, activity_id):
        """Fetch one workout's readings, zones and route from Garmin and keep them. Asked for when its page is opened."""
        with self.sessions() as db:
            workout = activity(db, activity_id)
        if workout is None:
            raise GarminError("That workout isn’t in the diary.")
        if not self.lock.acquire(timeout=DETAIL_WAIT):
            raise GarminError("A Garmin sync is running. Try again in a minute.")
        try:
            trace = self._detail_part("trace", activity_id, "details", "get_activity_details",
                                      lambda d: isinstance(d, dict) and bool(d.get("activityDetailMetrics") or dig(d, "geoPolylineDTO", "polyline")),
                                      {"maxChartSize": 2000, "maxPolylineSize": 4000})
            zones = self._detail_part("zones", activity_id, "hrTimeInZones", "get_activity_hr_in_timezones",
                                      lambda d: isinstance(d, list) and bool(d)) if workout.get("avg_hr") else None
            self._keep_account()
        except ApiError as error:
            raise describe(error) from error
        finally:
            self.lock.release()
        found = summarize_detail(trace, zones, workout.get("type"))
        if found is None:
            status = self.account_status()
            raise GarminError("Garmin has no more detail for this workout." if status["linked"] and not status["error"] else
                              "Garmin only shares the full recording through your Garmin account. Sign in to it in Settings, "
                              "then come back to this page.")
        with self.sessions.begin() as db:
            db.merge(ActivityDetail(activity_id=activity_id, data=json.dumps(found, separators=(",", ":")),
                                    fingerprint=fingerprint(workout), fetched_at=utcnow()))
        return {"trace": bool(found["trace"]), "route": bool(found["route"]), "zones": bool(found["zones"])}

    def _activity(self, activity_id):
        """One activity's own page of data, from the Personal API or else the signed-in Garmin account, or None."""
        try:
            data = self._get(f"/activity-service/activity/{activity_id}")
            if isinstance(data, dict):
                return data
        except ApiError as error:
            if error.status in (0, 429) or error.fatal:
                return None
            log.info("Garmin's Personal API didn't share activity %s: %s", activity_id, detail(error))
        client = self._account()
        if client is None or not hasattr(client, "get_activity"):
            return None
        try:
            data = self._paced(lambda: self._account_call(lambda: client.get_activity(activity_id)))
        except _SignedOut:
            self.account_client = None
            return None
        except ApiError:
            return None
        return data if isinstance(data, dict) else None

    def _legs(self, parent):
        """A triathlon's swim, bike and run (not the transitions), or None unless Garmin gave every one.
        The activity list only has the whole race, which names its legs on its own page."""
        ids = dig(self._activity(parent["id"]) or {}, "metadataDTO", "childIds")
        legs = []
        for leg_id in ids if isinstance(ids, list) else []:
            raw = leg_activity(self._activity(leg_id))
            leg = summarize_activity(raw) if raw else {}
            if not leg.get("id") or not leg.get("date"):
                return None
            if "transition" not in leg["type"].lower():
                legs.append({**leg, "parent_id": parent["id"]})
        return legs or None

    def _add_legs(self, summaries, stored):
        """Put each triathlon's legs beside it, asking Garmin again only when the race itself has changed."""
        listed = {s["id"]: s for s in summaries}
        for parent in [s for s in summaries if fitness.is_parent(s)]:
            before = stored.get(parent["id"], {})
            legs = [stored[i] for i in before.get("leg_ids", []) if i in stored]
            same = {k: v for k, v in before.items() if k not in ("leg_ids", "laps")} == parent
            if not legs or not same:
                legs = self._legs(parent) or legs
            if legs:
                parent["leg_ids"] = [leg["id"] for leg in legs]
            for leg in legs:
                if leg["id"] in listed:
                    listed[leg["id"]]["parent_id"] = parent["id"]
                else:
                    summaries.append(dict(leg))
        return summaries

    def _battery_reports(self, warnings, start, end):
        """Body Battery reports by date. Asks for the lowest and highest reading in each 15-minute interval
        (chunks=96); if Garmin's answer to that has no readable readings, falls back to the plain report."""
        params = {"startDate": start.isoformat(), "endDate": end.isoformat()}
        path = "/wellness-service/wellness/bodyBattery/reports/daily"
        reports = None
        if self.battery_chunks is not False:
            reports = self._optional(warnings, "Body Battery", path, {**params, "chunks": 1440 // SLOT_MINUTES})
            listed = [r for r in reports or [] if isinstance(r, dict)]
            sample = next((r for r in listed if r.get("bodyBatteryValuesArray")), None)
            if sample is not None:
                rows = sample["bodyBatteryValuesArray"]
                first = rows[0] if isinstance(rows, list) and rows else None
                answer = (f"{describe_answer(sample)}; {len(rows) if isinstance(rows, list) else 0} readings on {sample.get('date')}, "
                          f"rows like [{', '.join(type(v).__name__ for v in first) if isinstance(first, list) else type(first).__name__}]")
                attempt = [{"request": path + "?startDate=…&endDate=…&chunks=96", "answer": answer}]
                if any(battery_readings(r) for r in listed):
                    if self.battery_chunks is None:
                        self._probed("body_battery", "available", attempt)
                    self.battery_chunks = True
                else:
                    self._probed("body_battery", "not readable, using the plain report", attempt)
                    self.battery_chunks, reports = False, None
        if reports is None:
            reports = self._optional(warnings, "Body Battery", path, params)
        return {str(r["date"])[:10]: r for r in reports or [] if isinstance(r, dict) and r.get("date")}

    def _sync(self, start, end, on_day=None, skip=frozenset(), workouts_from=None):
        workouts_from = workouts_from or start
        warnings, synced, activities_synced, stopped, skipped = [], 0, None, None, 0
        try:
            vo2_by_day = {}
            for entry in self._optional(warnings, "VO2 max", f"/metrics-service/metrics/maxmet/daily/{start}/{end}") or []:
                generic = (entry or {}).get("generic") or {}
                if generic.get("calendarDate"):
                    vo2_by_day[generic["calendarDate"]] = entry
            battery_by_day = {}
            piece = start
            while piece <= end:  # Garmin serves Body Battery reports for at most 31 days per request.
                piece_end = min(end, piece + timedelta(days=30))
                battery_by_day.update(self._battery_reports(warnings, piece, piece_end))
                piece = piece_end + timedelta(days=1)
            tz = self.zone()
            for offset in range((end - start).days + 1):
                day = start + timedelta(days=offset)
                iso = day.isoformat()
                if day in skip:
                    skipped += 1
                    if on_day:
                        on_day()
                    continue
                stats = self._optional(warnings, f"{iso}: daily summary", "/usersummary-service/usersummary/daily", {"calendarDate": iso})
                sleep = self._optional(warnings, f"{iso}: sleep", "/sleep-service/sleep/dailySleep", {"date": iso})
                hrv = self._optional(warnings, f"{iso}: HRV", f"/hrv-service/hrv/{iso}")
                if not stats and not sleep:
                    if on_day:
                        on_day()
                    continue
                heart = self._optional(warnings, f"{iso}: heart rate", "/wellness-service/wellness/dailyHeartRate", {"date": iso})
                stress = self._account_data("stress", iso, lambda d: isinstance(d, dict) and isinstance(d.get("stressValuesArray"), list))
                steps = self._account_data("steps", iso, lambda d: isinstance(d, list))
                slots = build_timeline(day, heart, battery_by_day.get(iso), tz, stress, steps)
                events = battery_events(day, battery_by_day.get(iso), tz)
                vo2 = vo2_by_day.get(iso)
                summary = summarize_day(stats if isinstance(stats, dict) else None, sleep if isinstance(sleep, dict) else None,
                                        hrv if isinstance(hrv, dict) else None, None, [vo2] if vo2 else None)
                raw = trim({"daily_summary": stats, "sleep": sleep, "hrv": (hrv or {}).get("hrvSummary") if isinstance(hrv, dict) else hrv,
                            "vo2max": vo2})
                with self.sessions.begin() as db:
                    db.merge(HealthDay(day=day, summary=json.dumps(summary), raw=json.dumps(raw), synced_at=utcnow()))
                    if slots or events:
                        db.merge(HealthTimeline(day=day, slots=json.dumps(slots, separators=(",", ":")),
                                                events=json.dumps(events, separators=(",", ":")),
                                                version=ACCOUNT_TIMELINE_VERSION if self.account_client else TIMELINE_VERSION,
                                                synced_at=utcnow()))
                    else:
                        db.execute(delete(HealthTimeline).where(HealthTimeline.day == day))
                synced += 1
                if on_day:
                    on_day()
            self.laps_paused = False
            activities = []
            for page in range(20):
                batch = self._get("/activitylist-service/activities/search/activities",
                                  {"startDate": workouts_from.isoformat(), "endDate": end.isoformat(),
                                   "start": page * ACTIVITY_PAGE_SIZE, "limit": ACTIVITY_PAGE_SIZE}) or []
                activities.extend(batch)
                if len(batch) < ACTIVITY_PAGE_SIZE:
                    break
            summaries = [s for s in (summarize_activity(raw) for raw in activities) if s.get("id") and s.get("date")]
            with self.sessions() as db:
                stored = {a.activity_id: json.loads(a.summary) for a in db.scalars(select(HealthActivity).where(
                    or_(HealthActivity.day.between(workouts_from, end),
                        HealthActivity.activity_id.in_([s["id"] for s in summaries]))))}
            summaries = self._add_legs(summaries, stored)
            for summary in summaries:
                before = stored.get(summary["id"], {})
                laps = before.get("laps")
                # Laps can be corrected in Garmin Connect (new elevation data, say), so ask again for the days being
                # synced and for any workout that has changed; keep the laps already here if Garmin doesn't answer.
                changed = {k: v for k, v in before.items() if k != "laps"} != summary
                in_range = summary["date"] >= start.isoformat()
                downloaded = laps is not None and date.fromisoformat(summary["date"]) in skip
                if summary.get("distance_km") and (changed or (in_range and not downloaded)):
                    fresh = self._laps(summary["id"], summary.get("type"))
                    laps = fresh if fresh is not None else laps
                if laps is not None:
                    summary["laps"] = laps
            with self.sessions.begin() as db:
                kept = set()
                for summary in summaries:
                    kept.add(summary["id"])
                    db.merge(HealthActivity(activity_id=summary["id"], day=date.fromisoformat(summary["date"]),
                                            summary=json.dumps(summary), synced_at=utcnow()))
                # Activities deleted in Garmin Connect disappear here too.
                stale = delete(HealthActivity).where(HealthActivity.day >= workouts_from, HealthActivity.day <= end)
                if kept:
                    stale = stale.where(HealthActivity.activity_id.not_in(kept))
                db.execute(stale)
                db.execute(delete(ActivityDetail).where(ActivityDetail.activity_id.not_in(select(HealthActivity.activity_id))))
            activities_synced = sum(s["date"] >= start.isoformat() for s in summaries)
        except (ApiError, GarminError) as error:
            if isinstance(error, ApiError):
                log.error("Garmin sync of %s to %s stopped after %d days: %s", start, end, synced, detail(error))
            stopped = describe(error)
            stopped.status = getattr(error, "status", None)
            self._record_error(str(stopped))
            if not synced:
                self._keep_account()
                raise stopped from error
        self._keep_account()
        if stopped is None:
            with self.sessions.begin() as db:
                account = db.get(GarminAccount, 1)
                if account:
                    account.last_sync_at, account.last_error = utcnow(), ""
        return {"start": start.isoformat(), "end": end.isoformat(), "days_synced": synced,
                "activities_synced": activities_synced, "stopped_early": str(stopped) if stopped else None,
                "stopped_status": stopped.status if stopped else None, "skipped_days": skipped,
                "warnings": warnings[:20]}

    # Background history download -------------------------------------------

    def job_status(self):
        return dict(self.job) if self.job else {"state": "idle"}

    def complete_days(self, start, end):
        """Days already downloaded in full: synced after 06:00 the next morning, with a current 15-minute timeline."""
        zone = self.zone()
        with self.sessions() as db:
            synced = dict(db.execute(select(HealthDay.day, HealthDay.synced_at)
                                     .where(HealthDay.day >= start, HealthDay.day <= end)).all())
            account = db.get(GarminAccount, 1)
            wanted = ACCOUNT_TIMELINE_VERSION if account and account.account_tokens and not account.account_error else TIMELINE_VERSION
            timelines = set(db.scalars(select(HealthTimeline.day).where(HealthTimeline.day >= start, HealthTimeline.day <= end,
                                                                        HealthTimeline.version >= wanted)))
        done = set()
        for day, at in synced.items():
            settled = datetime.combine(day + timedelta(days=1), datetime.min.time()).replace(hour=6, tzinfo=zone)
            at = at if at.tzinfo else at.replace(tzinfo=timezone.utc)  # SQLite drops the zone
            if day in timelines and at >= settled:
                done.add(day)
        return done

    def start_job(self, start, end):
        """Download a long range (up to two years) on a background thread: newest first, in paced batches of a week,
        skipping days already downloaded in full and waiting out Garmin's rate limit."""
        end = min(end, self.today())
        if end < start:
            raise GarminError("Choose dates up to today, with the end on or after the start.")
        total = (end - start).days + 1
        if total > MAX_HISTORY_DAYS:
            raise GarminError("Download at most two years at a time.")
        if not self.connected():
            raise GarminError("Garmin isn’t connected. Add your Personal API key in the diary’s Settings first.")
        if not self.lock.acquire(blocking=False):
            raise GarminError("A Garmin sync is already running. Try again in a minute.")
        self.job = {"state": "running", "start": start.isoformat(), "end": end.isoformat(), "total_days": total,
                    "done_days": 0, "days_synced": 0, "skipped_days": 0, "activities_synced": 0, "error": None,
                    "warnings": 0, "waits": 0, "waiting_until": None,
                    "started_at": utcnow().isoformat(), "finished_at": None}
        self.job_thread = threading.Thread(target=self._run_job, args=(start, end), daemon=True, name="garmin-history")
        self.job_thread.start()
        return self.job_status()

    def _run_job(self, start, end):
        job = self.job

        def tick():
            job["done_days"] += 1

        self.patient, self.gap = True, REQUEST_GAP
        try:
            complete = self.complete_days(start, end)
            batch_end, fetched = end, False
            while batch_end >= start:
                batch_start = max(start, batch_end - timedelta(days=BATCH_DAYS - 1))
                days = {batch_start + timedelta(days=n) for n in range((batch_end - batch_start).days + 1)}
                if days <= complete:  # nothing new here: no requests at all
                    job["done_days"] += len(days)
                    job["skipped_days"] += len(days)
                else:
                    if fetched:
                        self.sleep(BATCH_PAUSE)
                    result = self._sync(batch_start, batch_end, on_day=tick, skip=frozenset(days & complete))
                    fetched = True
                    job["days_synced"] += result["days_synced"]
                    job["skipped_days"] += result["skipped_days"]
                    job["activities_synced"] += result["activities_synced"] or 0
                    job["warnings"] += len(result["warnings"])
                    if result["stopped_early"]:
                        job["error"] = self._stopped_message(result["stopped_status"], result["stopped_early"])
                        break
                batch_end = batch_start - timedelta(days=1)
        except GarminError as error:
            job["error"] = self._stopped_message(getattr(error, "status", None), str(error))
        except Exception as error:  # keep the thread's failure visible instead of silent
            job["error"] = f"The download stopped unexpectedly ({type(error).__name__}). Try again."
        finally:
            self.patient, self.gap = False, QUICK_GAP
            job["state"] = "failed" if job["error"] else "done"
            job["waiting_until"] = None
            job["finished_at"] = utcnow().isoformat()
            self.lock.release()

    def _stopped_message(self, status, message):
        if status != 429:
            return message
        job = self.job
        return (f"Garmin is still limiting requests after waiting about {sum(BACKOFF) // 60} minutes, so the download "
                f"stopped at {job['done_days']} of {job['total_days']} days. Start it again later: days already "
                f"downloaded are skipped.")
