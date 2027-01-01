"""View models for Training (/training) and one workout's page (/training/{id}).

Fitness, fatigue and form come from fitness.py; the readings along a workout from garmin.summarize_detail(). Everything
said in words here is worked out from measurements, so a sentence never claims more than its numbers do.
"""
import math
from bisect import bisect_left, bisect_right
from datetime import date, timedelta

from . import fitness
from .health_view import (_distance_name, _hm, _label, _load_scale, _minutes, _signed, clock, lap_tables, one_place, pct, short,
                          workout_card)

SPANS = {42: "6 weeks", 91: "3 months"}
BUILD_DAYS = 140        # how far before race day the two builds are compared
SESSIONS_SHOWN = 8
REGULAR_DAYS = 12       # training days in the last six weeks before form is worth reading
SPEED_STEPS = 5         # colours along a route, slowest to fastest (.v1 to .v5)
LEAST_SPREAD = .1       # the least those colours span, as a share of the usual speed
EFFORTS = ((.85, "hard"), (.75, "steady"), (0, "easy"))  # average heart rate as a share of the estimated maximum


def day_month(d):
    return f"{d.day} {d:%b}"


def icon_for(kind):
    sport = fitness.sport(kind)
    if "swim" in sport or sport == "open_water":
        return "swim"
    if "ride" in sport:
        return "bike"
    return {"run": "run", "treadmill": "run", "strength": "weights", "walk": "run", "hike": "run"}.get(sport, "pulse")


def noun_for(kind):
    return {"swim": "swim", "bike": "ride", "run": "run"}.get(icon_for(kind), "session") if fitness.sport(kind) not in ("walk", "hike") else "walk"


def _path(points):
    return " ".join(f"{'L' if i else 'M'}{x:.1f} {y:.1f}" for i, (x, y) in enumerate(points))


def _grid(values, lo, hi, text=None):
    return [{"bottom": pct(v, lo, hi), "label": text(v) if text else f"{v:g}".replace("-", "−")} for v in values]


# ---- Training ------------------------------------------------------------------------

def _headline(last, week_ago):
    change = last["fitness"] - week_ago
    if change >= 5:
        return "Fitness is climbing fast."
    if change >= 0.5:
        return "Fitness has started to climb." if last["fitness"] < 10 else "Fitness is climbing."
    if change <= -0.5:
        return "Fitness is easing off."
    return "Fitness is holding steady."


def _lede(scores, today):
    """The latest big session, then how to read form right now."""
    said = []
    recent = [(s["day"], w) for s in scores[-7:] for w in s["workouts"] if w["load"] >= 1]
    if recent:
        day, top = max(recent, key=lambda x: x[1]["load"])
        bigger = [s["day"] for s in scores if s["day"] < day and any(w["load"] >= top["load"] for w in s["workouts"])]
        since = bigger[-1] if bigger else None
        if since is None or (day - since).days >= 21:
            whose = "Today’s" if day == today else "Yesterday’s" if day == today - timedelta(days=1) else f"{day:%A}’s"
            said.append(f"{whose} {noun_for(top['type'])} was the biggest session since "
                        + (f"scoring began on {fitness.START.day} {fitness.START:%B}." if since is None else f"{since.day} {since:%B}."))
    trained = sum(1 for s in scores[-fitness.FITNESS_DAYS:] if s["load"] > 0)
    form = scores[-1]["form"]
    if trained < REGULAR_DAYS:
        said.append("Form means little until you have about six weeks of regular training, so go by how you feel for now.")
    elif form <= -20:
        said.append(f"Form is {one_place(form)}: you’re carrying a lot more fatigue than fitness.")
    elif form >= 5:
        said.append(f"Form is {one_place(form)}: fatigue has dropped below your fitness.")
    else:
        said.append(f"Form is {one_place(form)}, a normal range while training.")
    return " ".join(said)


