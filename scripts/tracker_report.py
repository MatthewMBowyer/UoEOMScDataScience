#!/usr/bin/env python3
"""Build (and optionally email) the daily 2027 goal report.

Used by `.github/workflows/tracker-reminder.yml` at 06:00 and 21:00 SAST.
Runnable by hand:

    python3 scripts/tracker_report.py                 # today, prints text
    python3 scripts/tracker_report.py --date 2027-01-01
    python3 scripts/tracker_report.py --html --out output/tracker-preview.html
    python3 scripts/tracker_report.py --send           # uses MAIL_* env vars

The report is computed from the same Google Sheet the page reads, using the
same target table (`scripts/tracker_targets.py`). Nothing here invents a goal.
"""
from __future__ import annotations

import argparse
import datetime as dt
import html
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)

import tracker_targets as T  # noqa: E402

DAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
SOUTH_AFRICA = dt.timezone(dt.timedelta(hours=2))


def today_sast() -> dt.date:
    return dt.datetime.now(SOUTH_AFRICA).date()


def _fmt(v, digits=1):
    if v is None:
        return "-"
    if isinstance(v, float) and abs(v - round(v)) < 1e-9:
        return str(int(round(v)))
    if isinstance(v, float):
        return f"{v:.{digits}f}".rstrip("0").rstrip(".")
    return str(v)


def _pct(value, target):
    if value is None or not target:
        return 0
    return max(0, min(100, round((value / target) * 100)))


def _round(val, n):
    return None if val is None else round(val, n)


def _range(n):
    lo, hi = n.get("min"), n.get("max")
    if lo is None:
        return f"<= {_fmt(hi)}"
    if lo == hi:
        return _fmt(lo)
    return f"{_fmt(lo)}-{_fmt(hi)}"


