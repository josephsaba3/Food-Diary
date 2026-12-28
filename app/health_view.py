"""View model for the /health page: averages, chart geometry and the daily log.

Everything is computed here so the page renders fully on the server; app.js only
moves the selected day and opens the day sheet. A day counts as "worn" when it has
a resting heart rate. Averages use worn days only.
"""
import math
from datetime import date, timedelta

from . import fitness

PERIODS = (1, 7, 30, 90)
DEFAULT_PERIOD = 1
MAX_DAYS = 93
LOG_PREVIEW = 10


def short(d):
    return f"{d:%a} {d.day} {d:%b}"


def long(d):
    return f"{d:%A} {d.day} {d:%B}"


def range_label(start, end):
    if start == end:
        return f"{end.day} {end:%b %Y}"
    if start.year != end.year:
        return f"{start.day} {start:%b %Y} – {end.day} {end:%b %Y}"
    if start.month == end.month:
        return f"{start.day} – {end.day} {end:%b %Y}"
    return f"{start.day} {start:%b} – {end.day} {end:%b %Y}"


def fmt(n):
    return f"{round(n):,}" if n is not None else "–"


def pct(v, lo, hi):
    return max(0.0, min(100.0, (v - lo) / (hi - lo) * 100)) if hi > lo else 0.0


def workout_label(activities):
    if not activities:
        return None
    first = activities[0]
    name = (first.get("type") or "workout").replace("_", " ").capitalize()
    if first.get("duration_minutes"):
        name += f" · {round(first['duration_minutes'])} min"
    return name + (f" +{len(activities) - 1}" if len(activities) > 1 else "")


def _label(value):
    return str(value or "").replace("_", " ").capitalize()


def intensity(summary):
    """Garmin's intensity minutes for a day. Vigorous minutes count twice towards the weekly goal, as in Garmin Connect."""
    im = (summary or {}).get("intensity_minutes") or {}
    if im.get("moderate") is None and im.get("vigorous") is None:
        return None
    moderate, vigorous = im.get("moderate") or 0, im.get("vigorous") or 0
    return {"moderate": moderate, "vigorous": vigorous, "total": moderate + 2 * vigorous, "goal": im.get("weekly_goal")}


def workout_card(a):
    """One workout as a heading and every measurement Garmin gave for it, as short label/value rows.

    facts show on the card; details (swim strokes, ride speed, fastest splits...) and the lap tables open
    in a sheet from the card's button, so the page stays short unless they're wanted."""
    facts, details = [], []

    def add(label, value, sub=None, detail=False):
        (details if detail else facts).append({"label": label, "value": value, "sub": sub})

    kind_key = a.get("type") or ""
    swim, cycling = "swim" in kind_key, any(w in kind_key for w in ("cycling", "biking", "ride"))
    duration, moving = a.get("duration_minutes"), a.get("moving_minutes")
    if duration:
        resting = moving and abs(moving - duration) >= 1
        add("Duration", _span(duration), (f"{_span(moving)} swimming · {_span(duration - moving)} rest" if swim else
                                          f"{_span(moving)} moving") if resting else None)
    if a.get("distance_km"):
        distance = f"{round(a['distance_km'] * 1000):,} m" if swim else f"{a['distance_km']:g} km"
        add("Distance", distance, a.get("pace"))
    if a.get("lengths"):
        add("Lengths", fmt(a["lengths"]), f"{a['pool_length_m']:g} m pool" if a.get("pool_length_m") else None, True)
    if a.get("swolf"):
        add("SWOLF", str(a["swolf"]), "Average per length", True)
    if a.get("strokes") or a.get("strokes_per_length"):
        per = f"{a['strokes_per_length']:g} per length" if a.get("strokes_per_length") else None
        add("Strokes", fmt(a["strokes"]) if a.get("strokes") else per, per if a.get("strokes") else None, True)
    if a.get("avg_speed_kmh") and (cycling or not a.get("pace")):
        add("Speed", f"{a['avg_speed_kmh']:g} km/h avg", f"{a['max_speed_kmh']:g} max" if a.get("max_speed_kmh") else None, True)
    fastest = a.get("fastest") or {}
    if fastest:
        picks = sorted(fastest.items(), key=lambda kv: int(kv[0]))
        named = [f"{_distance_name(int(m))} {clock(sec)}" for m, sec in picks]
        add("Fastest " + _distance_name(int(picks[0][0])), clock(picks[0][1]), " · ".join(named[1:]) or None, True)
    if a.get("avg_hr"):
        add("Heart rate", f"{a['avg_hr']} bpm avg", f"{a['max_hr']} max" if a.get("max_hr") else None)
    if a.get("calories"):
        add("Calories", f"{fmt(a['calories'])} kcal")
    if a.get("aerobic_training_effect") is not None or a.get("anaerobic_training_effect") is not None:
        parts = [f"{a['aerobic_training_effect']:g} aerobic" if a.get("aerobic_training_effect") is not None else None,
                 f"{a['anaerobic_training_effect']:g} anaerobic" if a.get("anaerobic_training_effect") is not None else None]
        add("Training effect", parts[0] or parts[1], " · ".join(x for x in (parts[1] if parts[0] else None,
                                                                          _label(a.get("training_effect_label")) or None) if x) or None)
    if a.get("training_load"):
        add("Training load", str(a["training_load"]))
    if a.get("elevation_gain_m"):
        add("Elevation gain", f"{fmt(a['elevation_gain_m'])} m")
    if a.get("avg_cadence"):
        add("Cadence", f"{a['avg_cadence']} steps/min")
    if a.get("stride_m"):
        add("Stride", f"{a['stride_m']:g} m", "Average length", True)
    if a.get("bike_cadence"):
        add("Cadence", f"{a['bike_cadence']} rpm", None, True)
    if a.get("swim_cadence"):
        add("Stroke rate", f"{a['swim_cadence']} /min", None, True)
    if a.get("avg_power"):
        add("Power", f"{a['avg_power']} W avg")
    if a.get("normalized_power") or a.get("max_power"):
        add("Normalised power" if a.get("normalized_power") else "Max power",
            f"{a.get('normalized_power') or a['max_power']} W",
            f"{a['max_power']} W max" if a.get("normalized_power") and a.get("max_power") else None, True)
    if a.get("steps"):
        add("Steps", fmt(a["steps"]))
    if a.get("sets"):
        add("Sets", str(a["sets"]), f"{a['reps']} reps" if a.get("reps") else None)
    if a.get("vo2max"):
        add("VO2 max", f"{a['vo2max']:g}")
    start = (a.get("start") or "")[11:16]
    when = start
    if start and duration:
        hours, mins = (int(x) for x in start.split(":"))
        end = (hours * 60 + mins + round(duration)) % (24 * 60)
        when = f"{start}–{end // 60:02d}:{end % 60:02d}"
    kind = _label(a.get("type"))
    name = a.get("name") or kind or "Workout"
    splits = lap_tables(a)
    more = None
    if splits or details:
        more = ("Intervals and lengths" if swim else "Splits and details" if any(t["title"].startswith("Splits") for t in splits)
                else "Laps and details") if splits else "More details"
    return {"name": name, "kind": kind if kind and kind.lower() not in name.lower() else None, "when": when or None,
            "facts": facts, "details": details, "splits": splits, "more": more}


def clock(seconds):
    """Seconds as m:ss, or h:mm:ss from an hour."""
    seconds = round(seconds)
    hours, rest = divmod(seconds, 3600)
    return f"{hours}:{rest // 60:02d}:{rest % 60:02d}" if hours else f"{rest // 60}:{rest % 60:02d}"


def _distance_name(metres):
    names = {1609: "mile", 21098: "half marathon", 42195: "marathon"}
    return names.get(metres) or (f"{metres / 1000:g} km" if metres >= 1000 else f"{metres} m")


def _km(metres):
    return f"{metres / 1000:.2f}".rstrip("0").rstrip(".")


