"""Targets and aggregation for the 2027 personal tracker.

One source of truth, shared by `2027.html` (which receives `config_dict()` as
embedded JSON) and `scripts/tracker_report.py` (the reminder email). Neither
copy re-derives a goal by hand.

Rules (owner, 2027-01-01):
  * Weeks run Monday to Sunday.
  * Technical practice and weekday sleep exclude weekends.
  * Body composition uses the latest non-blank measurement.
  * Gamerscore entries are points GAINED, not a lifetime total.
  * Missing entries are NOT zero: they are excluded from averages and counts.
"""
from __future__ import annotations

import csv
import datetime as dt
import io
import re
import urllib.request

SHEET_CSV_URL = (
    "https://docs.google.com/spreadsheets/d/e/"
    "2PACX-1vTOU7k_ijGNI538FP5Bo44Ir-r4cUndNvSF2Pl6mZ6tAurTswM3aFYTImhhfaAe6NYqEd5VDmGczyGx"
    "/pub?gid=914778520&single=true&output=csv"
)
YEAR = 2027

COLUMNS = {
    "Date": "date",
    "CrossFit": "crossfit",
    "Weightlifting": "weightlifting",
    "Hike": "hike",
    "Walk": "walk",
    "Other activity": "other",
    "Technical practice": "technical",
    "Mom call": "mom_call",
    "Grandpa call": "grandpa_call",
    "Gamerscore gained": "gamerscore",
    "Sleep (hrs)": "sleep",
    "Creatine (g)": "creatine",
    "Calories": "calories",
    "Protein (g)": "protein",
    "Carbs (g)": "carbs",
    "Fat (g)": "fat",
    "Free sugar (g)": "sugar",
    "Fibre (g)": "fibre",
    "Body fat %": "body_fat",
    "Muscle mass %": "muscle_mass",
    "Visceral fat": "visceral_fat",
}

WEEKLY = {
    "crossfit": {"label": "CrossFit", "target": 4, "unit": "sessions"},
    "weightlifting": {"label": "Weightlifting", "target": 1, "unit": "sessions"},
    "other": {"label": "Other physical activity", "target": 2, "unit": "sessions"},
    "technical": {"label": "Technical practice", "target": 5, "unit": "weekdays"},
    "sleep": {"label": "Weekday sleep", "target": 8.5, "min": 8, "max": 9,
              "unit": "hours avg", "average": True, "weekdays_only": True},
}

# A week listed here has its own target set INSTEAD of WEEKLY: the first
# tracker week starts on Friday 1 Jan, so it is a gentle start (2 other
# activities only — no CrossFit, weightlifting, technical practice or sleep
# target). Keyed by the ISO date of the Monday that starts the week.
WEEK_OVERRIDES = {
    "2026-12-28": {"other": {"target": 2}},
}


def week_day_count(week_start_iso: str, year: int = YEAR) -> int:
    """Days of the Mon-Sun week that fall inside the tracker year.

    Week 1 (Mon 2026-12-28) only has Fri 1 to Sun 3 Jan, so 3 not 7. Every
    other week of the year returns 7.
    """
    start = dt.date.fromisoformat(week_start_iso)
    return sum(1 for i in range(7)
               if start + dt.timedelta(days=i) >= dt.date(year, 1, 1))


def scaled_weekly_total(metric: dict, week_start_iso: str, year: int = YEAR):
    """A weekly nutrition total prorated to the days the week has in the year."""
    total = metric.get("weekly_total")
    if total is None:
        return None
    days = week_day_count(week_start_iso, year)
    if days >= 7:
        return total
    return round(total * days / 7)


def weekly_targets(week_start_iso: str) -> dict:
    """Targets for the week starting on that Monday. Never mutates WEEKLY.

    An overridden week uses only the metrics named in its override entry;
    every other week uses the full WEEKLY table.
    """
    override = WEEK_OVERRIDES.get(week_start_iso)
    if override is None:
        return {k: dict(v) for k, v in WEEKLY.items()}
    out = {}
    for key, patch in override.items():
        if key in WEEKLY:
            merged = dict(WEEKLY[key])
            merged.update(patch)
            out[key] = merged
    return out


