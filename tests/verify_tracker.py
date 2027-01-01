#!/usr/bin/env python3
"""Acceptance checks for the 2027 goals tracker (page + email).

Run from the project root:

    python3 tests/verify_tracker.py

Offline and deterministic: an in-memory sheet fixture replaces the live
Google Sheet, so nothing here depends on a third party being up.

What is pinned:

* Week 1 (Mon 2026-12-28 to Sun 2027-01-03) is a 3-day week: 2 "other
  activities" and no CrossFit, weightlifting, technical practice or sleep
  target. Every other week keeps the full weekly table.
* Weekly nutrition totals are prorated to the days the week actually has in
  the tracker year (3/7 of the weekly total in week 1).
* The email shows only what is still to do this week, all nutrition with green/
  red and ahead/behind target, no body-composition section, and the annual
  section at the bottom.
* The page shows one protein alert only (not calories etc.), three separate
  body-composition line graphs with goal lines, and the all-goals overview.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(ROOT)
sys.path.insert(0, os.path.join(ROOT, "scripts"))

import tracker_report as R  # noqa: E402
import tracker_targets as T  # noqa: E402

FAILED = []


def check(name, cond, detail=""):
    status = "PASS" if cond else "FAIL"
    print(f"[{status}] {name}" + (f"  ({detail})" if detail and not cond else ""))
    if not cond:
        FAILED.append(name)


def fixture_rows():
    """Week 1 as the owner has it: Fri 1 Jan logged, Sat 2 partly, Sun 3 blank."""
    rows = []
    for i in range(365):
        d = dt.date(2027, 1, 1) + dt.timedelta(days=i)
        r = {"date": d, "iso": d.isoformat(), "weekday": d.weekday()}
        for key in T.COLUMNS.values():
            if key != "date":
                r[key] = None
        if d == dt.date(2027, 1, 1):
            r.update(crossfit=0.0, weightlifting=0.0, other=1.0, technical=0.0,
                     sleep=None, creatine=5.0, calories=2796.0, protein=124.0,
                     carbs=279.0, fat=133.0, sugar=103.0, fibre=19.0,
                     hike=0.0, walk=0.0, mom_call=1.0, grandpa_call=1.0,
                     gamerscore=200.0, body_fat=34.5, muscle_mass=62.2,
                     visceral_fat=14.0)
        elif d == dt.date(2027, 1, 2):
            r.update(crossfit=0.0, weightlifting=0.0, other=0.0, technical=0.0,
                     hike=1.0, walk=0.0, mom_call=0.0, grandpa_call=0.0)
        rows.append(r)
    return rows


def main():
    rows = fixture_rows()
    day = dt.date(2027, 1, 1)

    wk1 = T.weekly_targets("2026-12-28")
    check("week 1 has ONLY the other-activity target",
          set(wk1) == {"other"}, str(sorted(wk1)))
    check("week 1 target is 2 other activities", wk1["other"]["target"] == 2)
    wk2 = T.weekly_targets("2027-01-04")
    check("week 2 keeps the full weekly table",
          set(wk2) == {"crossfit", "weightlifting", "other", "technical", "sleep"})
    check("week 2 targets unchanged",
          wk2["crossfit"]["target"] == 4 and wk2["other"]["target"] == 2 and
          wk2["weightlifting"]["target"] == 1 and wk2["technical"]["target"] == 5)

    check("week 1 has 3 days in 2027", T.week_day_count("2026-12-28") == 3)
    check("week 2 has 7 days", T.week_day_count("2027-01-04") == 7)
    check("week 1 calories weekly total scales to 3/7",
          T.scaled_weekly_total(T.NUTRITION["calories"], "2026-12-28") == 9600)
    check("week 2 calories weekly total is unscaled",
          T.scaled_weekly_total(T.NUTRITION["calories"], "2027-01-04") == 22400)

    a = R.analyse(rows, day)
    check("analyse: no crossfit goal in week 1", "crossfit" not in a["metrics"])
    check("analyse: other activity 1/2", a["metrics"]["other"]["value"] == 1
          and a["metrics"]["other"]["target"] == 2)
    check("analyse: creatine marked done today", a["daily"]["creatine"]["done_today"])
    wn = a["week_nutrition"]
    check("analyse: calories week target is the 3-day target",
          wn["calories"]["weekly_total"] == 9600)
    check("analyse: protein avg is 124 and 76 behind", wn["protein"]["week_avg"] == 124
          and wn["protein"]["avg_delta"] == -76 and wn["protein"]["avg_status"] == "bad")

    text = R.render_text(a, "Evening")
    check("text: shows Other physical activity still to do",
          "Other physical activity" in text and "need 1 more" in text)
    todo_block = text.split("NUTRITION - THIS WEEK")[0]
    check("text: no CrossFit still-to-do line", "CrossFit" not in todo_block)
    check("text: nutrition lists every metric",
          all(m["label"] in text for m in T.NUTRITION.values()))
    check("text: nutrition says behind/ahead",
          "behind target" in text or "ahead of target" in text)
    check("text: no body composition section", "BODY COMPOSITION" not in text)
    check("text: annual section present", "ANNUAL 2027" in text)
    check("text: says 3-day week", "3-day week" in text)

    h = R.render_html(a, "Evening")
    check("html: still-to-do card names other activity",
          "Still to do this week" in h and "Other physical activity" in h)
    check("html: no body composition card", "Body composition" not in h)
    check("html: annual card at the bottom",
          h.index("Annual 2027") > h.index("Nutrition - this week"))
    check("html: ahead/behind wording present",
          "behind target" in h or "ahead of target" in h)
    check("html: red and green colours used", "#28d17c" in h and "#ff4d6d" in h)

    page = open("2027.html", encoding="utf-8").read()
    check("page: embedded config has week 1 other-only override",
          '"2026-12-28"' in page and '"other": {\n        "target": 2\n      }' in page)
    check("page: has scaled weekly total helper", "function scaledWeeklyTotal" in page)
    check("page: has year overview section", 'id="goalOverview"' in page)
    check("page: has body chart container", 'id="bodyCharts"' in page)
    check("page: has lineChart function", "function lineChart" in page)
    check("page: protein-only alert", "const pn=a.nutToday.protein;" in page)

    m = re.search(r"const TRACKER = (\{.*?\n\});", page, re.S)
    embedded = json.loads(m.group(1))
    check("page config equals tracker_targets.config_dict()",
          embedded == json.loads(json.dumps(T.config_dict())))

    print()
    if FAILED:
        print(f"{len(FAILED)} FAILED: {', '.join(FAILED)}")
        return 1
    print("All tracker checks passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
