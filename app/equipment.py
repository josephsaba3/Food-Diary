"""Swim, bike and run equipment: when each item was last bought, serviced or replaced, and the distance on it since.

Only what the owner enters is stored. The distance is worked out when it's read: a reading the owner gave plus the
workouts after it, or, without a reading, every workout from the item's date on."""
from datetime import date

from sqlalchemy import delete, select, update

from . import fitness, garmin
from .diary import ConflictError
from .models import Equipment, utcnow
from .schemas import EquipmentInput

SPORTS = {"swim": {"label": "Swim", "one": "swim", "many": "swims", "kinds": {"pool_swim", "open_water"}},
          "bike": {"label": "Bike", "one": "ride", "many": "rides", "kinds": {"ride", "road_ride", "indoor_ride"}},
          "run": {"label": "Run", "one": "run", "many": "runs", "kinds": {"run", "treadmill"}}}


def _start(activity):
    return activity.get("start") or f"{activity['date']}T00:00"


def _since(item):
    """The local moment workouts count from, or None when there's nothing to count from."""
    return item.km_at or (f"{item.day}T00:00" if item.day else None)


def _item(item, activities):
    since = _since(item)
    done = [a for a in activities if fitness.sport(a.get("type")) in SPORTS[item.sport]["kinds"] and _start(a) >= since] \
        if since and item.count_workouts else []
    counted = item.km is not None or (since is not None and item.count_workouts)
    return {"id": item.id, "sport": item.sport, "name": item.name, "event": item.event,
            "day": item.day.isoformat() if item.day else None,
            "total_km": round((item.km or 0) + sum(a.get("distance_km") or 0 for a in done), 1) if counted else None,
            "reading_km": item.km, "reading_at": item.km_at, "count_workouts": item.count_workouts,
            "workouts_since": len(done), "note": item.note, "version": item.version}


def listed(session, today):
    """Every item, by sport then in the order added, with the distance on it now."""
    items = session.scalars(select(Equipment).order_by(Equipment.id)).all()
    starts = [since for i in items if i.count_workouts and (since := _since(i))]
    activities = garmin.activities_between(session, date.fromisoformat(min(starts)[:10]), today) if starts else []
    return [_item(i, activities) for sport in SPORTS for i in items if i.sport == sport]


def save(session, data: EquipmentInput, now, item_id=None):
    """Add an item, or replace one. `now` is the local time. On an edit, leaving out km keeps the reading; null clears it."""
    if data.day and data.day > now.date():
        raise ValueError("Choose today or an earlier day.")
    values = {**data.model_dump(exclude={"expected_version", "km"}), "updated_at": utcnow()}
    if item_id is None or "km" in data.model_fields_set:
        values |= {"km": data.km, "km_at": now.strftime("%Y-%m-%dT%H:%M") if data.km is not None else None}
    if item_id is None:
        if data.expected_version:
            raise ValueError("A new item has expected_version 0. To change one, give its id.")
        item = Equipment(version=1, **values)
        session.add(item)
        session.flush()
        item_id = item.id
    else:
        result = session.execute(update(Equipment).where(Equipment.id == item_id, Equipment.version == data.expected_version)
                                 .values(**values, version=data.expected_version + 1))
        if result.rowcount != 1:
            session.rollback()
            raise ConflictError("This item changed or was removed elsewhere. Reload the page before saving.")
    session.commit()
    return next(i for i in listed(session, now.date()) if i["id"] == item_id)


def remove(session, item_id, version):
    result = session.execute(delete(Equipment).where(Equipment.id == item_id, Equipment.version == version))
    if result.rowcount != 1:
        session.rollback()
        raise ConflictError("This item changed or was already removed. Reload the page.")
    session.commit()


def _day(value):
    d = date.fromisoformat(value)
    return f"{d.day} {d:%b %Y}"


def view(items):
    """The Training page's Equipment card: each sport with its items in words."""
    groups = []
    for key, sport in SPORTS.items():
        rows = []
        for i in (i for i in items if i["sport"] == key):
            said = [f"{i['event'].capitalize()} {_day(i['day'])}"] if i["day"] else []
            if i["total_km"] is not None and i["count_workouts"]:
                n = i["workouts_since"]
                said.append(f"{n} {sport['one'] if n == 1 else sport['many']} since" + (f" {_day(i['reading_at'][:10])}" if i["reading_at"] else ""))
            rows.append({"item": i, "name": i["name"], "sub": " · ".join(said), "note": i["note"],
                         "km": f"{i['total_km']:,.1f}".removesuffix(".0") if i["total_km"] is not None else None})
        groups.append({"key": key, "label": sport["label"], "rows": rows})
    return groups