MONTHLY = {
    "hike": {"label": "Hiking", "target": 1, "unit": ""},
    "walk": {"label": "Walking", "target": 2, "unit": ""},
    "mom_call": {"label": "Call Mom", "target": 1, "unit": ""},
    "grandpa_call": {"label": "Call Grandpa", "target": 2, "unit": ""},
    "gamerscore": {"label": "Gamerscore", "target": 1250, "unit": "avg"},
}

DAILY = {
    "creatine": {"label": "Creatine", "target": 5, "unit": "g", "direction": "at_least"},
}

NUTRITION = {
    "calories": {"label": "Calories", "min": 3000, "max": 3500, "target": 3200,
                 "weekly_total": 22400, "unit": "kcal"},
    "protein": {"label": "Protein", "min": 180, "max": 220, "target": 200,
                "weekly_total": 1400, "unit": "g"},
    "carbs": {"label": "Carbohydrates", "min": 350, "max": 450, "target": 400,
              "weekly_total": 2800, "unit": "g"},
    "fat": {"label": "Fat", "min": 75, "max": 105, "target": 89,
            "weekly_total": 623, "unit": "g"},
    "sugar": {"label": "Free sugar", "min": None, "max": 80, "target": 40,
              "weekly_total": 280, "unit": "g"},
    "fibre": {"label": "Fibre", "min": 30, "max": 38, "target": 35,
              "weekly_total": 245, "unit": "g"},
    "creatine": {"label": "Creatine", "min": 5, "max": 5, "target": 5,
                 "weekly_total": 35, "unit": "g"},
}

BODY = {
    "body_fat": {"label": "Body fat", "max": 25, "unit": "%", "mode": "below"},
    "muscle_mass": {"label": "Muscle mass", "min": 65, "unit": "%", "mode": "above"},
    "visceral_fat": {"label": "Visceral fat", "max": 8, "unit": "", "mode": "below"},
}

ANNUAL = {
    "crossfit": {"label": "CrossFit", "target": 208, "unit": "sessions"},
    "weightlifting": {"label": "Weightlifting", "target": 52, "unit": "sessions"},
    "other": {"label": "Other physical activity", "target": 104, "unit": "sessions"},
    "technical": {"label": "Technical practice", "target": 261, "unit": "weekdays"},
    "hike": {"label": "Hiking", "target": 12, "unit": ""},
    "walk": {"label": "Walking", "target": 24, "unit": ""},
    "mom_call": {"label": "Call Mom", "target": 12, "unit": ""},
    "grandpa_call": {"label": "Call Grandpa", "target": 24, "unit": ""},
    "gamerscore": {"label": "Gamerscore gained", "target": 15000, "unit": "pts"},
}


def _range_ok(m: dict, value) -> bool:
    if value is None:
        return False
    lo, hi = m.get("min"), m.get("max")
    if lo is None:
        return value <= hi
    return lo <= value <= hi


def _weekly_value(wk: list[dict], key: str, m: dict):
    if m.get("average"):
        return avg_metric(wk, key, weekdays_only=m.get("weekdays_only", False))
    return sum_metric(wk, key)


def _weekly_hit(wk: list[dict], key: str, m: dict) -> bool:
    val = _weekly_value(wk, key, m)
    if val is None:
        return False
    if m.get("average"):
        return _range_ok(m, val)
    return val >= m["target"]


