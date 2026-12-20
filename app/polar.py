"""Polar AccessLink API: sleep and Nightly Recharge from a Polar watch.

Which watch gives what: Garmin stays the source for heart rate through the day, SpO2, steps, Body Battery,
stress and workouts; Polar gives the nights: sleep length and timing, overnight HRV, sleeping heart rate and
Nightly Recharge. Polar nights are cached in their own table (polar_nights), never in Garmin's health_days, so a
Garmin sync can't overwrite a Polar night and the other way round. overlay() joins them when a day is read.

Linking is Polar's OAuth 2 flow: the owner registers an API client at admin.polaraccesslink.com with this diary's
/polar/callback as its redirect URL, then signs in to Polar Flow from Settings. Polar's access token doesn't come
with a refresh token; it is stored Fernet-encrypted with a key derived from SESSION_SECRET. AccessLink serves the
last 28 nights, so older nights can't be fetched after the fact; regular syncs keep every night once it's cached.
"""
import base64
import hashlib
import json
import logging
import os
import threading
from datetime import date, datetime
from urllib.parse import urlencode

import requests
from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy import delete, func, select

from .models import PolarAccount, PolarNight, utcnow

AUTH_URL = os.getenv("POLAR_AUTH_URL", "https://flow.polar.com/oauth2/authorization")
TOKEN_URL = os.getenv("POLAR_TOKEN_URL", "https://polarremote.com/v2/oauth2/token")
API_URL = os.getenv("POLAR_API_URL", "https://www.polaraccesslink.com/v3").rstrip("/")
ADMIN_PAGE = "https://admin.polaraccesslink.com"
SCOPE = "accesslink.read_all"
CALLBACK_PATH = "/polar/callback"
HISTORY_NIGHTS = 28  # AccessLink lists this many recent nights; older ones aren't served.

# Polar's scales, as Polar Flow words them.
RECHARGE_STATUS = {1: "very poor", 2: "poor", 3: "compromised", 4: "OK", 5: "good", 6: "very good"}
CHARGE_STATUS = {1: "much below usual", 2: "below usual", 3: "usual", 4: "above usual", 5: "much above usual"}
# Overnight readings that are Garmin's to give (SpO2, stress, Body Battery), kept when Polar provides the night.
GARMIN_NIGHT_KEYS = ("avg_spo2", "avg_stress", "body_battery_change")
SAMPLE_KEYS = ("hypnogram", "heart_rate_samples", "hrv_samples", "breathing_samples")
# Polar's hypnogram codes: 0 wake, 1 REM, 2 lighter non-REM (N1), 3 light non-REM (N2), 4 deep non-REM (N3),
# 5 not recognised (poor skin contact, say). Polar Flow counts N1 and N2 together as light sleep.
HYPNOGRAM_STAGES = {0: "awake", 1: "rem", 2: "light", 3: "light", 4: "deep"}

log = logging.getLogger("food_diary.polar")


class PolarError(RuntimeError):
    """A failure with a message that is safe and useful to show the user."""


class PolarApiError(Exception):
    def __init__(self, status, text=""):
        super().__init__(f"Polar returned HTTP {status}")
        self.status, self.text = status, text
        self.path = None


def detail(error):
    text = " ".join(str(getattr(error, "text", "") or "").split())[:300]
    return f"HTTP {getattr(error, 'status', None)} from {getattr(error, 'path', None) or 'Polar'}" + (f": {text}" if text else "")


class PolarHTTP:
    """The calls the diary makes to Polar: swap the sign-in code for a token, register, deregister, GET."""
    def __init__(self, timeout=30):
        self.timeout = timeout
        self.session = requests.Session()

    def _send(self, method, url, **kwargs):
        try:
            response = self.session.request(method, url, timeout=self.timeout, **kwargs)
        except requests.RequestException as error:
            raise PolarApiError(0, str(error)) from error
        if response.status_code == 204:
            return None
        if not response.ok:
            raise PolarApiError(response.status_code, response.text[:500])
        try:
            return response.json() if response.content else None
        except ValueError:
            raise PolarApiError(response.status_code, "an answer that isn't JSON")

    def exchange(self, client_id, client_secret, code, redirect_uri):
        return self._send("POST", TOKEN_URL, auth=(client_id, client_secret),
                          data={"grant_type": "authorization_code", "code": code, "redirect_uri": redirect_uri},
                          headers={"Accept": "application/json;charset=UTF-8"})

    def _headers(self, token):
        return {"Accept": "application/json", "Authorization": f"Bearer {token}"}

    def register(self, token, member_id):
        """Register the user with this API client; 409 means they already are, which is fine."""
        try:
            self._send("POST", API_URL + "/users", json={"member-id": member_id},
                       headers={**self._headers(token), "Content-Type": "application/json"})
        except PolarApiError as error:
            if error.status != 409:
                raise

    def deregister(self, token, user_id):
        self._send("DELETE", f"{API_URL}/users/{user_id}", headers=self._headers(token))

    def get(self, token, path):
        try:
            return self._send("GET", API_URL + path, headers=self._headers(token))
        except PolarApiError as error:
            error.path = path
            raise