# ---------------------------------------------------------------------------
# Status computation
# ---------------------------------------------------------------------------
def analyse(rows: list[dict], day: dt.date) -> dict:
    """Everything the report and the page need for `day`."""
    wk_all = T.week_rows(rows, day)
    wk = [r for r in wk_all if r["date"].year >= T.YEAR]
    start = T.monday_of(day)
    end = start + dt.timedelta(days=6)
    days_remaining_incl = 6 - day.weekday() + 1

    def count(key):
        v = T.sum_metric(wk, key)
        return 0 if v is None else v

    metrics = {}
    wk_targets = T.weekly_targets(start.isoformat())

    # Weekly count goals
    for key, m in wk_targets.items():
        if m.get("average"):
            continue
        val = count(key)
        metrics[key] = {
            "label": m["label"], "value": val, "target": m["target"],
            "unit": m["unit"], "done": val >= m["target"],
            "remaining": max(0, m["target"] - val),
        }

    # Weekday sleep average (absent from a week whose override drops it)
    sm = wk_targets.get("sleep")
    if sm:
        s_val = T.avg_metric(wk, "sleep", weekdays_only=True)
        s_n = len([r for r in wk if r.get("sleep") is not None and r["weekday"] < 5])
        metrics["sleep"] = {
            "label": sm["label"], "value": s_val, "target": sm["target"],
            "min": sm["min"], "max": sm["max"], "unit": sm["unit"], "n": s_n,
            "done": s_val is not None and sm["min"] <= s_val <= sm["max"],
        }

    # Daily goals
    daily = {}
    for key, m in T.DAILY.items():
        today_row = next((r for r in rows if r["date"] == day), None)
        today_val = today_row.get(key) if today_row else None
        avg_val = T.avg_metric(wk, key)
        daily[key] = {
            "label": m["label"], "today": today_val,
            "target": m["target"], "unit": m["unit"],
            "week_avg": avg_val,
            "done_today": today_val is not None and today_val >= m["target"],
        }

    # Nutrition
    def day_nutrition(r):
        if r is None:
            return {}
        out = {}
        for k, m in T.NUTRITION.items():
            v = r.get(k)
            if v is None:
                st = "none"
            elif m["min"] is not None:
                st = "good" if m["min"] <= v <= m["max"] else "bad"
            else:
                st = "good" if v <= m["max"] else "bad"
            out[k] = {"label": m["label"], "value": v, "min": m["min"],
                      "max": m["max"], "target": m["target"], "unit": m["unit"],
                      "status": st}
        return out

    today_row = next((r for r in rows if r["date"] == day), None)
    week_nutrition = {}
    for k, m in T.NUTRITION.items():
        vals_week = [r.get(k) for r in wk if r.get(k) is not None]
        week_nutrition[k] = {
            "label": m["label"], "week_total": sum(vals_week) if vals_week else None,
            "weekly_total": m["weekly_total"], "week_avg": T.avg_metric(wk, k),
            "min": m["min"], "max": m["max"], "target": m["target"],
            "unit": m["unit"],
        }

    # Body (latest non-blank anywhere)
    body = {}
    for k, m in T.BODY.items():
        latest = T.latest_metric(rows, k)
        val = latest["value"] if latest else None
        if val is None:
            status = "none"
        elif m.get("mode") == "below":
            status = "good" if val < m["max"] else "bad"
        else:
            status = "good" if val > m["min"] else "bad"
        body[k] = {"label": m["label"], "value": val,
                   "iso": latest["iso"] if latest else None,
                   "min": m.get("min"), "max": m.get("max"),
                   "unit": m["unit"], "status": status}

    # Monthly
    monthly = {}
    mr = T.month_rows(rows, day.year, day.month)
    for k, m in T.MONTHLY.items():
        if m.get("average"):
            val = T.avg_metric(mr, k)
            done = val is not None and val >= m["target"]
            monthly[k] = {"label": m["label"], "value": val,
                          "target": m["target"], "unit": m["unit"], "done": done,
                          "remaining": max(0, m["target"] - (val or 0))}
        else:
            val = T.sum_metric(mr, k)
            v = val or 0
            monthly[k] = {"label": m["label"], "value": v,
                          "target": m["target"], "unit": m["unit"],
                          "done": v >= m["target"],
                          "remaining": max(0, m["target"] - v)}

    # Annual
    yr = T.year_rows(rows, day.year)
    annual = {}
    for k, m in T.ANNUAL.items():
        val = T.sum_metric(yr, k)
        v = val or 0
        annual[k] = {"label": m["label"], "value": v, "target": m["target"],
                     "unit": m["unit"], "done": v >= m["target"],
                     "remaining": max(0, m["target"] - v)}

    # Day-by-day of this week so far
    week_daily = []
    for i in range(7):
        dd = start + dt.timedelta(days=i)
        r = next((x for x in rows if x["date"] == dd), None)
        week_daily.append({
            "iso": dd.isoformat(), "weekday": DAYS[i][:3],
            "in_future": dd > day, "is_today": dd == day,
            "logged": bool(r and any(r.get(k) is not None for k in T.COLUMNS.values()
                                     if k not in ("date", "notes"))),
            "crossfit": r.get("crossfit") if r else None,
            "weightlifting": r.get("weightlifting") if r else None,
            "other": r.get("other") if r else None,
            "technical": r.get("technical") if r else None,
            "sleep": r.get("sleep") if r else None,
            "sauna": r.get("sauna") if r else None,
            "creatine": r.get("creatine") if r else None,
        })

    missed_days = []
    for wd in week_daily:
        if int(wd["iso"][:4]) < T.YEAR:
            continue
        if wd["in_future"] or wd["is_today"]:
            continue
        if wd["logged"]:
            continue
        missed_days.append(wd["iso"])

    return {
        "day": day, "week_start": start, "week_end": end,
        "days_remaining": days_remaining_incl,
        "metrics": metrics, "daily": daily,
        "today_nutrition": day_nutrition(today_row),
        "week_nutrition": week_nutrition,
        "body": body, "monthly": monthly, "annual": annual,
        "week_daily": week_daily, "missed_days": missed_days,
        "water_today": today_row.get("water") if today_row else None,
        "water_week": T.avg_metric(wk, "water"),
    }