def period_goal_history(rows: list[dict], day: dt.date) -> list[dict]:
    """Every goal with its week-by-week / month-by-month hit history for the year.

    Only periods that have started by `day` are counted. Week 1 is the 3-day
    week (Fri 1 to Sun 3 Jan) and uses its override targets and its prorated
    nutrition targets, so it is not judged as a 7-day week.
    """
    yr = year_rows(rows, day.year)
    first = dt.date(day.year, 1, 1)
    last = min(day, dt.date(day.year, 12, 31))
    mondays = []
    m = monday_of(first)
    while m <= last:
        mondays.append(m)
        m += dt.timedelta(days=7)

    def week_slice(monday):
        start, end = monday, monday + dt.timedelta(days=6)
        return [r for r in yr if start <= r["date"] <= end]

    def weekly_series(key, metric, weeks):
        hist = []
        for monday, wk in weeks:
            mm = weekly_targets(monday.isoformat()).get(key)
            if mm is None:
                continue  # this week has no target for this metric (week 1 override)
            val = _weekly_value(wk, key, mm)
            hist.append({"period": monday.isoformat(), "value": val,
                         "target": mm.get("target"), "min": mm.get("min"),
                         "max": mm.get("max"), "unit": mm["unit"],
                         "days": week_day_count(monday.isoformat(), day.year),
                         "hit": _weekly_hit(wk, key, mm)})
        return hist

    weeks = [(mo, week_slice(mo)) for mo in mondays]
    goals = []
    for key, m in WEEKLY.items():
        hist = weekly_series(key, m, weeks)
        if hist:
            goals.append({"key": key, "label": m["label"], "kind": "weekly",
                          "unit": m["unit"], "target": m["target"],
                          "min": m.get("min"), "max": m.get("max"),
                          "history": hist})
    for key, m in DAILY.items():
        hist = weekly_series(key, m, weeks)
        if hist:
            goals.append({"key": key, "label": m["label"], "kind": "daily",
                          "unit": m["unit"], "target": m["target"],
                          "history": hist})
    for key, m in NUTRITION.items():
        hist = []
        for monday, wk in weeks:
            if key == "creatine" and key in DAILY:
                continue  # already covered by the daily goal
            avg = avg_metric(wk, key)
            hist.append({"period": monday.isoformat(), "value": avg,
                         "target": m["target"], "min": m["min"], "max": m["max"],
                         "unit": m["unit"],
                         "days": week_day_count(monday.isoformat(), day.year),
                         "hit": _range_ok(m, avg)})
        goals.append({"key": key, "label": m["label"], "kind": "nutrition",
                      "unit": m["unit"], "target": m["target"],
                      "min": m["min"], "max": m["max"], "history": hist})

    months = list(range(1, last.month + 1))
    for key, m in MONTHLY.items():
        hist = []
        for mo in months:
            mr = [r for r in yr if r["date"].month == mo and r["date"] <= last]
            val = (avg_metric(mr, key) if m.get("average")
                   else sum_metric(mr, key))
            hit = val is not None and val >= m["target"]
            hist.append({"period": f"{day.year}-{mo:02d}", "value": val,
                         "target": m["target"], "unit": m["unit"], "hit": hit})
        goals.append({"key": key, "label": m["label"], "kind": "monthly",
                      "unit": m["unit"], "target": m["target"],
                      "history": hist})

    for g in goals:
        hist = g["history"]
        g["periods"] = len(hist)
        g["hit"] = sum(1 for h in hist if h["hit"])
        g["current"] = hist[-1] if hist else None
    return goals


def config_dict() -> dict:
    return {
        "year": YEAR,
        "sheet_csv_url": SHEET_CSV_URL,
        "columns": COLUMNS,
        "weekly": WEEKLY,
        "week_overrides": WEEK_OVERRIDES,
        "monthly": MONTHLY,
        "daily": DAILY,
        "nutrition": NUTRITION,
        "body": BODY,
        "annual": ANNUAL,
    }


def fetch_csv(url: str = SHEET_CSV_URL, timeout: int = 25) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8-sig")


def fetch_rows(url: str = SHEET_CSV_URL, timeout: int = 25) -> list[dict]:
    return parse_csv(fetch_csv(url, timeout))


def _num(s):
    if s is None:
        return None
    s = str(s).strip().replace(",", "").rstrip("%").strip()
    if s == "":
        return None
    try:
        return float(s)
    except ValueError:
        return None


_DMY = re.compile(r"^(\d{1,2})/(\d{1,2})/(\d{4})$")
_YMD = re.compile(r"^(\d{4})[-/](\d{1,2})[-/](\d{1,2})$")


def _parse_date(s):
    s = (s or "").strip()
    m = _DMY.match(s)
    if m:
        return dt.date(int(m.group(3)), int(m.group(2)), int(m.group(1)))
    m = _YMD.match(s)
    if m:
        return dt.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    return None


def parse_csv(text: str) -> list[dict]:
    reader = csv.DictReader(io.StringIO(text))
    rows: list[dict] = []
    for raw in reader:
        day = _parse_date(raw.get("Date", ""))
        if day is None:
            continue
        row = {"date": day, "iso": day.isoformat(), "weekday": day.weekday()}
        for col, key in COLUMNS.items():
            if key == "date":
                continue
            row[key] = _num(raw.get(col))
        rows.append(row)
    rows.sort(key=lambda r: r["date"])
    return rows


def monday_of(day: dt.date) -> dt.date:
    return day - dt.timedelta(days=day.weekday())