# ---- summarising a night ---------------------------------------------------------

def _number(value):
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _minutes(seconds):
    seconds = _number(seconds)
    return round(seconds / 60) if seconds is not None and seconds >= 0 else None


def _rounded(value, places=1):
    value = _number(value)
    return None if value is None else round(value) if places == 0 else round(value, places)


def _wall_clock(value):
    """Polar's '2026-12-20T23:41:07+11:00' as the watch's wall clock, '2026-12-20T23:41' (as Garmin's sleep shows)."""
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).strftime("%Y-%m-%dT%H:%M")
    except ValueError:
        return None


def _samples(values, low, high):
    if not isinstance(values, dict):
        return []
    return [v for v in values.values() if _number(v) is not None and low <= v <= high]


def prune(value):
    if isinstance(value, dict):
        cleaned = {k: prune(v) for k, v in value.items()}
        return {k: v for k, v in cleaned.items() if v not in (None, {}, [], "")}
    return value


def summarize_night(sleep=None, recharge=None):
    """One Polar night in the diary's shape: a sleep section (the keys Garmin's sleep uses, plus Polar's own),
    an hrv section, and nightly_recharge. Durations in Polar's answers are seconds."""
    sleep, recharge = sleep or {}, recharge or {}
    stages = [_number(sleep.get(k)) for k in ("light_sleep", "deep_sleep", "rem_sleep", "unrecognized_sleep_stage")]
    asleep = sum(s for s in stages if s) if any(s is not None for s in stages) else None
    heart = _samples(sleep.get("heart_rate_samples"), 20, 250)
    hrv = _rounded(recharge.get("heart_rate_variability_avg"), 0)
    status = _number(recharge.get("nightly_recharge_status"))
    return prune({
        "sleep": {
            "source": "polar" if sleep or recharge else None,
            "start": _wall_clock(sleep.get("sleep_start_time")), "end": _wall_clock(sleep.get("sleep_end_time")),
            "total_minutes": _minutes(asleep), "deep_minutes": _minutes(sleep.get("deep_sleep")),
            "light_minutes": _minutes(sleep.get("light_sleep")), "rem_minutes": _minutes(sleep.get("rem_sleep")),
            "awake_minutes": _minutes(sleep.get("total_interruption_duration")),
            "goal_minutes": _minutes(sleep.get("sleep_goal")),
            "score": _rounded(sleep.get("sleep_score"), 0),
            "sleep_charge": CHARGE_STATUS.get(sleep.get("sleep_charge")),
            "continuity": _rounded(sleep.get("continuity")), "cycles": _number(sleep.get("sleep_cycles")),
            "avg_hr": _rounded(recharge.get("heart_rate_avg"), 0) or (round(sum(heart) / len(heart)) if heart else None),
            "lowest_hr": round(min(heart)) if heart else None,
            "avg_overnight_hrv": hrv,
            "avg_respiration": _rounded(recharge.get("breathing_rate_avg")),
        },
        "hrv": {"source": "polar", "last_night_avg": hrv} if hrv is not None else None,
        "nightly_recharge": {
            "status": RECHARGE_STATUS.get(status), "status_level": status,
            "ans_charge": _rounded(recharge.get("ans_charge")),
            "ans_charge_status": CHARGE_STATUS.get(recharge.get("ans_charge_status")),
            "heart_rate_avg": _rounded(recharge.get("heart_rate_avg"), 0),
            "hrv_avg": hrv,
            "beat_to_beat_avg": _rounded(recharge.get("beat_to_beat_avg"), 0),
            "breathing_rate_avg": _rounded(recharge.get("breathing_rate_avg")),
        },
    })


def _moment(value):
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _clock_minutes(key):
    try:
        hours, minutes = str(key).split(":")[:2]
        return int(hours) * 60 + int(minutes)
    except ValueError:
        return None