def merge_laps(laps, size):
    """Join consecutive laps in groups of `size` (five 1 km laps into one 5 km split), weighting heart rate by time."""
    out = []
    for i in range(0, len(laps), size):
        group = laps[i:i + size]
        seconds = sum(l.get("seconds") or 0 for l in group)
        distance = sum(l.get("distance_m") or 0 for l in group)
        timed = [(l["avg_hr"], l.get("seconds") or 0) for l in group if l.get("avg_hr")]
        weight = sum(t for _, t in timed)
        out.append({k: v for k, v in {
            "distance_m": distance, "seconds": seconds,
            "avg_hr": round(sum(h * t for h, t in timed) / weight) if weight else None,
            "max_hr": max((l["max_hr"] for l in group if l.get("max_hr")), default=None),
            "elevation_gain_m": sum(l.get("elevation_gain_m") or 0 for l in group) if any(l.get("elevation_gain_m") for l in group) else None,
            "avg_speed_kmh": round(distance / seconds * 3.6, 1) if distance and seconds else None,
            "cadence": None, "power": None}.items() if v is not None})
    return out


def lap_tables(a):
    """Tables for one workout's laps, as Garmin recorded them: a run's splits (each km by default), a ride's
    (each 5 km by default; 1 km laps on a ride of 20 km or more are joined into 5 km), a swim's intervals and lengths."""
    laps = [l for l in a.get("laps") or [] if isinstance(l, dict)]
    kind = a.get("type") or ""
    if "swim" in kind:
        return _swim_tables(laps, a.get("pool_length_m"))
    moving = [l for l in laps if not l.get("rest") and l.get("distance_m")]
    if len(moving) < 2:
        return []
    cycling = any(w in kind for w in ("cycling", "biking", "ride"))
    title = "Laps"
    usual = sorted(l["distance_m"] for l in moving)[len(moving) // 2]
    if cycling and 950 <= usual <= 1050 and sum(l["distance_m"] for l in moving) >= 20000:
        moving, title = merge_laps(moving, 5), "Splits every 5 km"
    elif 950 <= usual <= 1050:
        title = "Splits every km"
    elif 4900 <= usual <= 5100:
        title = "Splits every 5 km"
    show = {key: any(l.get(key) for l in moving) for key in ("avg_hr", "elevation_gain_m", "power", "cadence")}
    columns = ["Km", "Time", "Speed" if cycling else "Pace"] + [label for key, label in (
        ("avg_hr", "Heart rate"), ("elevation_gain_m", "Climb"), ("power", "Power"), ("cadence", "Cadence")) if show[key]]
    rows, total = [], 0
    for lap in moving:
        total += lap["distance_m"]
        seconds = lap.get("seconds")
        if cycling:
            speed = lap.get("avg_speed_kmh") or (round(lap["distance_m"] / seconds * 3.6, 1) if seconds else None)
            rate = f"{speed:g} km/h" if speed else "–"
        else:
            rate = f"{clock(seconds / (lap['distance_m'] / 1000))} /km" if seconds else "–"
        cells = [_km(total), clock(seconds) if seconds else "–", rate]
        cells += [(f"{lap['avg_hr']} bpm" if lap.get("avg_hr") else "–") if key == "avg_hr" else
                  (f"{lap['elevation_gain_m']} m" if lap.get("elevation_gain_m") else "–") if key == "elevation_gain_m" else
                  (f"{lap['power']} W" if lap.get("power") else "–") if key == "power" else
                  (f"{lap['cadence']}" if lap.get("cadence") else "–")
                  for key in ("avg_hr", "elevation_gain_m", "power", "cadence") if show[key]]
        rows.append({"cells": cells})
    return [{"title": f"{title} ({len(rows)})", "columns": columns, "rows": rows, "open": True}]


def _swim_tables(laps, pool):
    if not laps:
        return []
    tables = []
    active = [l for l in laps if not l.get("rest")]
    if len(laps) >= 2:
        stroke, swolf = any(l.get("stroke") for l in active), any(l.get("swolf") for l in active)
        rows, number = [], 0
        for lap in laps:
            seconds, distance = lap.get("seconds"), lap.get("distance_m") or 0
            if lap.get("rest"):
                rows.append({"cells": ["Rest", "", clock(seconds) if seconds else "–", ""] + [""] * (stroke + swolf), "rest": True})
                continue
            number += 1
            lengths = lap.get("lengths")
            cells = [str(number), f"{distance:g} m" + (f" · {lengths} {'length' if lengths == 1 else 'lengths'}" if lengths else ""),
                     clock(seconds) if seconds else "–",
                     f"{clock(seconds / (distance / 100))} /100 m" if seconds and distance else "–"]
            cells += [_swim_stroke(lap.get("stroke"))] if stroke else []
            cells += [str(lap["swolf"]) if lap.get("swolf") else "–"] if swolf else []
            rows.append({"cells": cells})
        tables.append({"title": f"Intervals ({len(active)})", "columns": ["", "Distance", "Time", "Pace"] +
                       (["Stroke"] if stroke else []) + (["SWOLF"] if swolf else []), "rows": rows, "open": True})
    lengths = [x for l in active for x in l.get("length_list") or []]
    if lengths:
        stroke, swolf = any(x.get("stroke") for x in lengths), any(x.get("swolf") for x in lengths)
        rows = []
        for i, x in enumerate(lengths, start=1):
            cells = [str(i), clock(x["seconds"]) if x.get("seconds") else "–", str(x["strokes"]) if x.get("strokes") else "–"]
            cells += [_swim_stroke(x.get("stroke"))] if stroke else []
            cells += [str(x["swolf"]) if x.get("swolf") else "–"] if swolf else []
            rows.append({"cells": cells})
        tables.append({"title": f"Lengths ({len(lengths)}" + (f" × {pool:g} m)" if pool else ")"),
                       "columns": ["Length", "Time", "Strokes"] + (["Stroke"] if stroke else []) + (["SWOLF"] if swolf else []),
                       "rows": rows, "open": not tables})
    return tables


def _swim_stroke(stroke):
    names = {"freestyle": "Freestyle", "backstroke": "Backstroke", "breaststroke": "Breaststroke", "butterfly": "Butterfly",
             "drill": "Drill", "mixed": "Mixed", "im": "Individual medley"}
    return names.get(stroke or "", _label(stroke) or "–")


def _span(minutes):
    minutes = round(minutes)
    return f"{minutes // 60}h {minutes % 60:02d}m" if minutes >= 60 else f"{minutes} min"


def intensity_week(summaries, day):
    """Intensity minutes from Monday to `day`, from the stored summaries of those days."""
    days = [intensity(s) for s in summaries]
    known = [d for d in days if d]
    if not known:
        return None
    monday = day - timedelta(days=day.weekday())
    goal = next((d["goal"] for d in reversed(known) if d.get("goal")), None)
    total = sum(d["total"] for d in known)
    return {"total": total, "goal": goal, "since": short(monday),
            "meter": min(100, round(total / goal * 100)) if goal else None, "missing": len(days) - len(known)}


def resolve_period(today, period=None, start=None, end=None):
    """Return (start, end, period_key). Custom ranges are clamped to MAX_DAYS and to today."""
    if start and end:
        end = min(end, today)
        start = min(start, end)
        if (end - start).days + 1 > MAX_DAYS:
            start = end - timedelta(days=MAX_DAYS - 1)
        key = str((end - start).days + 1) if (end - start).days + 1 in PERIODS else "custom"
        return start, end, key
    days = period if period in PERIODS else DEFAULT_PERIOD
    return today - timedelta(days=days - 1), today, str(days)


def date_nav(start, end, today):
    """Links to step the period shown back and forward by its own length, the date it ends on for the picker,
    and the Day/Week/Month/90 days choices kept on that date."""
    n = (end - start).days + 1

    def link(a, b):
        return f"/health?start={a.isoformat()}&end={b.isoformat()}"

    later = None
    if end < today:
        b = min(end + timedelta(days=n), today)
        later = link(b - timedelta(days=n - 1), b)
    if end == today:
        name = "Today"
    elif end == today - timedelta(days=1):
        name = "Yesterday"
    else:
        name = f"{end:%a} {end.day} {end:%b}" + (f" {end.year}" if end.year != today.year else "")
    step = "day" if n == 1 else "week" if n == 7 else f"{n} days"
    return {"n": n, "end": end.isoformat(), "max": today.isoformat(), "is_today": end == today,
            "label": name if n == 1 else f"Up to {name[0].lower() + name[1:] if name in ('Today', 'Yesterday') else name}",
            "prev": link(start - timedelta(days=n), end - timedelta(days=n)), "next": later,
            "prev_label": f"Previous {step}", "next_label": f"Next {step}",
            "today": f"/health?period={n}" if n in PERIODS else "/health",
            "periods": [{"text": text, "current": n == days,
                         "href": f"/health?period={days}" if end == today else link(end - timedelta(days=days - 1), end)}
                        for days, text in ((1, "Day"), (7, "Week"), (30, "Month"), (90, "90 days"))]}


def axis_labels(days, n):
    if n == 1:
        return [{"left": 50.0, "text": f"{days[0]['date'].day} {days[0]['date']:%b}", "align": "center"}]
    picks = sorted({0, round((n - 1) / 4), round((n - 1) / 2), round(3 * (n - 1) / 4), n - 1})
    labels = []
    for i in picks:
        d = days[i]["date"]
        align = "start" if i == 0 else "end" if i == n - 1 else "center"
        labels.append({"left": 0 if i == 0 else 100 if i == n - 1 else (i + 0.5) / n * 100, "text": f"{d.day} {d:%b}", "align": align})
    return labels


def nice_steps_top(peak):
    top = max(10000, math.ceil(peak * 1.03 / 2500) * 2500)
    step = 5000 if top <= 25000 else 10000
    return top, [v for v in range(step, top + 1, step)]


def build(health_days, start, end, today, scores=()):
    """health_days: list from garmin.health_range (one per date, oldest first); scores: from garmin.fitness_days."""
    days = []
    for raw in health_days:
        s = raw["summary"]
        d = date.fromisoformat(raw["date"])
        acts = raw.get("activities") or []
        days.append({
            "date": d, "iso": raw["date"], "short": short(d), "long": long(d),
            "steps": (s.get("steps") or {}).get("total"),
            "rhr": (s.get("heart_rate") or {}).get("resting"),
            "stress": (s.get("stress") or {}).get("average"),
            "bb_high": (s.get("body_battery") or {}).get("highest"),
            "bb_low": (s.get("body_battery") or {}).get("lowest"),
            "workout": workout_label(acts), "activities": acts, "summary": s, "intensity": intensity(s),
            "sleep": _hm(((s.get("sleep") or {}).get("total_minutes"))) if (s.get("sleep") or {}).get("total_minutes") is not None else None,
            "synced_at": raw.get("synced_at"),
        })
    for x in days:
        x["worn"] = x["rhr"] is not None
    n = len(days)
    worn = [x for x in days if x["worn"]]

    def values(key):
        return [x for x in worn if x[key] is not None]

    def mean(key):
        vals = [x[key] for x in values(key)]
        return sum(vals) / len(vals) if vals else None

    def best(key, highest=True):
        vals = values(key)
        return (max if highest else min)(vals, key=lambda x: x[key]) if vals else None

    top_steps, best_stress = best("steps"), best("stress")
    rhrs = [x["rhr"] for x in worn]
    lows = [x["bb_low"] for x in values("bb_low")]
    averages = {
        "steps": fmt(mean("steps")) if mean("steps") is not None else None,
        "steps_best": f"{fmt(top_steps['steps'])} · {top_steps['date'].day} {top_steps['date']:%b}" if top_steps else None,
        "rhr": f"{mean('rhr'):.1f}" if worn else None,
        "rhr_range": f"{min(rhrs)}–{max(rhrs)} bpm" if rhrs else None,
        "stress": fmt(mean("stress")) if mean("stress") is not None else None,
        "stress_peak": f"{best_stress['stress']} · {best_stress['date'].day} {best_stress['date']:%b}" if best_stress else None,
        "bb": fmt(mean("bb_high")) if mean("bb_high") is not None else None,
        "bb_low": f"{min(lows)} at its low" if lows else None,
    }
    # Tile headings and second lines: a period's averages, or a single day's own figures.
    if n == 1 and worn:
        s = worn[0]["summary"]
        hr, stress, bb, st = (s.get(k) or {} for k in ("heart_rate", "stress", "body_battery", "steps"))
        averages.update(
            heading="The day", steps_label="Steps", rhr=str(worn[0]["rhr"]),
            steps_sub=f"Goal {fmt(st['goal'])}" if st.get("goal") else None,
            rhr_sub=f"Range {hr['min']}–{hr['max']} bpm" if hr.get("min") is not None and hr.get("max") is not None else None,
            stress_sub=f"Peak {stress['max']}" if stress.get("max") is not None else None,
            bb_sub=f"Low {bb['lowest']}" if bb.get("lowest") is not None else None)
    else:
        averages.update(
            heading="Averages", steps_label="Steps per day",
            steps_sub=f"Best {averages['steps_best']}" if averages["steps_best"] else None,
            rhr_sub=f"Range {averages['rhr_range']}" if averages["rhr_range"] else None,
            stress_sub=f"Highest day {averages['stress_peak']}" if averages["stress_peak"] else None,
            bb_sub=f"Lowest {averages['bb_low']}" if averages["bb_low"] else None)

    # Selection defaults to the most recent worn day.
    selected = max((i for i, x in enumerate(days) if x["worn"]), default=n - 1)

    # Intensity minutes: each day's total, the vigorous share (counted twice) drawn darker at the bottom.
    im_days = [x for x in worn if x["intensity"]]
    im_top = max(60, math.ceil(max([x["intensity"]["total"] for x in im_days] + [0]) * 1.05 / 30) * 30)
    im_step = 30 if im_top <= 120 else 60 if im_top <= 300 else 120
    im_total = sum(x["intensity"]["total"] for x in im_days)
    im_goal = next((x["intensity"]["goal"] for x in reversed(im_days) if x["intensity"].get("goal")), None)
    im_note = None
    if im_days:
        weeks = n / 7
        im_note = f"{fmt(im_total)} in these {n} days" + (f" · {fmt(im_total / weeks)} a week on average" if n >= 7 else "")
        if im_goal:
            im_note += f" · Garmin goal {fmt(im_goal)} a week"
        im_note += ". Vigorous minutes count twice."

    peak = max([x["steps"] or 0 for x in days] + [0])
    steps_top, steps_lines = nice_steps_top(peak)
    rhr_lo = rhr_hi = None
    if rhrs:
        rhr_lo = math.floor((min(rhrs) - 4) / 5) * 5
        rhr_hi = math.ceil((max(rhrs) + 4) / 5) * 5
    rhr_lines = [v for v in range((rhr_lo or 0) + 1, (rhr_hi or 0)) if v % 10 == 0] if rhrs else []

    sleep_chart, sleep_cols = sleep_columns(days)
    if not sleep_cols:
        sleep_cols = [[] for _ in days]
    columns = []
    path, pen = [], False
    for i, x in enumerate(days):
        col = {"i": i, "aria": x["short"] + (", no readings" if not x["worn"] else "")}
        col["steps_h"] = pct(x["steps"], 0, steps_top) if x["steps"] is not None and x["worn"] else None
        col["stress_h"] = pct(x["stress"], 0, 100) if x["stress"] is not None and x["worn"] else None
        if x["worn"] and x["bb_high"] is not None:
            lo = pct(x["bb_low"] if x["bb_low"] is not None else x["bb_high"], 0, 100)
            col["bb"] = (lo, max(2.0, pct(x["bb_high"], 0, 100) - lo))
        else:
            col["bb"] = None
        if x["worn"]:
            y = pct(x["rhr"], rhr_lo, rhr_hi)
            col["rhr_y"] = y
            path.append(f"{'L' if pen else 'M'}{(i + 0.5) / n * 300:.1f} {100 - y:.1f}")
            pen = True
        else:
            col["rhr_y"] = None
            pen = False
        col["workout"] = bool(x["workout"]) and x["worn"]
        im = x["intensity"] if x["worn"] else None
        col["im_h"] = pct(im["total"], 0, im_top) if im else None
        col["im_vig_h"] = pct(2 * im["vigorous"], 0, im_top) if im and im["vigorous"] else None
        col["sleep"] = sleep_cols[i]
        if sleep_cols[i] and x["sleep"]:
            col["aria"] = x["short"] + f", {x['sleep']} asleep" + ("" if x["worn"] else ", no other readings")
        columns.append(col)
    fit_chart, fit_days = fitness_columns(days, columns, scores)

    charts = {
        "steps_lines": [{"bottom": pct(v, 0, steps_top), "label": f"{v // 1000}k"} for v in steps_lines],
        "steps_avg": pct(mean("steps"), 0, steps_top) if mean("steps") is not None else None,
        "rhr_lines": [{"bottom": pct(v, rhr_lo, rhr_hi), "label": str(v)} for v in rhr_lines],
        "rhr_path": " ".join(path),
        "im_lines": [{"bottom": pct(v, 0, im_top), "label": str(v)} for v in range(im_step, im_top + 1, im_step)],
        "im_note": im_note,
        "axis": axis_labels(days, n) if n else [],
        "dense": n > 45,
        "sleep": sleep_chart,
        "fit": fit_chart,
    }

    # Daily log: newest first, runs of unworn days collapsed into one row.
    rows, i = [], n - 1
    while i >= 0:
        if not days[i]["worn"]:
            j = i
            while j - 1 >= 0 and not days[j - 1]["worn"]:
                j -= 1
            a, b, count = days[j]["date"], days[i]["date"], i - j + 1
            if count == 1:
                title = short(a)
            elif a.month == b.month:
                title = f"{a.day}–{b.day} {b:%b}"
            else:
                title = f"{a.day} {a:%b} – {b.day} {b:%b}"
            rows.append({"gap": True, "title": title, "sub": "No watch readings" + (f" · {count} days" if count > 1 else "")})
            i = j - 1
        else:
            x = days[i]
            sub = [f"{fmt(x['steps'])} steps" if x["steps"] is not None else None,
                   f"{x['rhr']} bpm", f"stress {x['stress']}" if x["stress"] is not None else None]
            rows.append({"gap": False, "i": i, "iso": x["iso"], "title": x["short"], "day": x["date"].day,
                         "steps": fmt(x["steps"]), "rhr": f"{x['rhr']} bpm",
                         "stress": str(x["stress"]) if x["stress"] is not None else "–",
                         "bb": f"{x['bb_low']}–{x['bb_high']}" if x["bb_high"] is not None and x["bb_low"] is not None else "–",
                         "workout": x["workout"], "sub": " · ".join(v for v in sub if v)})
            i -= 1

    # Everything the browser needs to move the selection and fill the day sheet.
    client = [{"iso": x["iso"], "short": x["short"], "long": x["long"], "worn": x["worn"],
               "steps": x["steps"], "rhr": x["rhr"], "stress": x["stress"], "bb_high": x["bb_high"], "bb_low": x["bb_low"],
               "workout": x["workout"], "summary": x["summary"], "activities": x["activities"], "sleep": x["sleep"],
               "intensity": x["intensity"], "workouts": [workout_card(a) for a in x["activities"]],
               "synced_at": x["synced_at"], "fit": fit} for x, fit in zip(days, fit_days)]

    return {"start": start, "end": end, "label": range_label(start, end), "days": days, "n": n,
            "worn_count": len(worn), "averages": averages, "selected": selected, "columns": columns,
            "fit": fit_days, "charts": charts, "rows": rows, "log_preview": LOG_PREVIEW, "client": client}


# ---- fitness score (worked out from the workouts, see fitness.py) ------------------

def one_place(value):
    """One decimal, with a real minus sign and never "−0.0"."""
    text = f"{value:.1f}"
    return "0.0" if text == "-0.0" else text.replace("-", "−")


def _signed(value):
    text = one_place(value)
    return text if text.startswith("−") or text == "0.0" else "+" + text


def _load_scale(peak):
    """The top of a chart and its gridlines, for loads from a fraction of a point to a few hundred."""
    unit = 10 ** math.floor(math.log10(max(peak, 1)))
    step = next(unit * m for m in (0.5, 1, 2, 5) if peak <= unit * m * 4)
    count = max(2, math.ceil(peak / step))
    return step * count, [step * n for n in range(1, count + 1)]


def fitness_columns(days, columns, scores):
    """Day by day: each day's load as a bar, fitness and fatigue as two lines on one scale. Adds to columns and
    returns the charts with each day's figures as text (None before the score starts)."""
    by_day = {s["day"]: s for s in scores}
    shown = [by_day.get(x["date"]) for x in days]
    known = [s for s in shown if s]
    if not known:
        return None, [None] * len(days)
    n = len(days)
    load_top, load_lines = _load_scale(max(s["load"] for s in known))
    top, lines = _load_scale(max(max(s["fitness"], s["fatigue"]) for s in known))
    paths, texts = {"fitness": [], "fatigue": []}, []
    for i, (x, col, s) in enumerate(zip(days, columns, shown)):
        if not s:
            texts.append(None)
            continue
        text = {k: one_place(s[k]) for k in ("load", "fitness", "fatigue", "form")}
        texts.append(text)
        col["load_h"] = pct(s["load"], 0, load_top) if s["load"] else None
        col["load_aria"] = f"{x['short']}, load {text['load']}"
        col["fit_aria"] = f"{x['short']}, fitness {text['fitness']}, fatigue {text['fatigue']}, form {text['form']}"
        for key, path in paths.items():
            y = col[f"{key}_y"] = pct(s[key], 0, top)
            path.append(f"{'L' if path else 'M'}{(i + 0.5) / n * 300:.1f} {100 - y:.1f}")
    grid = lambda values, peak: [{"bottom": pct(v, 0, peak), "label": f"{v:g}"} for v in values]
    return {"load_lines": grid(load_lines, load_top), "lines": grid(lines, top), "since": short(fitness.START) if len(known) < n else None,
            "fitness_path": " ".join(paths["fitness"]), "fatigue_path": " ".join(paths["fatigue"])}, texts


def fitness_view(scores, start, end, today, unsynced=0):
    """The Fitness score tiles, as they stood at the end of the period shown (so far, for today)."""
    if not scores or scores[-1]["day"] != end:
        return None  # before the score starts
    last, period = scores[-1], [s for s in scores if s["day"] >= start]
    n = (end - start).days + 1
    names = [w["name"] or _label(w["type"]) or "Workout" for w in last["workouts"]]
    if n == 1:
        subs = ("42-day average load", "7-day average load")
        label, total = "Load", last["load"]
        load_sub = (names[0] if len(names) == 1 else f"{len(names)} workouts" if names else
                    "No workout yet today" if end == today else "No workout")
    else:
        before = {"fitness": fitness.START_FITNESS, "fatigue": fitness.START_FATIGUE}
        if len(scores) > len(period):
            before = scores[-len(period) - 1]
        subs = tuple(f"{_signed(last[k] - before[k])} in {'this day' if len(period) == 1 else f'{len(period)} days'}"
                     for k in ("fitness", "fatigue"))
        label, total = "Load, all days", sum(s["load"] for s in period)
        count = sum(len(s["workouts"]) for s in period)
        load_sub = f"{count} {'workout' if count == 1 else 'workouts'}"
    notes = []
    missing = [name for s in scores for name in s["missing_legs"]]
    if missing:
        notes.append(f"Not counted, because Garmin hasn’t shared the separate legs: {', '.join(missing)}.")
    if unsynced:
        notes.append(f"{unsynced} {'day' if unsynced == 1 else 'days'} since {short(fitness.START)} "
                     f"{'hasn’t' if unsynced == 1 else 'haven’t'} been synced, so any workouts then aren’t counted.")
    return {"when": "So far today" if end == today else f"At the end of {short(end)}",
            "tiles": [{"label": "Fitness", "value": one_place(last["fitness"]), "sub": subs[0]},
                      {"label": "Fatigue", "value": one_place(last["fatigue"]), "sub": subs[1]},
                      {"label": "Form", "value": one_place(last["form"]), "sub": "Fitness − fatigue, day before"},
                      {"label": label, "value": one_place(total), "sub": load_sub}],
            "loads": [{"name": name, "load": one_place(w["load"])} for name, w in zip(names, last["workouts"])]
            if n == 1 and len(names) > 1 else [],
            "notes": notes, "since": f"{fitness.START.day} {fitness.START:%b %Y}",
            "resting": fitness.RESTING_HR, "threshold": fitness.THRESHOLD_HR}


# ---- water (from the diary, not the watch) ---------------------------------------

def litres(ml):
    """750 ml, 1.25 L, 12 L: whole millilitres under a litre, otherwise litres to two places."""
    ml = int(ml + 0.5)
    return f"{ml} ml" if ml < 1000 else f"{int(ml / 10 + 0.5) / 100:.2f}".rstrip("0").rstrip(".") + " L"


def water_scale(peak):
    """Chart top and gridline values in ml: at least 2 L, in steps of 500 ml, 1 L or 2 L."""
    top = max(2000, math.ceil(peak * 1.05 / 500) * 500)
    step = 500 if top <= 2000 else 1000 if top <= 6000 else 2000
    top = math.ceil(top / step) * step
    return top, list(range(step, top + 1, step))


def water(drunk, start, end, categories):
    """The Health page's water summary. drunk is {date: {category: ml}} for days with water logged.

    Days with nothing logged are "not logged", never zero, so averages use logged days only.
    One day breaks the total down by meal slot; longer periods show a bar per day.
    """
    days = [start + timedelta(days=i) for i in range((end - start).days + 1)]
    totals = [sum(drunk.get(d, {}).values()) for d in days]
    logged = [(d, t) for d, t in zip(days, totals) if t]
    n = len(days)
    view = {"n": n, "logged": len(logged), "today_link": f"/?date={end.isoformat()}"}
    if n == 1:
        slots = drunk.get(start, {})
        biggest = max(slots.values(), default=0)
        view.update(total=litres(totals[0]) if totals[0] else None, slots=[
            {"label": label, "text": litres(slots[key]) if slots.get(key) else "–",
             "width": pct(slots[key], 0, biggest) if slots.get(key) else None}
            for key, label in categories.items()])
        return view
    if not logged:
        return view
    total = sum(t for _, t in logged)
    average = total / len(logged)
    best_day, best = max(logged, key=lambda x: x[1])
    top, lines = water_scale(best)
    columns = []
    for i, (d, t) in enumerate(zip(days, totals)):
        read = f"{short(d)} · {litres(t)}" if t else f"{short(d)} · not logged"
        columns.append({"i": i, "h": pct(t, 0, top) if t else None, "read": read})
    last_day, last = logged[-1]
    view.update(
        tiles=[{"label": "Daily average", "value": litres(average), "sub": "Logged days only"},
               {"label": "Total", "value": litres(total), "sub": f"{len(logged)} of {n} days logged"},
               {"label": "Most in a day", "value": litres(best), "sub": short(best_day)}],
        lines=[{"bottom": pct(v, 0, top), "label": litres(v)} for v in lines],
        average=pct(average, 0, top), columns=columns, dense=n > 45,
        axis=axis_labels([{"date": d} for d in days], n),
        latest=f"{short(last_day)} · {litres(last)}")
    return view


# ---- through the day (a single day in 15-minute slots) ------------------------

DAY_MINUTES = 1440
JOIN_BODY_BATTERY = 180  # Body Battery is a level, so readings up to 3 hours apart are joined by the line
STRESS_BANDS = ((25, "rest"), (50, "low"), (75, "medium"), (100, "high"))  # Garmin's own stress ranges
HIGH_STRESS = 76  # where Garmin's "high" stress range starts
EVENT_NAMES = {"stress": "Stress", "recovery": "Recovery"}


def stress_band(level):
    return next(name for top, name in STRESS_BANDS if level <= top)


def _clock(minutes):
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def _minutes(hhmm):
    try:
        hours, mins = hhmm[:5].split(":")
        return int(hours) * 60 + int(mins)
    except (AttributeError, ValueError):
        return None


def _runs(points, join=15):
    """Split (slot minute, ...) points into runs, breaking where readings are more than `join` minutes apart."""
    runs, current, last = [], [], None
    for point in points:
        if last is not None and point[0] - last > join:
            runs.append(current)
            current = []
        current.append(point)
        last = point[0]
    if current:
        runs.append(current)
    return runs


def high_stress_runs(slots, level=HIGH_STRESS):
    """Stretches of back-to-back 15-minute slots whose average stress is `level` or more, oldest first:
    [{"start", "end" (minutes of the day), "minutes", "peak", "average"}]."""
    rows = sorted((_minutes(s.get("time")), s) for s in slots or ()
                  if _minutes(s.get("time")) is not None and isinstance(s.get("stress"), (int, float)))
    runs = []
    for run in _runs([(m, s) for m, s in rows if s["stress"] >= level]):
        levels = [s["stress"] for _, s in run]
        runs.append({"start": run[0][0], "end": run[-1][0] + 15, "minutes": len(run) * 15,
                     "peak": max(s.get("stress_max", s["stress"]) for _, s in run),
                     "average": round(sum(levels) / len(levels))})
    return runs


def _hm(minutes):
    return f"{minutes // 60}h {minutes % 60:02d}m" if minutes >= 60 else f"{minutes}m"


def _x(minute):
    return minute + 7.5  # centre of the 15-minute slot, in a 0-1440 viewBox


def _bars(points, top):
    """SVG bars for (minute, value) points on a 0-top scale."""
    return [{"x": m + 1.5, "y": 100 - pct(v, 0, top), "h": max(pct(v, 0, top), 1.5), "value": v, "minute": m}
            for m, v in points]


def _nice_top(peak, step):
    return max(step * 2, math.ceil(peak * 1.05 / step) * step)


def timeline(day, slots, activities=(), meals=None, events=(), summary=None):
    """The single-day view: steps, heart rate, stress and Body Battery in 15-minute slots (SVG viewBox 0 0 1440 100).

    summary is the day's Garmin summary, used for totals and when a metric isn't available slot by slot.
    """
    summary = summary or {}
    rows = [(_minutes(s["time"]), s) for s in slots if _minutes(s.get("time")) is not None]
    pick = lambda key: [(m, s[key]) for m, s in rows if s.get(key) is not None]
    steps, battery, stress = pick("steps"), pick("body_battery"), pick("stress")
    heart = [(m, s["hr"], s.get("hr_min", s["hr"]), s.get("hr_max", s["hr"])) for m, s in rows if s.get("hr") is not None]

    # Steps ------------------------------------------------------------------
    day_steps = (summary.get("steps") or {}).get("total")
    steps_top = _nice_top(max(v for _, v in steps), 250) if steps else 500
    busiest = max(steps, key=lambda p: p[1]) if steps else None
    steps_chart = {
        "bars": _bars(steps, steps_top),
        "lines": [{"bottom": 50.0, "label": f"{steps_top // 2:,}"}, {"bottom": 100.0, "label": f"{steps_top:,}"}],
        "value": f"{day_steps:,}" if day_steps is not None else (f"{sum(v for _, v in steps):,}" if steps else None),
        "sub": f"Busiest 15 minutes {busiest[1]:,} at {_clock(busiest[0])}" if busiest and busiest[1] else None,
    }

    # Heart rate ---------------------------------------------------------------
    resting = (summary.get("heart_rate") or {}).get("resting")
    hr_chart = {"band": "", "line": "", "lines": [], "resting": None, "value": None, "sub": None}
    if heart:
        lows = [h[2] for h in heart] + ([resting] if resting else [])
        lo = max(0, math.floor((min(lows) - 5) / 10) * 10)
        hi = math.ceil((max(h[3] for h in heart) + 5) / 10) * 10
        y = lambda v: 100 - pct(v, lo, hi)
        band, line = [], []
        for run in _runs(heart):
            if len(run) == 1:  # a lone slot still needs width to be seen
                m, _, low, high = run[0]
                top = [f"{m + 2:.1f} {y(high):.1f}", f"{m + 13:.1f} {y(high):.1f}"]
                bottom = [f"{m + 13:.1f} {y(low):.1f}", f"{m + 2:.1f} {y(low):.1f}"]
            else:
                top = [f"{_x(m):.1f} {y(high):.1f}" for m, _, _, high in run]
                bottom = [f"{_x(m):.1f} {y(low):.1f}" for m, _, low, _ in reversed(run)]
            band.append("M" + " L".join(top + bottom) + " Z")
            line.append("M" + " L".join(f"{_x(m):.1f} {y(avg):.1f}" for m, avg, _, _ in run))
        step = 20 if hi - lo > 60 else 10
        peak = max(heart, key=lambda h: h[3])
        average = round(sum(h[1] for h in heart) / len(heart))
        hr_chart.update(band=" ".join(band), line=" ".join(line), lo=lo, hi=hi,
                        lines=[{"bottom": pct(v, lo, hi), "label": str(v)} for v in range(lo + step, hi, step)],
                        resting={"bottom": pct(resting, lo, hi), "label": f"resting {resting}"} if resting else None,
                        value=f"{min(h[2] for h in heart)}–{max(h[3] for h in heart)}",
                        sub=f"Peak {peak[3]} bpm at {_clock(peak[0])} · average {average}")

    # Stress -----------------------------------------------------------------
    periods = []
    stress_minutes = 0
    for e in events or ():
        start, end = _minutes(e.get("start")), _minutes(e.get("end"))
        if e.get("type") not in EVENT_NAMES or start is None or end is None or end <= start:
            continue
        impact = e.get("body_battery_impact")
        label = f"{EVENT_NAMES[e['type']]}, {e['start']}–{e['end']}"
        if isinstance(impact, (int, float)):
            label += f", Body Battery {'+' if impact > 0 else '−' if impact < 0 else ''}{abs(impact)}"
        periods.append({"kind": e["type"], "left": start / DAY_MINUTES * 100,
                        "width": max(0.4, (end - start) / DAY_MINUTES * 100), "label": label})
        if e["type"] == "stress":
            stress_minutes += end - start
    stress_count = sum(1 for p in periods if p["kind"] == "stress")
    period_text = (f"{stress_count} stress {'period' if stress_count == 1 else 'periods'}, "
                   f"{stress_minutes // 60}h {stress_minutes % 60:02d}m") if stress_count else None
    stress_peak = max(((m, s.get("stress_max", s["stress"])) for m, s in rows if s.get("stress") is not None),
                      key=lambda p: p[1], default=None)
    day_stress = (summary.get("stress") or {}).get("average")
    stress_bars = _bars(stress, 100)
    for bar in stress_bars:
        bar["band"] = stress_band(bar["value"])
    high = high_stress_runs(slots)
    high_minutes = sum(r["minutes"] for r in high)
    high_text = f"high for {_hm(high_minutes)}" if high else None
    stress_chart = {
        "bars": stress_bars, "periods": periods, "high_minutes": high_minutes,
        "high": [{"left": r["start"] / DAY_MINUTES * 100, "width": r["minutes"] / DAY_MINUTES * 100,
                  "label": f"High stress {_clock(r['start'])}–{_clock(r['end'] % DAY_MINUTES)}, average {r['average']}, peak {r['peak']}"}
                 for r in high],
        # Garmin's own daily average, so it matches the figure above; the slots' average only if it's missing.
        "value": day_stress if day_stress is not None else (round(sum(v for _, v in stress) / len(stress)) if stress else None),
        "sub": " · ".join(t for t in (f"Peak {stress_peak[1]} at {_clock(stress_peak[0])}" if stress_peak else None,
                                      high_text, period_text) if t) or None,
    }

    # Body Battery -----------------------------------------------------------
    bb_chart = {"line": "", "area": "", "dots": [], "value": None, "sub": None}
    if battery:
        y = lambda v: 100 - v
        line, area = [], []
        for run in _runs(battery, JOIN_BODY_BATTERY):
            if len(run) == 1:
                m, v = run[0]
                bb_chart["dots"].append(f"M{_x(m):.1f} {y(v):.1f} l0.01 0")
                continue
            points = [f"{_x(m):.1f} {y(v):.1f}" for m, v in run]
            line.append("M" + " L".join(points))
            area.append(f"M{_x(run[0][0]):.1f} 100 L" + " L".join(points) + f" L{_x(run[-1][0]):.1f} 100 Z")
        high, low = max(battery, key=lambda b: b[1]), min(battery, key=lambda b: b[1])
        bb_chart.update(line=" ".join(line), area=" ".join(area), dots=" ".join(bb_chart["dots"]),
                        value=f"{battery[0][1]} → {battery[-1][1]}",
                        sub=f"High {high[1]} at {_clock(high[0])} · low {low[1]} at {_clock(low[0])}")

    # Workouts and meals, drawn on every chart -----------------------------------
    spans = []
    for a in activities or ():
        start = _minutes((a.get("start") or "")[11:16])
        if start is None or not (a.get("start") or "").startswith(day.isoformat()):
            continue
        end = min(DAY_MINUTES, start + max(5, round(a.get("duration_minutes") or 0)))
        name = a.get("name") or (a.get("type") or "workout").replace("_", " ").capitalize()
        spans.append({"left": start / DAY_MINUTES * 100, "width": max(0.4, (end - start) / DAY_MINUTES * 100),
                      "label": f"{name}, {_clock(start)}–{_clock(end % DAY_MINUTES)}"})
    marks = []
    for category, meal in (meals or {}).items():
        at = _minutes(meal.get("time") or "")
        if at is not None:
            marks.append({"left": (at + 0.5) / DAY_MINUTES * 100, "label": f"{category.capitalize()} {_clock(at)}"})
    marks.sort(key=lambda m: m["left"])

    return {
        "iso": day.isoformat(), "long": long(day), "has_data": bool(slots) or bool(periods),
        "slots": slots, "steps": steps_chart, "hr": hr_chart, "stress": stress_chart, "bb": bb_chart,
        "spans": spans, "meals": marks,
        "columns": {"steps": bool(steps), "stress": bool(stress)},
        "axis": [{"left": h / 24 * 100, "text": f"{h:02d}:00", "align": "start" if h == 0 else "end" if h == 24 else "center"}
                 for h in (0, 6, 12, 18, 24)],
    }


# ---- "Your day with meals": one day, waking hours, every metric on one time axis --------

def _stress_word(stress):
    """How the day's stress mostly felt, from Garmin's minutes at each level."""
    minutes = {k: stress.get(f"{k}_minutes") or 0 for k in ("rest", "low", "medium", "high")}
    total = sum(minutes.values())
    if not total:
        return None
    top = max(minutes, key=minutes.get)
    return "Mostly at rest" if top == "rest" else f"Mostly {top}"


def day_tiles(summary):
    s = summary or {}
    st, hr, stress, bb = (s.get(k) or {} for k in ("steps", "heart_rate", "stress", "body_battery"))
    tiles = []
    if st.get("total") is not None:
        goal = st.get("goal")
        share = min(100, round(st["total"] / goal * 100)) if goal else None
        tiles.append({"label": "Steps", "value": f"{st['total']:,}", "unit": None, "meter": share,
                      "sub": (f"Goal of {goal:,} passed" if st["total"] >= goal else f"{share}% of {goal:,} goal") if goal else None,
                      "good": bool(goal and st["total"] >= goal)})
    if hr.get("resting") is not None:
        tiles.append({"label": "Resting heart rate", "value": hr["resting"], "unit": "bpm",
                      "sub": f"Day range {hr['min']}–{hr['max']}" if hr.get("min") is not None and hr.get("max") is not None else None})
    if stress.get("average") is not None:
        high = stress.get("high_minutes") or 0
        sub = " · ".join(t for t in (_stress_word(stress), f"{_hm(high)} high" if high else None) if t) or None
        tiles.append({"label": "Stress", "value": stress["average"], "unit": "avg", "sub": sub, "warn": high >= 30})
    if bb.get("highest") is not None:
        tiles.append({"label": "Body Battery", "value": bb["highest"], "unit": "high",
                      "sub": f"Low of {bb['lowest']}" if bb.get("lowest") is not None else None})
    return tiles


def watch_details(summary):
    """The rest of the day's summary as short rows: sleep, HRV, sleeping heart rate and Nightly Recharge (from Polar
    when it has the night), calories, breathing, SpO2."""
    s = summary or {}
    sleep, hrv, cal = s.get("sleep") or {}, s.get("hrv") or {}, s.get("calories") or {}
    hm = lambda m: f"{int(m) // 60}h {int(m) % 60:02d}m"
    label = lambda v: str(v or "").replace("_", " ").capitalize()
    rows = []
    from_polar = sleep.get("source") == "polar"
    if sleep.get("total_minutes") is not None:
        extra = [f"score {sleep['score']}" if sleep.get("score") is not None else None, label(sleep.get("quality")).lower() or None,
                 f"sleep charge {sleep['sleep_charge']}" if sleep.get("sleep_charge") else None,
                 f"{sleep['start'][11:]}–{sleep['end'][11:]}" if sleep.get("start") and sleep.get("end") else None,
                 "Polar" if from_polar else None]
        rows.append({"label": "Sleep", "value": hm(sleep["total_minutes"]), "sub": " · ".join(x for x in extra if x)})
    if hrv.get("last_night_avg") is not None:
        rows.append({"label": "Overnight HRV", "value": f"{hrv['last_night_avg']} ms",
                     "sub": "Polar" if hrv.get("source") == "polar" else label(hrv.get("status"))})
    if sleep.get("avg_hr") is not None:
        rows.append({"label": "Sleeping heart rate", "value": f"{sleep['avg_hr']} bpm",
                     "sub": " · ".join(x for x in (f"lowest {sleep['lowest_hr']}" if sleep.get("lowest_hr") else None,
                                                   "Polar" if from_polar else None) if x)})
    recharge = s.get("nightly_recharge") or {}
    if recharge.get("status"):
        charge = recharge.get("ans_charge")
        extra = [f"ANS charge {charge:+g}" if charge is not None else None,
                 f"{recharge['ans_charge_status']}" if recharge.get("ans_charge_status") else None, "Polar"]
        rows.append({"label": "Nightly Recharge", "value": recharge["status"][:1].upper() + recharge["status"][1:],
                     "sub": " · ".join(x for x in extra if x)})
    if cal.get("active") is not None:
        rows.append({"label": "Active calories", "value": f"{round(cal['active']):,}", "sub": f"{round(cal['total']):,} total" if cal.get("total") else ""})
    if (s.get("respiration") or {}).get("waking_avg") is not None:
        rows.append({"label": "Breathing", "value": f"{round(s['respiration']['waking_avg'])} /min", "sub": "Awake average"})
    if (s.get("spo2") or {}).get("average") is not None:
        rows.append({"label": "SpO2", "value": f"{s['spo2']['average']}%", "sub": f"Lowest {s['spo2']['lowest']}%" if s["spo2"].get("lowest") else ""})
    return rows


def waking_window(slots, summary, now_minute=None):
    """Minutes of the day to chart: from waking (or the first movement) to the last reading, on whole hours."""
    rows = [(_minutes(s["time"]), s) for s in slots if _minutes(s.get("time")) is not None]
    wake = _minutes(((summary or {}).get("sleep") or {}).get("end", "")[11:16]) if (summary or {}).get("sleep") else None
    if wake is None:
        moving = [m for m, s in rows if m >= 240 and (s.get("steps") or 0) > 20]
        wake = moving[0] if moving else next((m for m, s in rows if m >= 300 and s.get("hr") is not None), 360)
    last = max((m for m, s in rows if s.get("hr") is not None or s.get("steps")), default=1320) + 15
    if now_minute is not None:
        last = min(last, now_minute + 15)
    start = max(0, (wake // 60) * 60)
    end = min(DAY_MINUTES, -(-last // 60) * 60)
    if end - start < 360:
        end = min(DAY_MINUTES, start + 360)
        start = max(0, end - 360)
    return start, end


def exercise(summary, activities=(), week=(), day=None):
    """The day's intensity minutes (with the week so far, from Monday) and each workout in full."""
    today = intensity(summary)
    week_so_far = intensity_week(week, day) if week and day else None
    if not today and not activities:
        return None
    return {"intensity": today, "week": week_so_far, "workouts": [workout_card(a) for a in activities or ()]}


def day_chart(day, slots, activities=(), meals=None, events=(), summary=None, now_minute=None, labels=None, water=None, week=()):
    """The single-day Health view: tiles, the combined chart over waking hours, and a summary after each meal.

    water is the diary's {category: ml}. It's logged per meal slot, so it's drawn at that meal's logged time;
    water for a slot with no meal time (or outside the chart's hours) is only counted in the lane's total.
    """
    t = timeline(day, slots, activities, meals, events, summary)
    start, end = waking_window(slots, summary, now_minute)
    span = end - start

    def at(minute):
        return (minute - start) / span * 100

    def inside(left_pct, width_pct=0.0):
        a, b = left_pct / 100 * DAY_MINUTES, (left_pct + width_pct) / 100 * DAY_MINUTES
        return b >= start and a <= end

    def remap(item):
        a = item["left"] / 100 * DAY_MINUTES
        b = a + item.get("width", 0) / 100 * DAY_MINUTES
        a, b = max(a, start), min(b, end)
        return {**item, "left": at(a), "width": max(0.6, (b - a) / span * 100)}

    for bar in t["stress"]["bars"]:
        bar["band"] = "rest" if bar["value"] <= 25 else "high" if bar["value"] >= HIGH_STRESS else "up"
    periods = [remap(p) for p in t["stress"]["periods"] if inside(p["left"], p["width"])]
    high_runs = [remap(r) for r in t["stress"]["high"] if inside(r["left"], r["width"])]
    spans = [remap(s) for s in t["spans"] if inside(s["left"], s["width"])]

    rows = {_minutes(s["time"]): s for s in slots if _minutes(s.get("time")) is not None}
    resting = ((summary or {}).get("heart_rate") or {}).get("resting")
    windows = []
    for key, meal in (meals or {}).items():
        m = _minutes(meal.get("time") or "")
        if m is None:
            continue
        window = [s for minute, s in rows.items() if m <= minute < m + 120]
        hrs = [s["hr_max"] for s in window if s.get("hr_max") is not None]
        stresses = [s.get("stress_max", s["stress"]) for s in window if s.get("stress") is not None]
        steps = sum(s.get("steps") or 0 for s in window)
        status = meal.get("symptom_status")
        label = (labels or {}).get(key, key.replace("_", " ").capitalize())
        note = []
        if steps >= 800:
            note.append("Steps were also high in this window, so movement is part of the picture.")
        note.append("Watch readings for the two hours after the meal, shown as measured.")
        windows.append({
            "key": key, "label": label, "time": _clock(m), "minute": m, "left": at(min(max(m, start), end)),
            "inside": start <= m <= end, "peak_hr": max(hrs) if hrs else None, "peak_stress": max(stresses) if stresses else None,
            "high_stress": bool(stresses) and max(stresses) >= HIGH_STRESS,
            "steps": steps if window else None, "status": status,
            "symptoms": "Not recorded" if status == "unrecorded" else "None" if status == "none" else "Reported",
            "note": " ".join(note), "rest": resting})
    windows.sort(key=lambda w: w["minute"])
    for w in windows:
        w["edge"] = "edge-start" if w["left"] < 8 else "edge-end" if w["left"] > 92 else ""
    current = [w for w in windows if now_minute is None or w["minute"] <= now_minute]
    selected = (current or windows or [None])[-1]

    ticks = [h for h in range(start // 60, end // 60 + 1) if (h * 60 - start) % 180 == 0 or h * 60 == end]
    axis = [{"left": at(h * 60), "text": f"{h:02d}:00",
             "align": "start" if h * 60 == start else "end" if h * 60 == end else "center"} for h in ticks]
    peak = None
    if t["hr"]["line"]:
        heart = [(m, s["hr_max"]) for m, s in rows.items() if s.get("hr_max") is not None and start <= m < end]
        if heart:
            pm, pv = max(heart, key=lambda h: h[1])
            peak = {"left": at(pm + 7.5), "bottom": pct(pv, t["hr"]["lo"], t["hr"]["hi"]), "value": pv, "time": _clock(pm)}
    # Flag the most stressed 15 minutes on the chart when it reached Garmin's high range, like the heart rate peak.
    stress_peak = None
    shown = [b for b in t["stress"]["bars"] if start <= b["minute"] < end]
    if shown:
        top = max(shown, key=lambda b: b["value"])
        if top["value"] >= HIGH_STRESS:
            stress_peak = {"left": at(top["minute"] + 7.5), "bottom": top["value"], "value": top["value"], "time": _clock(top["minute"])}
    drunk, drops, untimed, outside = water or {}, [], 0, 0
    water_top = max([1000] + list(drunk.values()))
    for key, ml in drunk.items():
        m = _minutes((meals or {}).get(key, {}).get("time") or "")
        if m is None:
            untimed += ml
            continue
        if not start <= m <= end:
            outside += ml
            continue
        left = at(m)
        drops.append({"minute": m, "left": left, "height": pct(ml, 0, water_top) * 0.7, "text": litres(ml),
                      "label": (labels or {}).get(key, key), "edge": "edge-start" if left < 5 else "edge-end" if left > 95 else ""})
    drops.sort(key=lambda d: d["left"])
    missing = [f"{litres(outside)} outside these hours" if outside else None, f"{litres(untimed)} with no meal time" if untimed else None]
    water_lane = {"total": litres(sum(drunk.values())) if drunk else None, "bars": drops,
                  "off": "Not on the chart: " + ", ".join(x for x in missing if x) + "." if untimed or outside else None}
    return {**t, "start": start, "end": end, "span": span, "periods": periods, "spans": spans, "axis": axis,
            "high_runs": high_runs, "stress_peak": stress_peak, "water": water_lane,
            "windows": windows, "selected": selected["key"] if selected else None, "peak": peak,
            "tiles": day_tiles(summary), "details": watch_details(summary),
            "exercise": exercise(summary, activities, week, day), "window_label": f"{_clock(start)}–{_clock(end % DAY_MINUTES) if end < DAY_MINUTES else '24:00'}"}


# ---- sleep ----------------------------------------------------------------------

SLEEP_STAGES = (("deep", "Deep"), ("light", "Light"), ("rem", "REM"), ("awake", "Awake"))  # bottom of a bar to top
SLEEP_ROWS = ("awake", "rem", "light", "deep")  # top of the stage timeline to bottom, as sleep deepens
STAGE_NAMES = dict(SLEEP_STAGES)


def sleep_stage_minutes(sleep):
    """{stage: minutes} for the stages the night recorded (awake is time awake after falling asleep)."""
    keys = {"deep": "deep_minutes", "light": "light_minutes", "rem": "rem_minutes", "awake": "awake_minutes"}
    return {stage: sleep[key] for stage, key in keys.items() if isinstance(sleep.get(key), (int, float)) and sleep[key] > 0}


def sleep_view(summary, detail=None):
    """The night before a day: totals, each stage's share and, from Polar's hypnogram, the stages over time with
    the heart rate while asleep on the same clock. detail is polar.night_detail(); None for Garmin's nights."""
    sleep = (summary or {}).get("sleep") or {}
    if sleep.get("total_minutes") is None and not (detail and detail["segments"]):
        return None
    stages = sleep_stage_minutes(sleep)
    whole = sum(stages.values())
    breakdown = [{"stage": key, "label": name, "minutes": stages[key], "text": _hm(round(stages[key])),
                  "share": round(stages[key] / whole * 100), "width": stages[key] / whole * 100}
                 for key, name in SLEEP_STAGES if key in stages]
    out = {"total": _hm(sleep["total_minutes"]) if sleep.get("total_minutes") is not None else None,
           "window": f"{sleep['start'][11:16]}–{sleep['end'][11:16]}" if sleep.get("start") and sleep.get("end") else None,
           "source": "Polar" if sleep.get("source") == "polar" else "Garmin",
           "score": sleep.get("score"), "charge": sleep.get("sleep_charge"),
           "breakdown": breakdown, "chart": None}
    if not detail or not detail["segments"]:
        return out
    length, begin = detail["length"], detail["begin"]

    def clock(after):
        minute = int(begin + after) % DAY_MINUTES
        return f"{minute // 60:02d}:{minute % 60:02d}"

    def at(after):
        return after / length * 100

    rows = []
    for stage in SLEEP_ROWS:
        segs = [{"left": at(seg["from"]), "width": max(0.4, at(seg["to"] - seg["from"])),
                 "tip": f"{clock(seg['from'])}–{clock(seg['to'])} · {STAGE_NAMES[stage]} · {_hm(round(seg['to'] - seg['from']))}"}
                for seg in detail["segments"] if seg["stage"] == stage]
        rows.append({"stage": stage, "label": STAGE_NAMES[stage], "segments": segs,
                     "minutes": _hm(round(sum(seg["to"] - seg["from"] for seg in detail["segments"] if seg["stage"] == stage)))})
    # Hour marks: every hour on short nights, every two on long ones, plus the night's start and end.
    step = 60 if length <= 300 else 120
    first = (step - int(begin) % step) % step
    ticks = [{"left": 0.0, "text": detail["start"], "align": "start"}]
    for after in range(first, int(length) + 1, step):
        if after >= step * 0.55 and length - after >= step * 0.55 and 12 < at(after) < 88:  # clear of the start and end labels
            ticks.append({"left": at(after), "text": clock(after), "align": "center"})
    ticks.append({"left": 100.0, "text": detail["end"], "align": "end"})
    heart = None
    if len(detail["heart"]) >= 2:
        values = [bpm for _, bpm in detail["heart"]]
        lo, hi = math.floor((min(values) - 3) / 5) * 5, math.ceil((max(values) + 3) / 5) * 5
        path = " ".join(f"{'M' if i == 0 else 'L'}{after:.1f} {100 - pct(bpm, lo, hi):.1f}" for i, (after, bpm) in enumerate(detail["heart"]))
        heart = {"path": path, "lo": lo, "hi": hi, "avg": sleep.get("avg_hr"), "lowest": sleep.get("lowest_hr") or min(values)}
    table = [{"from": clock(seg["from"]), "to": clock(seg["to"]), "stage": STAGE_NAMES.get(seg["stage"], "Not recognised"),
              "key": seg["stage"], "minutes": _hm(round(seg["to"] - seg["from"]))} for seg in detail["segments"]]
    out["chart"] = {"rows": rows, "axis": ticks, "heart": heart, "length": length, "table": table,
                    "unknown": any(seg["stage"] == "unknown" for seg in detail["segments"])}
    return out


def sleep_columns(days):
    """Each night's stages as a stacked bar (deep at the bottom), on a shared scale of whole hours."""
    nights = [sleep_stage_minutes((x["summary"] or {}).get("sleep") or {}) for x in days]
    longest = max([sum(n.values()) for n in nights] + [0])
    if not longest:
        return None, []
    top = max(480, math.ceil(longest * 1.03 / 60) * 60)
    columns = []
    for x, night in zip(days, nights):
        bottom, parts = 0.0, []
        for key, _ in SLEEP_STAGES:
            if key in night:
                height = pct(night[key], 0, top)
                parts.append({"stage": key, "bottom": bottom, "height": height})
                bottom += height
        columns.append(parts)
    asleep = [x["summary"]["sleep"]["total_minutes"] for x in days
              if ((x["summary"] or {}).get("sleep") or {}).get("total_minutes") is not None]
    chart = {"lines": [{"bottom": pct(h * 60, 0, top), "label": f"{h}h"} for h in range(2, top // 60 + 1, 2)],
             "avg": pct(sum(asleep) / len(asleep), 0, top) if asleep else None,
             "avg_text": _hm(round(sum(asleep) / len(asleep))) if asleep else None,
             "nights": len(asleep)}
    return chart, columns
