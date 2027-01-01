"""The training plan: sessions planned ahead, ticked off by the Garmin workouts that match them.

Only the plan is stored. What was done is worked out each time it's read, so late, edited and deleted workouts count
from the next sync. A workout matches one session of its sport: on the same day first, then one left over in the same
Monday to Sunday week, since sessions get swapped around within a week.
"""
from datetime import date, timedelta

from sqlalchemy import delete, func, select, update

from . import fitness, garmin
from .diary import ConflictError
from .equipment import SPORTS
from .models import PlannedSession, utcnow
from .schemas import PlannedSessionInput
from .training_view import day_month, session_row

KINDS = {**{key: sport["kinds"] for key, sport in SPORTS.items()}, "strength": {"strength"}}
ICONS = {"strength": "weights", "race": "flag", "rest": "moon"}
ENOUGH = .5  # a workout shorter than this share of the planned time is only part of the session
STATUS = {"done": "Done", "partly_done": "Partly done", "skipped": "Skipped", "not_recorded": "Not recorded", "to_do": "To do"}


def monday(d):
    return d - timedelta(days=d.weekday())


def _fits(activity, session):
    if session.sport == "race":  # the race's own entry, or its legs when the watch recorded them one by one
        return fitness.is_parent(activity) or any(fitness.sport(activity.get("type")) in s["kinds"] for s in SPORTS.values())
    return not fitness.is_parent(activity) and fitness.sport(activity.get("type")) in KINDS.get(session.sport, ())


def match(sessions, activities):
    """{session id: workout}, each workout used once."""
    length = lambda a: a.get("duration_minutes") or 0
    found, used = {}, set()

    def take(session, options, key):
        options = [a for a in options if a["id"] not in used and _fits(a, session)]
        if options:
            found[session.id] = best = min(options, key=key)
            used.add(best["id"])

    open_ = [s for s in sessions if s.mark != "skipped"]
    for s in (s for s in open_ if s.sport == "race"):
        today = [a for a in activities if a["date"] == s.day.isoformat()]
        take(s, today, lambda a: (not fitness.is_parent(a), -length(a)))
        if s.id in found:  # the legs are part of the race, not sessions of their own
            used.update(a["id"] for a in today if _fits(a, s))
    rest = [s for s in open_ if s.sport != "race"]
    for s in rest:
        take(s, [a for a in activities if a["date"] == s.day.isoformat()], lambda a: abs(length(a) - (s.minutes or 0)))
    for s in rest:
        if s.id not in found and s.mark != "done":
            # A short ride to the shops on another day isn't this week's ride, so only a proper go at it counts.
            take(s, [a for a in activities if monday(date.fromisoformat(a["date"])) == monday(s.day)
                     and length(a) >= (s.minutes or 0) * ENOUGH],
                 lambda a: (abs((date.fromisoformat(a["date"]) - s.day).days), a["date"]))
    return found


def _status(s, workout, today):
    if s.sport == "rest":
        return None
    if s.mark:
        return s.mark
    if workout:
        short = s.sport != "race" and s.minutes and (workout.get("duration_minutes") or 0) < s.minutes * ENOUGH
        return "partly_done" if short else "done"
    return "not_recorded" if s.day < today else "to_do" if s.day == today else "planned"


def listed(session, today, start=None, end=None):
    """The plan's sessions between two dates (or all of it), in order, each with its status and the workout that matched."""
    query = select(PlannedSession).order_by(PlannedSession.day, PlannedSession.id)
    if start:
        query = query.where(PlannedSession.day >= monday(start))
    if end:  # whole weeks, because matching looks across the week
        query = query.where(PlannedSession.day <= monday(end) + timedelta(days=6))
    rows = session.scalars(query).all()
    if not rows:
        return []
    activities = garmin.activities_between(session, monday(rows[0].day), min(today, monday(rows[-1].day) + timedelta(days=6)))
    found = match(rows, activities)
    out = []
    for s in rows:
        if (start and s.day < start) or (end and s.day > end):
            continue
        a = found.get(s.id)
        out.append({"id": s.id, "day": s.day.isoformat(), "sport": s.sport, "title": s.title, "minutes": s.minutes, "target": s.target,
                    "detail": s.detail, "test": s.test, "mark": s.mark, "status": _status(s, a, today), "version": s.version,
                    "workout": {k: a[k] for k in ("id", "date", "name", "type", "duration_minutes", "distance_km", "pace", "avg_hr", "max_hr")
                                if k in a} if a else None})
    return out


def _name(data):
    return f"“{data.title}” on {data.day}"