def _trend(scores, span):
    """The interactive chart: fitness over fatigue, form, and each day's load, for the last `span` days scored."""
    shown = scores[-span:]
    n = len(shown)
    x = lambda i: (i + 0.5) / n * 1000
    top, lines = _load_scale(max(max(s["fitness"], s["fatigue"]) for s in shown))
    load_top, load_lines = _load_scale(max(s["load"] for s in shown))
    forms = [s["form"] for s in shown]
    reach, _ = _load_scale(max(abs(min(forms)), abs(max(forms)), 1))
    form_lo, form_hi = (-reach if min(forms) < 0 else 0), (reach if max(forms) > 0 else 0)
    if form_lo == form_hi:
        form_lo, form_hi = -1, 1
    line = lambda key, lo, hi: _path([(x(i), 100 - pct(s[key], lo, hi)) for i, s in enumerate(shown)])
    fit = line("fitness", 0, top)
    picks = sorted({0, round((n - 1) / 4), round((n - 1) / 2), round(3 * (n - 1) / 4), n - 1})
    return {
        "n": n, "fitness": fit, "area": f"{fit} L{x(n - 1):.1f} 100 L{x(0):.1f} 100 Z", "fatigue": line("fatigue", 0, top),
        "form": line("form", form_lo, form_hi), "zero": pct(0, form_lo, form_hi),
        "lines": _grid(lines[-1:] if len(lines) < 3 else lines[1::2], 0, top),
        "form_lines": _grid([v for v in (form_lo, 0, form_hi) if v in (0, form_lo) or form_lo == 0], form_lo, form_hi),
        "load_lines": _grid(load_lines[-1:], 0, load_top),
        "bars": [{"left": i / n * 100, "width": 100 / n, "height": max(2, pct(s["load"], 0, load_top))} for i, s in enumerate(shown) if s["load"] > 0],
        "axis": [{"left": 0 if i == 0 else 100 if i == n - 1 else (i + 0.5) / n * 100, "text": day_month(shown[i]["day"]),
                  "align": "start" if i == 0 else "end" if i == n - 1 else "center", "minor": i in picks[1:-1:2]} for i in picks],
        "points": [f"{short(s['day'])}: fitness {one_place(s['fitness'])}, fatigue {one_place(s['fatigue'])}, form {one_place(s['form'])}"
                   + (f", load {one_place(s['load'])}" if s["load"] else "") for s in shown]}