# ---------------------------------------------------------------------------
# Plain text
# ---------------------------------------------------------------------------
def render_text(a: dict, slot: str) -> str:
    day = a["day"]
    lines = []
    lines.append(f"2027 GOALS - {DAYS[day.weekday()]} {day.isoformat()} ({slot})")
    lines.append(
        f"Week {a['week_start'].isoformat()} to {a['week_end'].isoformat()} - "
        f"{a['days_remaining']} day(s) left including today.")
    lines.append("")
    lines.append("THIS WEEK - STILL TO DO")
    for key in ("crossfit", "weightlifting", "other", "technical"):
        m = a["metrics"].get(key)
        if not m:
            continue
        if m["done"]:
            lines.append(f"  [DONE] {m['label']}: {_fmt(m['value'])}/{_fmt(m['target'])}")
        else:
            lines.append(f"  [TODO] {m['label']}: {_fmt(m['value'])}/{_fmt(m['target'])} "
                         f"- need {_fmt(m['remaining'])} more")
    sm = a["metrics"].get("sleep")
    if sm is None:
        pass
    elif sm["value"] is None:
        lines.append(f"  [TODO] {sm['label']}: no weekday sleep logged yet (target {sm['min']}-{sm['max']}h)")
    else:
        ok = "DONE" if sm["done"] else "TODO"
        lines.append(f"  [{ok}] {sm['label']}: {_fmt(sm['value'])}h avg "
                     f"({sm['n']} weekday(s)) - target {sm['min']}-{sm['max']}h")
    if a["missed_days"]:
        lines.append(f"  Missing (no entries): {', '.join(a['missed_days'])}")
    lines.append("")

    lines.append("TODAY")
    for key in ("sauna", "creatine"):
        d = a["daily"][key]
        val = d["today"]
        if val is None:
            lines.append(f"  [TODO] {d['label']}: nothing logged yet - target {_fmt(d['target'])}{d['unit']}")
        else:
            ok = "DONE" if d["done_today"] else "TODO"
            lines.append(f"  [{ok}] {d['label']}: {_fmt(val)}{d['unit']} "
                         f"(target {_fmt(d['target'])}{d['unit']})")
    lines.append("")

    lines.append("NUTRITION TODAY")
    for k in T.NUTRITION:
        n = a["today_nutrition"].get(k, {})
        if not n:
            continue
        v = n.get("value")
        rng = _range(n)
        if v is None:
            lines.append(f"  [--] {n['label']}: not logged (range {rng}, target {_fmt(n['target'])}{n['unit']})")
        else:
            tag = "OK" if n["status"] == "good" else "OUT"
            lines.append(f"  [{tag}] {n['label']}: {_fmt(v)}{n['unit']} "
                         f"(range {rng}, target {_fmt(n['target'])})")
    lines.append("")

    lines.append("NUTRITION - THIS WEEK")
    for k, n in a["week_nutrition"].items():
        if n["week_total"] is None:
            lines.append(f"  {n['label']}: nothing logged yet (weekly target {_fmt(n['weekly_total'])}{n['unit']})")
        else:
            left = max(0, n["weekly_total"] - n["week_total"])
            lines.append(f"  {n['label']}: {_fmt(n['week_total'])}/{_fmt(n['weekly_total'])}{n['unit']} vs weekly target"
                         + (f", {_fmt(left)} to go" if left else ", target met"))
    lines.append("")

    lines.append("BODY COMPOSITION (latest non-blank)")
    for k, b in a["body"].items():
        if b["value"] is None:
            goal = (f"below {b['max']}{b['unit']}" if b.get("max") is not None
                    else f"above {b['min']}{b['unit']}")
            lines.append(f"  [--] {b['label']}: no measurement yet ({goal})")
        else:
            goal = (f"below {b['max']}{b['unit']}" if b.get("max") is not None
                    else f"above {b['min']}{b['unit']}")
            tag = "OK" if b["status"] == "good" else "OUT"
            lines.append(f"  [{tag}] {b['label']}: {_fmt(b['value'])}{b['unit']} on {b['iso']} ({goal})")
    if a["water_today"] is not None or a["water_week"] is not None:
        wt = _fmt(a["water_today"]) if a["water_today"] is not None else "-"
        wa = _fmt(a["water_week"]) if a["water_week"] is not None else "-"
        lines.append(f"  Hydration: {wt} L today, {wa} L daily avg this week (no target set)")
    lines.append("")

    lines.append(f"MONTHLY ({day.strftime('%B %Y')})")
    for k, m in a["monthly"].items():
        if m["done"]:
            lines.append(f"  [DONE] {m['label']}: {_fmt(m['value'])}/{_fmt(m['target'])}")
        else:
            lines.append(f"  [TODO] {m['label']}: {_fmt(m['value'])}/{_fmt(m['target'])} "
                         f"- need {_fmt(m['remaining'])} more")
    lines.append("")

    year_start = dt.date(day.year, 1, 1)
    year_end = dt.date(day.year, 12, 31)
    expected = ((day - year_start).days + 1) / ((year_end - year_start).days + 1)
    lines.append(f"ANNUAL {day.year} (year is {round(expected * 100)}% through; "
                 f"a goal is ON TRACK if above that)")
    for k, m in a["annual"].items():
        target = m["target"]
        progress = m["value"] / target if target else 0
        if m["done"]:
            pace = "DONE"
        elif progress >= expected:
            pace = "on track"
        else:
            pace = "BEHIND"
        lines.append(f"  {m['label']}: {_fmt(m['value'])}/{_fmt(target)} "
                     f"({round(progress * 100)}%) - {pace}"
                     + ("" if m["done"] else f", {_fmt(m['remaining'])} to go"))
    lines.append("")
    lines.append("Source: your Google Sheet. Blank cells are ignored, never treated as zero.")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# HTML (email body)