def week_rows(rows: list[dict], day: dt.date) -> list[dict]:
    start = monday_of(day)
    end = start + dt.timedelta(days=6)
    return [r for r in rows if start <= r["date"] <= end]


def month_rows(rows: list[dict], year: int, month: int) -> list[dict]:
    return [r for r in rows if r["date"].year == year and r["date"].month == month]


def year_rows(rows: list[dict], year: int = YEAR) -> list[dict]:
    return [r for r in rows if r["date"].year == year]


def sum_metric(rows: list[dict], key: str, weekdays_only: bool = False):
    vals = [r.get(key) for r in rows
            if r.get(key) is not None and (not weekdays_only or r["weekday"] < 5)]
    return sum(vals) if vals else None


def avg_metric(rows: list[dict], key: str, weekdays_only: bool = False):
    vals = [r.get(key) for r in rows
            if r.get(key) is not None and (not weekdays_only or r["weekday"] < 5)]
    return sum(vals) / len(vals) if vals else None


def latest_metric(rows: list[dict], key: str):
    for r in sorted(rows, key=lambda x: x["date"], reverse=True):
        if r.get(key) is not None:
            return {"value": r[key], "iso": r["iso"]}
    return None


def weekly_report(rows: list[dict], day: dt.date) -> dict:
    wk = week_rows(rows, day)
    start = monday_of(day)
    out = {
        "week_start": start.isoformat(),
        "week_end": (start + dt.timedelta(days=6)).isoformat(),
        "as_of": day.isoformat(),
        "days_left": max(0, 6 - day.weekday()),
        "metrics": {},
    }
    wk_targets = weekly_targets(start.isoformat())
    for key, m in wk_targets.items():
        if m.get("average"):
            val = avg_metric(wk, key, weekdays_only=m.get("weekdays_only", False))
            n = len([r for r in wk if r.get(key) is not None
                     and (not m.get("weekdays_only") or r["weekday"] < 5)])
            out["metrics"][key] = {
                "label": m["label"], "value": val, "target": m["target"],
                "min": m.get("min"), "max": m.get("max"), "unit": m["unit"],
                "n": n, "done": val is not None and m["min"] <= val <= m["max"],
            }
        else:
            val = sum_metric(wk, key)
            out["metrics"][key] = {
                "label": m["label"], "value": val, "target": m["target"],
                "unit": m["unit"], "done": (val or 0) >= m["target"],
                "remaining": max(0, m["target"] - (val or 0)),
            }
    for key, m in DAILY.items():
        val = avg_metric(wk, key)
        n = len([r for r in wk if r.get(key) is not None])
        out["metrics"][key] = {
            "label": m["label"], "value": val, "target": m["target"],
            "unit": m["unit"], "n": n, "done": val is not None and val >= m["target"],
        }
    out["nutrition"] = {
        key: {"label": m["label"], "total": sum_metric(wk, key),
              "average": avg_metric(wk, key), "weekly_total": m["weekly_total"],
              "daily_min": m["min"], "daily_max": m["max"],
              "daily_target": m["target"], "unit": m["unit"]}
        for key, m in NUTRITION.items()
    }
    out["body"] = {k: latest_metric(rows, k) for k in BODY}
    return out


def monthly_report(rows: list[dict], year: int, month: int) -> dict:
    mr = month_rows(rows, year, month)
    out = {}
    for key, m in MONTHLY.items():
        if m.get("average"):
            val = avg_metric(mr, key)
            out[key] = {"label": m["label"], "value": val, "target": m["target"],
                        "unit": m["unit"], "done": val is not None and val >= m["target"]}
        else:
            val = sum_metric(mr, key)
            out[key] = {"label": m["label"], "value": val, "target": m["target"],
                        "unit": m["unit"], "done": (val or 0) >= m["target"]}
            out[key]["remaining"] = max(0, m["target"] - (val or 0))
    return out


def annual_report(rows: list[dict], year: int = YEAR) -> dict:
    yr = year_rows(rows, year)
    out = {}
    for key, m in ANNUAL.items():
        val = sum_metric(yr, key)
        out[key] = {"label": m["label"], "value": val, "target": m["target"],
                    "unit": m["unit"], "done": (val or 0) >= m["target"]}
        out[key]["remaining"] = max(0, m["target"] - (val or 0))
    return out