def _build(scores, races, past, end):
    """This build's fitness against a past one, both by days before race day."""
    ahead = [r for r in races if r["date"] > end]
    goal = next((r for r in ahead if r.get("goal")), ahead[-1] if ahead else None)
    if not goal or not past:
        return None
    out = (goal["date"] - end).days
    old = [(d, f) for d, f in past["points"] if d <= BUILD_DAYS]
    now = [((goal["date"] - s["day"]).days, s["fitness"]) for s in scores]
    now = [(d, f) for d, f in now if d <= BUILD_DAYS]
    if len(old) < 2:
        return None
    top, lines = _load_scale(max(f for _, f in old + now))
    x = lambda d: (BUILD_DAYS - d) / BUILD_DAYS * 1000
    then = None
    if old[-1][0] <= out <= old[0][0]:  # between two of the past build's points
        after = next(i for i, (d, _) in enumerate(old) if d <= out)
        (d0, f0), (d1, f1) = old[max(0, after - 1)], old[after]
        then = f1 if d0 == d1 else f0 + (f1 - f0) * (d0 - out) / (d0 - d1)
    return {
        "name": past["name"], "goal": goal, "out": out, "past_date": past["date"], "then": f"{then:.0f}" if then is not None else None,
        "now": one_place(scores[-1]["fitness"]),
        "past": _path([(x(d), 100 - pct(f, 0, top)) for d, f in old]),
        "path": _path([(x(d), 100 - pct(f, 0, top)) for d, f in now]) if len(now) > 1 else "",
        "dot": {"left": x(out) / 10, "bottom": pct(scores[-1]["fitness"], 0, top)} if out <= BUILD_DAYS else None,
        "lines": _grid(lines[1::2] if len(lines) > 2 else lines, 0, top),
        "marks": [{"left": x((goal["date"] - r["date"]).days) / 10, "name": r["name"], "date": day_month(r["date"])}
                  for r in ahead if r is not goal and 6 <= (goal["date"] - r["date"]).days <= BUILD_DAYS],
        "axis": [{"left": (BUILD_DAYS - d) / BUILD_DAYS * 100, "text": "20 weeks out" if d == BUILD_DAYS else "Race" if not d else str(d // 7),
                  "align": "start" if d == BUILD_DAYS else "end" if not d else "center"} for d in (140, 84, 28, 0)]}


def session_row(a, load, today):
    d = date.fromisoformat(a["date"])
    when = "Today" if d == today else "Yesterday" if d == today - timedelta(days=1) else short(d) + (f" {d.year}" if d.year != today.year and (today - d).days > 300 else "")
    minutes = f"{round(a['duration_minutes'])} min" if a.get("duration_minutes") else None
    distance = None
    if a.get("distance_km"):
        distance = f"{round(a['distance_km'] * 1000):,} m" if icon_for(a.get("type")) == "swim" else f"{a['distance_km']:g} km"
    return {"id": a["id"], "icon": icon_for(a.get("type")), "name": a.get("name") or _label(a.get("type")) or "Workout", "when": when,
            "sub": ", ".join(x for x in (distance, minutes, f"{a['avg_hr']} bpm" if a.get("avg_hr") else None) if x),
            "load": f"{load:.0f}" if load is not None else None}


def training(scores, activities, end, today, span=42, races=(), past=None, unsynced=0):
    """The Training page as it stood at the end of `end`. None before the score starts."""
    if not scores:
        return None
    last = scores[-1]
    before = lambda days, key="fitness": (scores[-1 - days][key] if len(scores) > days else getattr(fitness, f"START_{key.upper()}"))
    loads = {w["id"]: w["load"] for s in scores for w in s["workouts"]}
    parents = {a.get("parent_id") for a in activities}
    listed = [a for a in activities if not (fitness.is_parent(a) and a["id"] in parents)]
    listed.sort(key=lambda a: a.get("start") or a["date"], reverse=True)
    sessions = [session_row(a, loads.get(a["id"]), today) for a in listed]
    weeks = []
    for i in range(4):
        days = scores[max(0, len(scores) - 7 * (i + 1)):len(scores) - 7 * i]
        if days:
            weeks.append({"label": f"{day_month(days[0]['day'])} to {day_month(days[-1]['day'])}", "load": sum(s["load"] for s in days)})
    most = max([w["load"] for w in weeks] + [1])
    notes = []
    missing = [name for s in scores for name in s["missing_legs"]]
    if missing:
        notes.append(f"Not counted, because Garmin hasn’t shared the separate legs: {', '.join(missing)}.")
    if unsynced:
        notes.append(f"{unsynced} {'day' if unsynced == 1 else 'days'} since {short(fitness.START)} "
                     f"{'hasn’t' if unsynced == 1 else 'haven’t'} been synced, so any workouts then aren’t counted.")
    rested = last["fitness"] - last["fatigue"]  # what form becomes the day after
    return {
        "eyebrow": f"{end:%A} {end.day} {end:%B}", "headline": _headline(last, before(7)), "lede": _lede(scores, today),
        "when": "So far today" if end == today else f"At the end of {short(end)}",
        "tiles": [{"label": "Fitness", "value": one_place(last["fitness"]), "sub": f"{_signed(last['fitness'] - before(7))} in 7 days", "tone": "g"},
                  {"label": "Fatigue", "value": one_place(last["fatigue"]), "sub": f"{one_place(before(1, 'fatigue'))} the day before", "tone": "b"},
                  {"label": "Form", "value": one_place(last["form"]), "sub": f"{one_place(rested)} {'tomorrow' if end == today else 'the day after'}", "tone": "a"}],
        "races": [{**r, "days": (r["date"] - end).days, "label": f"{r['date'].day} {r['date']:%B}"} for r in races if r["date"] >= end][:3],
        "span": span, "trend": _trend(scores, span), "build": _build(scores, races, past, end),
        "changes": [{"label": f"{n} days", "from": one_place(before(n)), "change": _signed(last["fitness"] - before(n))} for n in (7, 28, 90) if len(scores) > n],
        "weeks": [{**w, "text": f"{w['load']:.0f}", "width": w["load"] / most * 100} for w in weeks],
        "sessions": sessions[:SESSIONS_SHOWN], "earlier": sessions[SESSIONS_SHOWN:], "notes": notes,
        "since": f"{fitness.START.day} {fitness.START:%B %Y}", "resting": fitness.RESTING_HR, "threshold": fitness.THRESHOLD_HR, "maximum": fitness.MAX_HR}


# ---- one workout ----------------------------------------------------------------------

def _even(a):
    """How even the full-length laps were: (their count, spread and drift as shares of the average pace, the usual length)."""
    laps = [l for l in a.get("laps") or [] if not l.get("rest") and l.get("distance_m") and l.get("seconds")]
    if len(laps) < 2:
        return None
    usual = sorted(l["distance_m"] for l in laps)[len(laps) // 2]
    full = [l["seconds"] / l["distance_m"] * usual for l in laps if abs(l["distance_m"] - usual) <= usual * .05]
    if len(full) < 2:
        return None
    mean = sum(full) / len(full)
    half = len(full) // 2
    drift = (sum(full[-half:]) - sum(full[:half])) / half / mean
    return {"n": len(full), "usual": usual, "spread": (max(full) - min(full)) / mean, "drift": drift, "fast": min(full), "slow": max(full)}


def _count(n):
    words = ("no", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten")
    return words[n] if n < len(words) else str(n)


def summary_words(a):
    """A headline and a sentence about the effort and the pacing, from the heart rate and the laps."""
    noun = noun_for(a.get("type"))
    share = a["avg_hr"] / fitness.MAX_HR if a.get("avg_hr") else None
    effort = next(word for low, word in EFFORTS if share >= low) if share else None
    even = _even(a)
    pacing = None
    if even:
        pacing = ("held evenly" if even["spread"] <= .04 else "getting faster" if even["drift"] <= -.03 else
                  "slowing as it went" if even["drift"] >= .03 else "with an uneven pace")
    article = "An" if effort == "easy" else "A"
    if effort:
        headline = f"{article} {effort} {noun}" + (f", {pacing}." if pacing else ".")
    else:
        headline = f"{noun.capitalize()}, {pacing}." if pacing else f"{_hm(round(a['duration_minutes']))} {noun}." if a.get("duration_minutes") else f"{noun.capitalize()}."
    said = []
    if even:
        length = _distance_name(round(even["usual"])) if even["usual"] < 1000 else f"{even['usual'] / 1000:.1f}".rstrip("0").rstrip(".") + " km"
        said.append(f"Your {_count(even['n'])} {length} splits ran from {clock(even['fast'])} to {clock(even['slow'])}."
                    if round(even["fast"]) != round(even["slow"]) else f"Your {even['n']} {length} splits all took {clock(even['fast'])}.")
    if share:
        said.append(f"Heart rate averaged {a['avg_hr']} bpm, {round(share * 100)}% of your estimated {fitness.MAX_HR} maximum.")
    return headline, " ".join(said)


def effect(scores, a):
    """What the workout did to fitness, fatigue and form: that day's numbers before and after."""
    i = next((i for i, s in enumerate(scores) if s["day"].isoformat() == a["date"]), None)
    if i is None:
        return None
    s = scores[i]
    was = scores[i - 1] if i else {"fitness": fitness.START_FITNESS, "fatigue": fitness.START_FATIGUE}
    mine = next((w["load"] for w in s["workouts"] if w["id"] == a["id"]), None)
    if mine is None:
        return None
    arrow = lambda x, y: f"{one_place(x)} → {one_place(y)}"
    return {"load": f"{mine:.0f}", "shared": len(s["workouts"]) - 1, "tiles": [
        {"label": "Load", "value": one_place(mine), "sub": f"An hour at {fitness.THRESHOLD_HR} bpm is 100", "tone": ""},
        {"label": "Fitness", "value": arrow(was["fitness"], s["fitness"]), "sub": _signed(s["fitness"] - was["fitness"]), "tone": "g"},
        {"label": "Fatigue", "value": arrow(was["fatigue"], s["fatigue"]), "sub": _signed(s["fatigue"] - was["fatigue"]), "tone": "b"},
        {"label": "Form", "value": arrow(s["form"], s["fitness"] - s["fatigue"]), "sub": "That day to the next", "tone": "a"}]}


def _nice(lo, hi, steps=(1, 2, 5, 10, 20, 25, 50, 100, 200, 500, 1000)):
    """A round axis around lo-hi with two to four gridlines inside it."""
    step = next((s for s in steps if (hi - lo) / s <= 4), steps[-1])
    lo, hi = math.floor(lo / step) * step, math.ceil(hi / step) * step
    hi = hi if hi > lo else lo + step
    return lo, hi, [v for v in range(int(lo + step), int(hi), int(step))] or [hi]


def _pace(kmh, per=1000):
    return clock(per / (kmh / 3.6)) if kmh else "–"


def trace_view(detail, a):
    """Lanes of readings along the workout, on one time axis, and a line of text for each step for the readout."""
    trace = (detail or {}).get("trace") or {}
    if not trace.get("t") or trace["t"][-1] <= 0:
        return None
    kind, t = icon_for(a.get("type")), trace["t"]
    length = t[-1]
    x = lambda i: t[i] / length * 1000

    def lane(key, title, unit, value, lo=None, hi=None, text=None, area=False):
        values = trace.get(key)
        known = [v for v in values or [] if v is not None]
        if len(known) < 2:
            return None
        low, high, lines = _nice(min(known) if lo is None else lo, max(known) if hi is None else hi)
        runs, run, last = [], [], None
        for i, v in enumerate(values):
            if v is None:
                continue
            if last is not None and i - last > 6:  # a gap in the readings stays a gap
                runs.append(run)
                run = []
            run.append((x(i), 100 - pct(v, low, high)))
            last = i
        runs.append(run)
        runs = [r for r in runs if len(r) > 1]
        path = " ".join(_path(r) for r in runs)
        return {"key": key, "title": title, "value": value, "unit": unit, "path": path, "lo": low, "hi": high, "lines": _grid(lines, low, high, text),
                "area": " ".join(f"{_path(r)} L{r[-1][0]:.1f} 100 L{r[0][0]:.1f} 100 Z" for r in runs) if area else None}

    lanes = []
    zones = zone_view(detail)
    hr = lane("hr", "Heart rate", "bpm", " · ".join(x for x in (f"{a['avg_hr']} avg" if a.get("avg_hr") else None, f"{a['max_hr']} max" if a.get("max_hr") else None) if x))
    if hr:
        hr["zones"] = [{"bottom": pct(max(z["low"], hr["lo"]), hr["lo"], hr["hi"]), "zone": z["zone"], "text": f"Z{z['zone']} {z['low']}+",
                        "height": pct(min(z["high"] or hr["hi"], hr["hi"]), hr["lo"], hr["hi"]) - pct(max(z["low"], hr["lo"]), hr["lo"], hr["hi"])}
                       for z in zones["rows"] if z["low"] < hr["hi"] and (z["high"] or 999) > hr["lo"]] if zones else []
        lanes.append(hr)
    if kind == "run":
        lanes.append(lane("speed", "Pace", "/km", f"{a['pace']} avg" if a.get("pace") else "", 0, None, _pace))
    elif kind != "swim":
        lanes.append(lane("speed", "Speed", "km/h", " · ".join(x for x in (f"{a['avg_speed_kmh']:g} avg" if a.get("avg_speed_kmh") else None,
                                                                         f"{a['max_speed_kmh']:g} max km/h" if a.get("max_speed_kmh") else None) if x), 0))
    if kind != "swim":
        lanes.append(lane("elevation", "Elevation", "m", f"{round(a['elevation_gain_m'])} m climbed" if a.get("elevation_gain_m") else "", area=True))
    lanes.append(lane("power", "Power", "W", f"{a['avg_power']} W avg" if a.get("avg_power") else "", 0))
    lanes.append(lane("cadence", "Cadence", "", f"{a['bike_cadence']} rpm avg" if a.get("bike_cadence") else f"{a['avg_cadence']} steps/min avg" if a.get("avg_cadence") else "", 0))
    lanes = [l for l in lanes if l and l["path"]]
    if not lanes:
        return None
    shown = {l["key"] for l in lanes}
    read = []
    for i, at in enumerate(t):
        get = lambda key: trace[key][i] if key in shown and trace.get(key) else None
        parts = [clock(at)]
        if trace.get("d") and trace["d"][i]:
            parts.append(f"{trace['d'][i]:,.0f} m" if kind == "swim" else f"{trace['d'][i] / 1000:.1f} km")
        if get("hr"):
            parts.append(f"{get('hr'):.0f} bpm")
        if get("speed") is not None:
            parts.append(f"{_pace(get('speed'))} /km" if kind == "run" else f"{get('speed'):.1f} km/h")
        if get("elevation") is not None:
            parts.append(f"{get('elevation'):.0f} m high")
        if get("power") is not None:
            parts.append(f"{get('power'):.0f} W")
        if get("cadence"):
            parts.append(f"cadence {get('cadence'):.0f}")
        read.append(" · ".join(parts))
    step = next(s for s in (300, 600, 900, 1800, 3600, 7200) if length / s <= 7 or s == 7200)
    axis = [{"left": 0, "text": "Start", "align": "start"}] + [{"left": s / length * 100, "text": clock(s), "align": "center"}
            for s in range(step, int(length), step) if 8 < s / length * 100 < 86] + [{"left": 100, "text": clock(length), "align": "end"}]
    return {"lanes": lanes, "times": t, "read": read, "axis": axis}


def zone_view(detail):
    zones = (detail or {}).get("zones") or []
    total = sum(z["seconds"] for z in zones)
    if not total:
        return None
    rows = []
    for i, z in enumerate(zones):
        high = zones[i + 1]["low"] if i + 1 < len(zones) else None
        share = z["seconds"] / total * 100
        rows.append({**z, "high": high, "range": f"{z['low']}–{high - 1}" if high else f"{z['low']}+", "time": clock(z["seconds"]),
                     "width": share, "share": f"{share:.0f}%" if share >= 1 or not share else "<1%"})
    return {"rows": rows, "estimated": bool(detail.get("zones_estimated"))}


def _speeds(trace):
    """Distances along the workout (metres, rising) and the speed (km/h) at each. Without speed readings, which Garmin
    can leave out of a swim, it's the distance covered in the half minute or so around each step."""
    t, d, speed = trace.get("t") or [], trace.get("d") or [], trace.get("speed")
    at = [i for i in range(len(d)) if d[i] is not None and (not speed or speed[i] is not None)]
    found, lo, hi = [], 0, 0
    for i in at:
        if speed:
            v = speed[i]
        else:
            while t[at[lo]] < t[i] - 15:
                lo += 1
            while hi < len(at) - 1 and t[at[hi]] < t[i] + 15:
                hi += 1
            gap = t[at[hi]] - t[at[lo]]
            v = max(0, d[at[hi]] - d[at[lo]]) / gap * 3.6 if gap else 0
        if not found or d[i] >= found[-1][0]:
            found.append((d[i], v))
    return [x for x, _ in found], [v for _, v in found]


def _speed_steps(speeds):
    """The speeds where one colour ends and the next begins: even steps over the middle 90% of the route, so a stop or a
    GPS jump doesn't flatten the rest. An even effort keeps to the middle colours rather than showing tiny changes as big ones."""
    ranked = sorted(speeds)
    lo, hi = ranked[round((len(ranked) - 1) * .05)], ranked[round((len(ranked) - 1) * .95)]
    middle, reach = (lo + hi) / 2, max(hi - lo, (lo + hi) / 2 * LEAST_SPREAD) / 2
    return [middle - reach + 2 * reach * n / SPEED_STEPS for n in range(1, SPEED_STEPS)]


def route_view(detail, kind=None, size=100):
    """The route as an SVG path, north up, with the start and finish, and coloured by speed when there are readings for it.
    No map behind it: tiles would tell a map service where."""
    points = (detail or {}).get("route") or []
    if len(points) < 2:
        return None
    lats, lons = [p[0] for p in points], [p[1] for p in points]
    squeeze = math.cos(math.radians(sum(lats) / len(lats)))
    flat = [((lon - min(lons)) * squeeze, max(lats) - lat) for lat, lon in points]
    scale = size / (max(max(x for x, _ in flat), max(y for _, y in flat)) or 1)
    flat = [(x * scale, y * scale) for x, y in flat]
    width, height = max(x for x, _ in flat), max(y for _, y in flat)
    return {"path": " ".join(f"{'L' if i else 'M'}{x:.2f} {y:.2f}" for i, (x, y) in enumerate(flat)), "start": flat[0], "end": flat[-1],
            "box": f"-5 -5 {max(width, 20) + 10:.1f} {max(height, 20) + 10:.1f}", "speed": _route_speed(flat, detail.get("trace") or {}, kind)}


def _route_speed(flat, trace, kind):
    """The route split by speed: one path for each step from slowest to fastest, the key, and a line of text for each point.

    The route and the readings are kept apart, so they're lined up by how far along each point is. None without readings."""
    distances, speeds = _speeds(trace)
    along = [0.0]
    for a, b in zip(flat, flat[1:]):
        along.append(along[-1] + math.dist(a, b))
    if len(distances) < 2 or distances[-1] <= 0 or not along[-1] or not any(speeds):
        return None
    along = [x / along[-1] * distances[-1] for x in along]

    def speed_at(metres):
        i = bisect_left(distances, metres)
        if i in (0, len(distances)):
            return speeds[min(i, len(distances) - 1)]
        (d0, v0), (d1, v1) = (distances[i - 1], speeds[i - 1]), (distances[i], speeds[i])
        return v0 + (v1 - v0) * (metres - d0) / (d1 - d0)

    here = [speed_at((a + b) / 2) for a, b in zip(along, along[1:])]  # each stretch between two points
    cuts = _speed_steps(here)
    paths, last = [[] for _ in range(SPEED_STEPS)], None
    for i, v in enumerate(here):
        step = bisect_right(cuts, v)
        if step != last:
            paths[step].append(f"M{flat[i][0]:.2f} {flat[i][1]:.2f}")
        paths[step].append(f"L{flat[i + 1][0]:.2f} {flat[i + 1][1]:.2f}")
        last = step
    swim = kind == "swim"
    say = (lambda v: f"{_pace(v, 100)} /100 m") if swim else (lambda v: f"{_pace(v)} /km") if kind == "run" else (lambda v: f"{v:.1f} km/h")
    far = (lambda m: f"{m:,.0f} m") if swim else (lambda m: f"{m / 1000:.1f} km")
    return {"word": "speed" if kind == "bike" else "pace", "unit": "/100 m" if swim else "/km" if kind == "run" else "km/h",
            "paths": [" ".join(p) for p in paths],
            "cuts": [{"left": (n + 1) / SPEED_STEPS * 100, "text": _pace(v, 100 if swim else 1000) if kind != "bike" else f"{v:.1f}"} for n, v in enumerate(cuts)],
            "read": [[round(x, 1), round(y, 1), f"{far(along[i])} · {say(here[min(i, len(here) - 1)])}"] for i, (x, y) in enumerate(flat)]}


def garmin_table(a, slots=()):
    """Garmin's own scores for the workout, as it gave them."""
    rows = []
    effect_label = _label(a.get("training_effect_label")).lower()
    if a.get("aerobic_training_effect") is not None:
        rows.append(("Aerobic training effect", f"{a['aerobic_training_effect']:g}" + (f", {effect_label}" if effect_label else "")))
    if a.get("anaerobic_training_effect") is not None:
        rows.append(("Anaerobic training effect", f"{a['anaerobic_training_effect']:g}"))
    if a.get("training_load"):
        rows.append(("Garmin training load", str(a["training_load"])))
    if a.get("vo2max"):
        rows.append(("VO2 max", f"{a['vo2max']:g}"))
    start = _minutes((a.get("start") or "")[11:16])
    if start is not None and a.get("duration_minutes"):
        battery = [(m, s["body_battery"]) for m, s in ((_minutes(s.get("time")), s) for s in slots) if m is not None and s.get("body_battery") is not None]
        before = [v for m, v in battery if start - 45 <= m <= start]
        after = [v for m, v in battery if start + a["duration_minutes"] - 15 <= m <= start + a["duration_minutes"] + 45]
        if before and after:
            rows.append(("Body Battery", f"{before[-1]} to {after[0]}"))
    return rows


def food_around(a, meals, previous, labels):
    """The last meal before the workout and the first after it. meals: that day's; previous: the day before's (both {slot: meal})."""
    start = _minutes((a.get("start") or "")[11:16])
    if start is None:
        return None
    finish = start + (a.get("duration_minutes") or 0)
    timed = sorted((_minutes(m["time"]), key, m) for key, m in meals.items() if m.get("time"))
    earlier = sorted((_minutes(m["time"]) - 1440, key, m) for key, m in previous.items() if m.get("time"))
    span = lambda minutes: _hm(max(0, round(minutes)))

    def row(title, found, gap):
        at, key, meal = found
        status = meal.get("symptom_status")
        return {"title": title, "slot": labels[key], "key": key, "day": "yesterday" if at < 0 else "", "time": meal["time"], "gap": gap, "food": meal["food"],
                "symptoms": meal["symptoms"] if status == "reported" else "None" if status == "none" else "Not recorded", "status": status}

    before = [x for x in earlier + timed if x[0] <= start]
    after = [x for x in timed if x[0] >= finish]
    rows = []
    if before:
        rows.append(row("Before", before[-1], f"{span(start - before[-1][0])} before the start"))
    if after:
        rows.append(row("After", after[0], f"{span(after[0][0] - finish)} after the finish"))
    untimed = [labels[key] for key, m in meals.items() if not m.get("time")]
    return {"rows": rows, "logged": bool(meals), "untimed": untimed}


def workout_page(a, detail, scores, activities, day, today, slots=(), meals=None, previous=None, labels=None):
    """Everything on one workout's page. activities: all cached ones, for the links to the sessions either side."""
    card = workout_card(a)
    listed = sorted(activities, key=lambda x: (x.get("start") or x["date"], x["id"]))
    at = next(i for i, x in enumerate(listed) if x["id"] == a["id"])
    link = lambda x: {"id": x["id"], "text": f"{x.get('name') or _label(x.get('type')) or 'Workout'}, {day_month(date.fromisoformat(x['date']))}"}
    headline, sentence = summary_words(a)
    main = [f for f in card["facts"] if f["label"] in ("Distance", "Duration", "Heart rate", "Elevation gain", "Calories")]
    rate = next((f for f in card["details"] if f["label"] == "Speed"), None)
    if rate:
        main.insert(2, rate)
        card["details"].remove(rate)
    rest = [f for f in card["facts"] if f not in main and f["label"] not in ("Training effect", "Training load", "VO2 max")] + card["details"]
    return {
        "id": a["id"], "name": card["name"], "icon": icon_for(a.get("type")), "noun": noun_for(a.get("type")),
        "when": f"{day:%A} {day.day} {day:%B}" + (f" {day.year}" if day.year != today.year else "") + (f", {card['when']}" if card["when"] else ""),
        "facts": main, "more": rest, "headline": headline, "sentence": sentence, "effect": effect(scores, a),
        "trace": trace_view(detail, a), "zones": zone_view(detail), "route": route_view(detail, icon_for(a.get("type"))), "splits": lap_tables(a),
        "garmin": garmin_table(a, slots), "food": food_around(a, meals or {}, previous or {}, labels or {}),
        "fetched": detail is not None, "stale": detail is not None and not detail["current"],
        "previous": link(listed[at - 1]) if at else None, "next": link(listed[at + 1]) if at + 1 < len(listed) else None,
        "multisport": fitness.is_parent(a), "maximum": fitness.MAX_HR}