def night_detail(sleep):
    """A night's stages and sleeping heart rate in time order, as minutes after it started:
    {"start": "23:10", "end": "06:55", "begin": minute of the day it started, "length": minutes,
     "segments": [{"stage": "deep", "from": 30.0, "to": 85.0}, ...], "heart": [[minutes, bpm], ...]}.
    Polar stamps both with the watch's clock time ("02:15"); each hypnogram stage lasts until the next one.
    None when the night has no start and end."""
    sleep = sleep if isinstance(sleep, dict) else {}
    start, end = _moment(sleep.get("sleep_start_time")), _moment(sleep.get("sleep_end_time"))
    if not start or not end or end <= start:
        return None
    length = (end - start).total_seconds() / 60
    begin = start.hour * 60 + start.minute + start.second / 60

    def offset(key):
        minute = _clock_minutes(key)
        if minute is None:
            return None
        after = (minute - begin) % 1440
        if after > length + 60:  # stamped a little before the recorded start
            after -= 1440
        return max(0.0, min(length, after))

    marks = sorted((at, code) for key, code in (sleep.get("hypnogram") or {}).items()
                   if _number(code) is not None and (at := offset(key)) is not None) \
        if isinstance(sleep.get("hypnogram"), dict) else []
    segments = []
    for index, (at, code) in enumerate(marks):
        until = marks[index + 1][0] if index + 1 < len(marks) else length
        if until <= at:
            continue
        stage = HYPNOGRAM_STAGES.get(code, "unknown")
        if segments and segments[-1]["stage"] == stage and abs(segments[-1]["to"] - at) < 0.05:
            segments[-1]["to"] = round(until, 2)
        else:
            segments.append({"stage": stage, "from": round(at, 2), "to": round(until, 2)})
    heart = sorted([round(at, 2), value] for key, value in (sleep.get("heart_rate_samples") or {}).items()
                   if _number(value) is not None and 20 <= value <= 250 and (at := offset(key)) is not None) \
        if isinstance(sleep.get("heart_rate_samples"), dict) else []
    return {"start": start.strftime("%H:%M"), "end": end.strftime("%H:%M"), "begin": begin, "length": round(length, 2),
            "segments": segments, "heart": heart}


def stage_check(sleep):
    """Whether the hypnogram's stage times add up to Polar's own stage totals: a check on reading it right."""
    detail = night_detail(sleep)
    if not detail or not detail["segments"]:
        return None
    timed = {}
    for seg in detail["segments"]:
        timed[seg["stage"]] = timed.get(seg["stage"], 0) + seg["to"] - seg["from"]
    totals = {"deep": sleep.get("deep_sleep"), "light": sleep.get("light_sleep"), "rem": sleep.get("rem_sleep")}
    off = [f"{stage} {round(timed.get(stage, 0))} vs {_minutes(seconds)} min" for stage, seconds in totals.items()
           if _number(seconds) is not None and abs(timed.get(stage, 0) - seconds / 60) > max(15, seconds / 60 * 0.2)]
    return ("differs from Polar's stage totals: " + ", ".join(off)) if off else "matches Polar's stage totals"


def night_for(session, day):
    """The stage timeline and sleeping heart rate for the night that ended on day, from Polar's saved answer."""
    row = session.get(PolarNight, day)
    raw = json.loads(row.raw) if row and row.raw else {}
    return night_detail(raw.get("sleep"))


def without_samples(answer):
    """A Polar night with its long per-minute sample lists replaced by their length."""
    if not isinstance(answer, dict):
        return answer
    return {k: (f"[{len(v)} samples omitted]" if k in SAMPLE_KEYS and isinstance(v, (dict, list)) else v)
            for k, v in answer.items()}


def overlay(summary, night):
    """A Garmin day with its night taken from Polar: Polar's sleep replaces Garmin's (keeping Garmin's overnight
    SpO2, stress and Body Battery change), Polar's overnight HRV replaces Garmin's, and nightly_recharge is added.
    A part Polar didn't record that night stays as Garmin had it."""
    if not night:
        return summary
    out = dict(summary or {})
    if night.get("sleep"):
        garmin_sleep = out.get("sleep") or {}
        out["sleep"] = {**night["sleep"], **{k: garmin_sleep[k] for k in GARMIN_NIGHT_KEYS if k in garmin_sleep}}
    for key in ("hrv", "nightly_recharge"):
        if night.get(key):
            out[key] = night[key]
    return out


def nights_between(session, start, end):
    """{date: Polar summary} for the cached nights between two dates."""
    rows = session.scalars(select(PolarNight).where(PolarNight.day >= start, PolarNight.day <= end))
    return {row.day: json.loads(row.summary) for row in rows}