# ---------------------------------------------------------------------------
def _card(title, inner):
    return (
        '<div style="background:#0d1222;border:1px solid rgba(255,255,255,.08);'
        'border-radius:14px;padding:14px 16px;margin:0 0 12px">'
        f'<div style="font-size:13px;letter-spacing:.06em;text-transform:uppercase;'
        f'color:#a9b2d6;margin-bottom:8px">{html.escape(title)}</div>{inner}</div>'
    )


def _row_html(label, right, color):
    return (
        '<tr>'
        f'<td style="padding:5px 0;color:#e9eeff;font-size:14px">{html.escape(label)}</td>'
        f'<td style="padding:5px 0;text-align:right;font-size:14px;font-weight:600;'
        f'color:{color}">{html.escape(right)}</td>'
        '</tr>'
    )


def _bar(pct, color):
    pct = max(0, min(100, int(pct)))
    return (
        '<div style="height:6px;background:rgba(255,255,255,.08);border-radius:999px;'
        'overflow:hidden;margin-top:4px">'
        f'<div style="height:100%;width:{pct}%;background:{color};border-radius:999px"></div></div>'
    )


def render_html(a: dict, slot: str) -> str:
    day = a["day"]
    good, bad, warn = "#28d17c", "#ff4d6d", "#f7c948"
    parts = []
    parts.append(
        '<div style="font-family:Segoe UI,Roboto,Arial,sans-serif;max-width:640px;margin:0 auto;'
        'background:#070a12;padding:18px;color:#e9eeff">'
        f'<div style="font-size:12px;color:#a9b2d6;text-transform:uppercase;letter-spacing:.1em">'
        f'2027 goals &middot; {slot}</div>'
        f'<h1 style="margin:4px 0 2px;font-size:22px">{DAYS[day.weekday()]} {day.isoformat()}</h1>'
        f'<div style="color:#a9b2d6;font-size:13px">Week {a["week_start"].isoformat()} to '
        f'{a["week_end"].isoformat()} &middot; {a["days_remaining"]} day(s) left including today</div>'
    )

    # Still to do this week
    rows = []
    for key in ("crossfit", "weightlifting", "other", "technical"):
        m = a["metrics"].get(key)
        if not m:
            continue
        if m["done"]:
            rows.append(_row_html(f"{m['label']} (done)", f"{_fmt(m['value'])}/{_fmt(m['target'])}", good))
        else:
            rows.append(_row_html(f"{m['label']}", f"{_fmt(m['value'])}/{_fmt(m['target'])} "
                                  f"&middot; need {_fmt(m['remaining'])}", bad))
    sm = a["metrics"].get("sleep")
    if sm is None:
        pass
    elif sm["value"] is None:
        rows.append(_row_html("Weekday sleep", f"no weekday sleep logged &middot; target {sm['min']}-{sm['max']}h", warn))
    else:
        c = good if sm["done"] else bad
        rows.append(_row_html(f"Weekday sleep avg ({sm['n']} weekday(s))",
                              f"{_fmt(sm['value'])}h &middot; target {sm['min']}-{sm['max']}h", c))
    if a["missed_days"]:
        rows.append(_row_html("Missing (no entries)", ", ".join(a["missed_days"]), warn))
    parts.append(_card("This week - still to do", f'<table width="100%" cellspacing="0">{"" .join(rows)}</table>'))

    # Today
    rows = []
    for key in ("sauna", "creatine"):
        d = a["daily"][key]
        v = d["today"]
        if v is None:
            rows.append(_row_html(d["label"], f"not logged &middot; target {_fmt(d['target'])}{d['unit']}", warn))
        else:
            c = good if d["done_today"] else bad
            rows.append(_row_html(d["label"], f"{_fmt(v)}{d['unit']} / {_fmt(d['target'])}{d['unit']}", c))
    parts.append(_card("Today", f'<table width="100%" cellspacing="0">{"" .join(rows)}</table>'))

    # Nutrition today
    rows = []
    for k in T.NUTRITION:
        n = a["today_nutrition"].get(k, {})
        if not n:
            continue
        v = n.get("value")
        rng = _range(n)
        if v is None:
            rows.append(_row_html(n["label"], f"not logged &middot; target {_fmt(n['target'])}, range {rng}", warn))
        else:
            c = good if n["status"] == "good" else bad
            tag = "" if n["status"] == "good" else " (out of range)"
            rows.append(_row_html(n["label"], f"{_fmt(v)}{n['unit']} / {_fmt(n['target'])}{n['unit']}{tag}", c))
    parts.append(_card("Nutrition today", f'<table width="100%" cellspacing="0">{"" .join(rows)}</table>'))

    # Nutrition week
    rows = []
    for k, n in a["week_nutrition"].items():
        if n["week_total"] is None:
            rows.append(_row_html(n["label"], f"nothing yet &middot; weekly {_fmt(n['weekly_total'])}{n['unit']}", warn))
        else:
            left = max(0, n["weekly_total"] - n["week_total"])
            c = good if left == 0 else "#e9eeff"
            rows.append(_row_html(n["label"], f"{_fmt(n['week_total'])}/{_fmt(n['weekly_total'])}{n['unit']}"
                                  + ("" if left == 0 else f" &middot; {_fmt(left)} to go"), c))
    parts.append(_card("Nutrition - this week", f'<table width="100%" cellspacing="0">{"" .join(rows)}</table>'))

    # Body
    rows = []
    for k, b in a["body"].items():
        goal = (f"below {b['max']}{b['unit']}" if b.get("max") is not None
                else f"above {b['min']}{b['unit']}")
        if b["value"] is None:
            rows.append(_row_html(b["label"], f"no measurement &middot; {goal}", warn))
        else:
            c = good if b["status"] == "good" else bad
            rows.append(_row_html(b["label"], f"{_fmt(b['value'])}{b['unit']} on {b['iso']} &middot; {goal}", c))
    if a["water_today"] is not None or a["water_week"] is not None:
        wt = _fmt(a["water_today"]) if a["water_today"] is not None else "-"
        wa = _fmt(a["water_week"]) if a["water_week"] is not None else "-"
        rows.append(_row_html("Hydration", f"{wt} L today &middot; {wa} L daily avg (no target)", "#a9b2d6"))
    parts.append(_card("Body composition (latest non-blank)", f'<table width="100%" cellspacing="0">{"" .join(rows)}</table>'))

    # Monthly
    rows = []
    for k, m in a["monthly"].items():
        if m["done"]:
            rows.append(_row_html(m["label"], f"{_fmt(m['value'])}/{_fmt(m['target'])} &middot; done", good))
        else:
            rows.append(_row_html(m["label"], f"{_fmt(m['value'])}/{_fmt(m['target'])} &middot; need "
                                  f"{_fmt(m['remaining'])}", bad))
    parts.append(_card(f"Monthly &middot; {day.strftime('%B %Y')}", f'<table width="100%" cellspacing="0">{"" .join(rows)}</table>'))

    # Annual with bars
    inner = []
    year_start = dt.date(day.year, 1, 1)
    year_end = dt.date(day.year, 12, 31)
    expected = ((day - year_start).days + 1) / ((year_end - year_start).days + 1)
    for k, m in a["annual"].items():
        pct = _pct(m["value"], m["target"])
        progress = m["value"] / m["target"] if m["target"] else 0
        if m["done"]:
            c, pace = good, "done"
        elif progress >= expected:
            c, pace = good, "on track"
        else:
            c, pace = bad, "behind"
        inner.append(
            '<div style="margin:0 0 10px">'
            f'<div style="display:flex;justify-content:space-between;font-size:13px">'
            f'<span>{html.escape(m["label"])} '
            f'<span style="color:{c};font-size:12px">&middot; {pace}</span></span>'
            f'<span style="color:{c}">{_fmt(m["value"])}/{_fmt(m["target"])} ({pct}%)</span></div>'
            f'{_bar(pct, c)}</div>'
        )
    parts.append(_card(f"Annual {day.year} - where you are", "".join(inner)))

    parts.append('<div style="color:#a9b2d6;font-size:12px;line-height:1.5">'
                 'Source: your Google Sheet. Blank cells are ignored, never treated as zero. '
                 'Weeks run Monday-Sunday. Technical practice and weekday sleep exclude weekends.</div>')
    parts.append("</div>")
    return "".join(parts)


