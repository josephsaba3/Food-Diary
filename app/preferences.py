"""The owner's own training settings: races ahead, and a past build to compare this one with. Entered in Settings, never in code."""
import json
from datetime import date

from .models import Preference, utcnow


def read(session, name, default=None):
    row = session.get(Preference, name)
    return json.loads(row.value) if row else default


def save(session, name, value):
    session.merge(Preference(name=name, value=json.dumps(value), updated_at=utcnow()))
    session.commit()


def remove(session, name):
    row = session.get(Preference, name)
    if row:
        session.delete(row)
        session.commit()


def races(session):
    """[{"name", "date" (a date), "goal"}], soonest first."""
    found = [{**r, "date": date.fromisoformat(r["date"])} for r in read(session, "races", [])]
    return sorted(found, key=lambda r: r["date"])


def past_build(session):
    """{"name", "date" (a date), "points": [[days before the race, fitness], ...] oldest first}, or None."""
    build = read(session, "past_build")
    return {**build, "date": date.fromisoformat(build["date"])} if build else None