def raw_night(session, day):
    """Polar's answers for a night, without the per-minute sample lists."""
    row = session.get(PolarNight, day)
    raw = json.loads(row.raw) if row and row.raw else {}
    return {kind: without_samples(answer) for kind, answer in raw.items()}


def describe_answer(data, key):
    if data is None:
        return "no nights (an empty answer)"
    items = data.get(key) if isinstance(data, dict) else None
    if not isinstance(items, list):
        return f"an unexpected answer ({'keys ' + ', '.join(sorted(map(str, data))[:12]) if isinstance(data, dict) else type(data).__name__})"
    sample = next((i for i in items if isinstance(i, dict)), None)
    return f"{len(items)} nights" + (f"; fields {', '.join(sorted(sample)[:30])}" if sample else "")


# ---- the link -------------------------------------------------------------------

class PolarLink:
    def __init__(self, settings, sessions, http=None):
        self.settings, self.sessions = settings, sessions
        self.http = http or PolarHTTP()
        key = hashlib.sha256(b"food-diary/polar-tokens/" + settings.session_secret.encode()).digest()
        self.fernet = Fernet(base64.urlsafe_b64encode(key))
        self.lock = threading.Lock()
        self.answers = {}  # what Polar last answered for sleep and Nightly Recharge (shapes only), for the status

    @property
    def redirect_uri(self):
        return self.settings.base_url + CALLBACK_PATH

    def configured(self):
        return bool(self.settings.polar_client_id and self.settings.polar_client_secret)

    def encrypt(self, value):
        return self.fernet.encrypt(value.encode()).decode()

    def decrypt(self, value):
        try:
            return self.fernet.decrypt(value.encode()).decode() if value else None
        except InvalidToken:
            return None

    def connected(self):
        with self.sessions() as db:
            return db.get(PolarAccount, 1) is not None

    def status(self):
        with self.sessions() as db:
            account = db.get(PolarAccount, 1)
            first, last, count = db.execute(select(func.min(PolarNight.day), func.max(PolarNight.day), func.count(PolarNight.day))).one()
        return {
            "configured": self.configured(), "connected": account is not None,
            "redirect_uri": self.redirect_uri, "admin_page": ADMIN_PAGE,
            "connected_at": account.connected_at.isoformat() if account else None,
            "last_sync_at": account.last_sync_at.isoformat() if account and account.last_sync_at else None,
            "last_error": (account.last_error or None) if account else None,
            "nights": {"count": count, "first": first.isoformat() if first else None, "last": last.isoformat() if last else None},
            "last_answers": self.answers or None,
        }

    def authorize_url(self, state):
        if not self.configured():
            raise PolarError("Polar isn’t set up on the server yet: add POLAR_CLIENT_ID and POLAR_CLIENT_SECRET.")
        return AUTH_URL + "?" + urlencode({"response_type": "code", "client_id": self.settings.polar_client_id,
                                           "redirect_uri": self.redirect_uri, "scope": SCOPE, "state": state})

    def member_id(self):
        """A stable, meaningless id for this diary's one user, as AccessLink registration asks for."""
        return "food-diary-" + hashlib.sha256(b"food-diary/polar-member/" + self.settings.session_secret.encode()).hexdigest()[:20]

    def finish(self, code):
        """Swap the code Polar sent back for an access token, register the user with the API client and save both."""
        if not self.configured():
            raise PolarError("Polar isn’t set up on the server yet: add POLAR_CLIENT_ID and POLAR_CLIENT_SECRET.")
        try:
            answer = self.http.exchange(self.settings.polar_client_id, self.settings.polar_client_secret, code, self.redirect_uri)
        except PolarApiError as error:
            error.path = "the token endpoint"
            log.warning("Polar didn't accept the sign-in code: %s", detail(error))
            if error.status in (400, 401):
                raise PolarError("Polar didn’t accept the sign-in. Check POLAR_CLIENT_ID, POLAR_CLIENT_SECRET and that the "
                                 f"client’s redirect URL is exactly {self.redirect_uri}, then link again.") from None
            raise self.describe(error) from None
        token = (answer or {}).get("access_token") if isinstance(answer, dict) else None
        user_id = (answer or {}).get("x_user_id") if isinstance(answer, dict) else None
        if not token or user_id is None:
            raise PolarError("Polar’s answer to the sign-in had no access token. Try linking again.")
        try:
            self.http.register(token, self.member_id())
        except PolarApiError as error:
            error.path = "/users"
            log.warning("Polar user registration failed: %s", detail(error))
            raise self.describe(error) from None
        with self.sessions.begin() as db:
            account = db.get(PolarAccount, 1) or PolarAccount(id=1)
            account.user_id, account.access_token = str(user_id), self.encrypt(token)
            account.connected_at, account.last_error = utcnow(), ""
            db.merge(account)
        return {"connected": True}

    def disconnect(self):
        """Deregister from the API client (which revokes the token) and forget it. Cached nights stay."""
        with self.sessions() as db:
            account = db.get(PolarAccount, 1)
            token, user_id = (self.decrypt(account.access_token), account.user_id) if account else (None, None)
        if token:
            try:
                self.http.deregister(token, user_id)
            except PolarApiError as error:  # already revoked in Polar Flow, or Polar is down: forget it anyway
                log.info("Polar deregistration didn't complete: %s", detail(error))
        with self.sessions.begin() as db:
            db.execute(delete(PolarAccount))
        return {"connected": False}

    @staticmethod
    def describe(error):
        status = getattr(error, "status", None)
        if status in (401, 403):
            return PolarError("Polar no longer accepts the diary’s access (it may have been removed in Polar Flow). "
                              "Link Polar again in Settings.")
        if status == 429:
            return PolarError("Polar is limiting requests right now. Try again in 15 minutes or so.")
        if status == 0:
            return PolarError("Couldn’t reach Polar. Try again shortly.")
        return PolarError(f"Polar returned an unexpected response (HTTP {status}). Try again shortly.")

    def _record(self, **values):
        with self.sessions.begin() as db:
            account = db.get(PolarAccount, 1)
            if account:
                for name, value in values.items():
                    setattr(account, name, value)

    def sync(self):
        """Fetch the nights Polar lists (the last 28) and cache each one. Returns what was saved."""
        if not self.lock.acquire(blocking=False):
            raise PolarError("A Polar sync is already running. Try again in a minute.")
        try:
            return self._sync()
        finally:
            self.lock.release()

    def _sync(self):
        with self.sessions() as db:
            account = db.get(PolarAccount, 1)
            token = self.decrypt(account.access_token) if account else None
        if account is None:
            raise PolarError("Polar isn’t linked. Link it in the diary’s Settings first.")
        if not token:
            raise PolarError("The saved Polar access can’t be read (the session secret changed). Link Polar again in Settings.")
        found, warnings = {}, []
        for kind, path, key in (("sleep", "/users/sleep", "nights"), ("nightly_recharge", "/users/nightly-recharge", "recharges")):
            try:
                data = self.http.get(token, path)
            except PolarApiError as error:
                log.warning("Polar %s unavailable: %s", kind, detail(error))
                self.answers[kind] = {"request": path, "answer": f"HTTP {error.status}", "checked_at": utcnow().isoformat()}
                if error.status in (0, 401, 403, 429):
                    message = str(self.describe(error))
                    self._record(last_error=message)
                    raise PolarError(message) from None
                warnings.append(f"{kind.replace('_', ' ')} unavailable (HTTP {error.status})")
                continue
            self.answers[kind] = {"request": path, "answer": describe_answer(data, key), "checked_at": utcnow().isoformat()}
            items = data.get(key) if isinstance(data, dict) else None
            if kind == "sleep" and isinstance(items, list):
                checks = [c for c in (stage_check(i) for i in items if isinstance(i, dict)) if c]
                if checks:
                    differing = [c for c in checks if c.startswith("differs")]
                    self.answers[kind]["stages"] = (f"Stage timeline {differing[0]} ({len(differing)} of {len(checks)} nights)"
                                                    if differing else f"Stage timeline matches Polar's stage totals ({len(checks)} nights)")
                    if differing:
                        log.warning("Polar hypnogram doesn't match its stage totals: %s", differing[0])
            for item in items if isinstance(items, list) else []:
                try:
                    day = date.fromisoformat(str((item or {}).get("date"))[:10])
                except ValueError:
                    continue
                found.setdefault(day, {})[kind] = item
        with self.sessions.begin() as db:
            for day, parts in found.items():
                row = db.get(PolarNight, day)
                raw = json.loads(row.raw) if row and row.raw else {}
                raw.update(parts)  # a part not fetched this time keeps Polar's last answer for it
                summary = summarize_night(raw.get("sleep"), raw.get("nightly_recharge"))
                db.merge(PolarNight(day=day, summary=json.dumps(summary), raw=json.dumps(raw), synced_at=utcnow()))
        self._record(last_sync_at=utcnow(), last_error="")
        days = sorted(found)
        return {"nights_synced": len(days), "first": days[0].isoformat() if days else None,
                "last": days[-1].isoformat() if days else None, "warnings": warnings}