# ---------------------------------------------------------------------------
# Delivery
# ---------------------------------------------------------------------------
def send_email(subject: str, text: str, html_body: str) -> int:
    import smtplib
    import ssl
    from email.message import EmailMessage

    username = os.environ.get("MAIL_USERNAME", "").strip()
    password = os.environ.get("MAIL_PASSWORD", "").strip()
    recipient = os.environ.get("MAIL_TO", "").strip() or username
    if not username or not password:
        print("ERROR: MAIL_USERNAME / MAIL_PASSWORD missing", file=sys.stderr)
        return 1
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = username
    msg["To"] = recipient
    msg.set_content(text)
    msg.add_alternative(html_body, subtype="html")
    with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=25,
                          context=ssl.create_default_context()) as smtp:
        smtp.login(username, password)
        smtp.send_message(msg)
    print(f"SUCCESS: sent tracker report to {recipient}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", help="YYYY-MM-DD (default: today SAST)")
    ap.add_argument("--slot", default="")
    ap.add_argument("--html", action="store_true", help="print HTML instead of text")
    ap.add_argument("--out", help="write HTML to this file")
    ap.add_argument("--send", action="store_true", help="email via MAIL_* env vars")
    ap.add_argument("--subject", default="")
    args = ap.parse_args()

    day = dt.date.fromisoformat(args.date) if args.date else today_sast()
    rows = T.fetch_rows()
    a = analyse(rows, day)

    slot = args.slot or ("Morning" if dt.datetime.now(SOUTH_AFRICA).hour < 12 else "Evening")
    text = render_text(a, slot)
    html_body = render_html(a, slot)

    if args.out:
        os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
        with open(args.out, "w", encoding="utf-8") as fh:
            fh.write(html_body)
        print(f"wrote {args.out}")

    subject = args.subject or f"Your 2027 goals - {slot} report - {day.isoformat()}"

    if args.send:
        return send_email(subject, text, html_body)

    print(html_body if args.html else text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