def save(session, items: list[PlannedSessionInput]):
    """Add and change sessions, all of them or none."""
    saved = []
    try:
        for data in items:
            values = {**data.changes(), "updated_at": utcnow()}
            if data.id is None:
                if session.scalar(select(PlannedSession.id).where(PlannedSession.day == data.day, PlannedSession.sport == data.sport,
                                                                  PlannedSession.title == data.title)):
                    raise ConflictError(f"{_name(data)} is already in the plan. Nothing was saved.")
                row = PlannedSession(version=1, **values)
                session.add(row)
                session.flush()
                saved.append(row.id)
                continue
            result = session.execute(update(PlannedSession).where(PlannedSession.id == data.id, PlannedSession.version == data.expected_version)
                                     .values(**values, version=data.expected_version + 1))
            if result.rowcount != 1:
                raise ConflictError(f"Session {data.id} changed or was removed since it was read. Nothing was saved; read the plan again.")
            saved.append(data.id)
    except ConflictError:
        session.rollback()
        raise
    session.commit()
    rows = session.scalars(select(PlannedSession).where(PlannedSession.id.in_(saved)).order_by(PlannedSession.day, PlannedSession.id)
                           .execution_options(populate_existing=True))
    return [{"id": r.id, "day": r.day.isoformat(), "sport": r.sport, "title": r.title, "version": r.version} for r in rows]


def load_file(session, sessions):
    """Add a whole plan from a file, but never on top of one already there."""
    days = [s.day for s in sessions]
    if session.scalar(select(func.count()).select_from(PlannedSession).where(PlannedSession.day >= min(days), PlannedSession.day <= max(days))):
        raise ConflictError("There’s already a plan for those dates. Ask Claude to change it, or remove it first.")
    return save(session, sessions)


def remove_all(session):
    session.execute(delete(PlannedSession))
    session.commit()


def span(session):
    """The plan's first and last day and how many sessions it has, or None."""
    first, last, count = session.execute(select(func.min(PlannedSession.day), func.max(PlannedSession.day), func.count())
                                         .where(PlannedSession.sport != "rest")).one()
    return {"first": first, "last": last, "count": count} if count else None


# ---- pages ------------------------------------------------------------------------------

def _hours(minutes):
    h, m = divmod(minutes, 60)
    return f"{h}h {m:02d}m" if h and m else f"{h}h" if h else f"{m} min"


def _week_label(start):
    end = start + timedelta(days=6)
    return f"{start.day if start.month == end.month else day_month(start)} to {day_month(end)}"


def row(s, today):
    """One planned session in words, with what the watch recorded beside it."""
    day, actual = date.fromisoformat(s["day"]), None
    if s["workout"]:
        a = s["workout"]
        did = session_row(a, None, today)["sub"] or a.get("name") or "Recorded"
        when = date.fromisoformat(a["date"])
        actual = did + (f", on {when:%A}" if when != day else "")
    return {"id": s["id"], "icon": ICONS.get(s["sport"], s["sport"]), "rest": s["sport"] == "rest", "title": s["title"],
            "day": f"{day:%a} {day_month(day)}", "tag": "Race" if s["sport"] == "race" else "Test" if s["test"] else None,
            "planned": " · ".join(x for x in (_hours(s["minutes"]) if s["minutes"] else None, s["target"]) if x),
            "detail": s["detail"], "status": s["status"], "label": STATUS.get(s["status"]), "actual": actual,
            "link": s["workout"]["id"] if s["workout"] else None}


def view(sessions, today):
    """The Training page's plan: the week to look at now, the ones ahead and the ones behind. None without a plan."""
    if not sessions:
        return None
    first = monday(date.fromisoformat(sessions[0]["day"]))
    last = monday(date.fromisoformat(sessions[-1]["day"]))
    weeks = []
    for n in range((last - first).days // 7 + 1):
        start = first + timedelta(days=7 * n)
        mine = [s for s in sessions if start.isoformat() <= s["day"] <= (start + timedelta(days=6)).isoformat()]
        real = [s for s in mine if s["sport"] != "rest"]
        rows = [row(s, today) for s in mine]
        weeks.append({"n": n + 1, "start": start, "label": _week_label(start), "rows": rows,
                      "hours": _hours(sum(s["minutes"] or 0 for s in real)) if any(s["minutes"] for s in real) else None,
                      "done": sum(s["status"] in ("done", "partly_done") for s in real), "count": len(real),
                      "tags": [t for t in ("Race", "Test") if any(r["tag"] == t for r in rows)]})
    now = monday(today)
    current = next((w for w in weeks if w["start"] == now), None) or (weeks[0] if now < first else None)
    return {"current": current, "started": now >= first, "total": len(weeks), "starts": f"{first:%A} {first.day} {first:%B}",
            "ahead": [w for w in weeks if w["start"] > now and w is not current], "past": [w for w in weeks if w["start"] < now]}
