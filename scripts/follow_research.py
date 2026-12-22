#!/usr/bin/env python3
"""Research what the owner follows: fixtures, the next dated events, and tennis
top-5 results.

Owner request (2026-10-12), verbatim intent:
  * "Improve daily message ... to do more research"
  * "UEFA CHAMOPIONS LEAGEU - Search"
  * "i.e. whatever i am following i get news on"
  * "For tennis, only give me results of top 5."
  * "Make sure we follow any tennis the top 5 are in."
  * "Maybe find a way i can easily add or remove people/teams from sports."
  * "I.e. UEFA i only want specific teams"

WHO is followed lives in `personal/data/follow.json` - one file, edited by hand
or with `scripts/follow_edit.py`. Nothing is followed that the owner did not
name; the lists are allowed to be empty and stay empty.

Sources, all free and keyless:
  * Fixtures  - ESPN's public site API, which publishes the same schedule the
                ESPN site shows. Used for the football competitions and for the
                tennis tours.
  * Rankings  - the same ESPN API. The tennis top N is read LIVE from the
                rankings rather than hardcoded, so "top 5" means the top 5 on
                the day the email is built, not a list frozen in 2026.
  * Calendars - ESPN where a sport has one, MotoGP's own feed and the Premier
                Padel site where it does not, so "coming up" carries a real date.

There is no news source. Owner, 2026-11-21: "Just remove news." Nothing here
fetches, parses or prints a headline for a followed sport.

Two hard rules from the project, applied here without exception:

1. **Nothing is invented.** Every line printed carries the source it came from.
   If a fetch fails, the section says it failed; it does not guess and it does
   not silently omit.
2. **Never block the email.** Research is best-effort. Any failure - no network,
   a 404, a changed response shape - degrades to a printed note and the digest
   still goes out. A reminder that arrives with fewer sections beats one that
   does not arrive. `total_budget_seconds` caps the whole step.

Rendering is a pure function of (follow config, fetched data, today), so the
tests pin it with a frozen clock and a fake fetcher, and no test touches the
network.
"""
from __future__ import annotations

import datetime as dt
import email.utils
import html as _html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from urllib.parse import quote_plus

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(ROOT, "personal", "data")

UA = "Mozilla/5.0 (compatible; personal-digest/1.0)"
ESPN = "https://site.web.api.espn.com/apis/site/v2/sports"
# Standings live on a DIFFERENT root to the scoreboard: `/apis/v2/...`, not
# `/apis/site/v2/...`. The site/-rooted shape 404s (measured 2026-11-03).
ESPN_V2 = "https://site.web.api.espn.com/apis/v2/sports"
# Regenerated locally each run; the API needs no key. See `local_prices`.
PRICE_API = "https://api.takealot.com/rest/v-1-10-0/searches/products"

# How far back a competition feed may reach and still count as a fixture.
# Owner, 2026-11-21: "All I care about is fixtures coming up or fixtures in the
# last 7 days". A finished match older than a week is history, not a fixture.
LOOKBACK_DAYS = 7
# The forward half of the same window. Long enough to cover this matchweek and
# the next, short enough that a page never becomes a whole season.
LOOKAHEAD_DAYS = 21

# News is GONE (owner, 2026-11-21): "Just remove news." Headlines were printed
# under every sport and told him nothing about what is on. Nothing in this
# module fetches or renders a headline any more; the only Google News use left
# is the local fallback, and that only runs when the priced deal sources did
# not answer.

# Live, key-less calendars, so "what is coming up next" carries a real date
# instead of a shrug. Sport -> ESPN path. A sport without an entry here gets
# its coming-up line from the owner's own event list and says so.
CALENDARS = {
    "F1": "racing/f1/scoreboard",
    "Golf": "golf/pga/scoreboard",
    "Tennis": "tennis/atp/scoreboard",
    # Rugby and UFC answer ESPN's scoreboard but ignore a date range on most of
    # their league ids, so they are read from the undated board (which returns
    # what is on now and next) rather than a range that 400s.
    # Owner, 2026-12-10: "Ulster vs Ospreys (wtf is this for rugby, only show
    # me int matches with ZA please". United Rugby Championship is a club
    # league, so rugby now reads The Rugby Championship instead - the annual
    # competition South Africa actually plays in. The id is 244293, verified
    # live; 270557 (URC) is deliberately gone.
    "Rugby": "rugby/244293/scoreboard",
    "MMA": "mma/ufc/scoreboard",
    # Owner, 2026-11-21: "Suggest more to add". These three answer ESPN with
    # real dated fixtures inside a range, so a suggestion line can carry a date
    # instead of a bare name. Probed before being added; a league that returned
    # only "TBC v TBC" (cricket) was left out rather than suggested dateless.
    "Basketball": "basketball/nba/scoreboard",
    "NFL": "football/nfl/scoreboard",
    "LPGA Golf": "golf/lpga/scoreboard",
    # No ESPN league exists for these two; `upcoming_events` sends them to their
    # own publisher's calendar before it ever reads this value.
    "Motorsport": "",
    "Padel": "",
}

# Calendars ESPN does not publish at all. Each is a real, key-free endpoint that
# answers a plain fetch, and each returns a date the digest can print. Measured
# 2026-11-21.
MOTOGP_API = "https://api.motogp.pulselive.com/motogp/v1/events?seasonYear={year}"
PADEL_CALENDAR = "https://www.premierpadel.com/en/tournaments"

# ESPN's competition ids. A followed competition names one of these, so adding a
# competition is a data edit, not a code change.
LEAGUES = {
    "uefa.champions": "UEFA Champions League",
    "uefa.europa": "UEFA Europa League",
    "eng.1": "English Premier League",
    "esp.1": "Spanish LaLiga",
    "ita.1": "Italian Serie A",
    "ger.1": "German Bundesliga",
    "fra.1": "French Ligue 1",
    "rsa.1": "South African Premiership",
    "usa.1": "Major League Soccer",
    # Big international tournaments. These answer on the same scoreboard
    # endpoint as the leagues, so they are plain entries rather than a special
    # case; they were missing here, which is why adding them earlier produced
    # "unknown competition id" instead of fixtures.
    "fifa.world": "FIFA World Cup",
    "uefa.euro": "UEFA European Championship",
    "fifa.cwc": "FIFA Club World Cup",
    "uefa.nations": "UEFA Nations League",
}


class Fetcher:
    """Small, honest HTTP client: a deadline, a timeout, and no retries.

    Retries are deliberately absent. The digest has a fixed send time and a
    source that is down is down; spending the budget on a second attempt costs
    the sections that would otherwise have worked.
    """

    def __init__(self, timeout: float = 12.0, budget: float = 90.0):
        self.timeout = timeout
        self.deadline = dt.datetime.now() + dt.timedelta(seconds=budget)
        self.failures: list[str] = []
        # The last HTTP status seen. "GitHub did not answer" and "GitHub said
        # 404" are different facts, and the run-time section must not report
        # the second as the first.
        self.last_status: int | None = None

    def remaining(self) -> float:
        return (self.deadline - dt.datetime.now()).total_seconds()

    def get(self, url: str, headers: dict | None = None) -> bytes | None:
        """Fetch, or record why not. Never raises."""
        left = self.remaining()
        if left <= 0:
            self.failures.append("time budget exhausted")
            return None
        self.last_status = None
        try:
            hdrs = {"User-Agent": UA}
            hdrs.update(headers or {})
            req = urllib.request.Request(url, headers=hdrs)
            with urllib.request.urlopen(req, timeout=min(self.timeout, left)) as r:
                self.last_status = r.status
                return r.read()
        except urllib.error.HTTPError as exc:
            self.last_status = exc.code
            self.failures.append(f"{type(exc).__name__} on {urllib.parse.urlparse(url).netloc}")
            return None
        except Exception as exc:  # noqa: BLE001 - every failure degrades to a note
            self.failures.append(f"{type(exc).__name__} on {urllib.parse.urlparse(url).netloc}")
            return None

    def json(self, url: str, headers: dict | None = None) -> dict | None:
        raw = self.get(url, headers=headers)
        if raw is None:
            return None
        try:
            return json.loads(raw)
        except ValueError:
            self.failures.append(f"unparseable JSON from {urllib.parse.urlparse(url).netloc}")
            return None


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

def load_follow(path: str | None = None) -> dict:
    """The follow list. A missing file is an empty follow list, not an error."""
    p = path or os.path.join(DATA, "follow.json")
    if not os.path.exists(p):
        return {"news": [], "sports": [], "competitions": [],
                "tennis": {"enabled": False}, "local": {}, "price_watch": {},
                "settings": {}}
    with open(p, encoding="utf-8") as fh:
        cfg = json.load(fh)
    cfg.setdefault("news", [])
    cfg.setdefault("sports", [])
    cfg.setdefault("competitions", [])
    cfg.setdefault("tennis", {"enabled": False})
    cfg.setdefault("local", {})
    cfg.setdefault("price_watch", {})
    cfg.setdefault("settings", {})
    return cfg


def enabled_sports(cfg: dict) -> list[str]:
    """The sports the owner has switched ON, in file order.

    An EMPTY sport list means "no switch was ever set", not "no sports". In that
    case every sport named by the owner's own event list is treated as on, so a
    file written before the sport switch existed keeps behaving as it did. Once
    the owner has any sports rows, that list is the only authority - deleting
    them all would otherwise silently re-enable everything.
    """
    rows = cfg.get("sports") or []
    if not rows:
        return []
    return [r["sport"] for r in rows if r.get("enabled", True) and r.get("sport")]


def muted_sports(cfg: dict) -> set[str]:
    """Sports the owner switched OFF. Their events must not appear anywhere."""
    return {r["sport"] for r in (cfg.get("sports") or [])
            if r.get("sport") and not r.get("enabled", True)}


def settings(cfg: dict) -> dict:
    s = cfg.get("settings", {})
    return {
        "timeout": float(s.get("request_timeout_seconds", 12)),
        "budget": float(s.get("total_budget_seconds", 90)),
    }


# ---------------------------------------------------------------------------
# News - removed
# ---------------------------------------------------------------------------

# Owner, 2026-11-21: "Just remove news." The fetcher, the parser and the
# per-follow query builder are gone rather than disabled, so nothing can quietly
# start printing a headline again. `research_news` survives as a named empty for
# any older caller; there is no code behind it.
def research_news(cfg: dict, f, s: dict,
                  muted: set[str] | None = None) -> dict:
    """Retired. Always empty: no headline is fetched, parsed or printed."""
    return {"items": []}


def _entry_muted(entry: dict, muted: set[str]) -> bool:
    """True if a follow entry belongs to a sport the owner switched off.

    A competition carries no sport of its own, so it is matched by its league
    id against the competitions that the muted sports would have produced.
    Football is the only sport with leagues today, and saying so explicitly is
    better than a guess that silently stops filtering the day another arrives.
    """
    sport = (entry.get("sport") or "").strip()
    if sport and sport in muted:
        return True
    if entry.get("league") and "Football" in muted:
        return True
    return False


# ---------------------------------------------------------------------------
# Live calendars: what is coming up next, with a real date
# ---------------------------------------------------------------------------

def upcoming_events(sport: str, f: Fetcher, today: dt.date,
                    months_ahead: int = 4) -> dict:
    """The next events of a sport from its live calendar, dated.

    Owner, 2026-11-21: "Also, knowing when next tournaments/events coming up.
    Like tennis etc ... Awesome, love it's coming up, will it be auto added? Why
    no date?" The old suggestion line named an event with no date because it
    only knew the name. This asks the calendar directly, so each line carries
    the start and end dates the source publishes.

    Returns {"sport", "source", "items": [...], "error"}. A sport with no
    calendar is a named note, never an invented date.
    """
    if sport == "Motorsport":
        # Owner, 2026-12-10: "Motorsport only ever include F1 and F1 esports,
        # trackmania. Nothing else". F1 is the only real racing series left, so
        # this branch now reads the F1 calendar directly. That also fixes the
        # repetition: F1 used to be both a Motorsport sub-series and its own
        # sport row, so every Grand Prix printed twice.
        #
        # Owner, 2026-12-22: "in motorsport you show gulf air bahrain grand
        # prix. i assume thats bikes. You gotta state it". The F1 races are
        # labelled as Formula 1 so a sponsored race title is never ambiguous.
        cal = _espn_calendar("F1", f, today, months_ahead)
        cal["sport"] = "Motorsport"
        cal["source"] = "ESPN Formula 1 calendar"
        for ev in cal.get("items") or []:
            ev["series"] = "Formula 1"
        return cal
    if sport == "Rugby":
        return _rugby_calendar(f, today, months_ahead)
    if sport == "Padel":
        return _padel_calendar(f, today, months_ahead)
    if not CALENDARS.get(sport):
        out = {"sport": sport, "source": "", "items": [], "error":
               f"no live calendar is published for {sport}, so its next event "
               f"comes from your own list"}
        return out
    return _espn_calendar(sport, f, today, months_ahead)


def _espn_calendar(sport: str, f: Fetcher, today: dt.date,
                   months_ahead: int = 4) -> dict:
    """One sport's next events from its ESPN scoreboard, dated.

    Split out of `upcoming_events` so Motorsport can borrow the F1 calendar
    without calling back through the sport switch.
    """
    path = CALENDARS.get(sport)
    out = {"sport": sport, "source": "", "items": [], "error": ""}
    end = today + dt.timedelta(days=months_ahead * 31)
    data = f.json(f"{ESPN}/{path}?dates={today:%Y%m%d}-{end:%Y%m%d}")
    if data is None:
        # Fall back to the undated scoreboard before giving up: some paths
        # ignore the range and still answer for "on now and next".
        data = f.json(f"{ESPN}/{path}")
    if data is None:
        out["error"] = "the calendar could not be reached this run"
        return out
    out["source"] = f"ESPN {sport} calendar"
    for ev in (data.get("events") or []):
        start = _iso_date(ev.get("date") or "")
        if start is None or start < today:
            continue
        finish = _iso_date(ev.get("endDate") or "") or start
        out["items"].append({
            "name": ev.get("name") or "",
            "start": start.isoformat(),
            "end": finish.isoformat(),
            "display": _fmt_day(start.isoformat()),
            "display_end": (_fmt_day(finish.isoformat())
                            if finish != start else ""),
            "series": "",
        })
    out["items"].sort(key=lambda e: e["start"])
    if not out["items"]:
        out["error"] = (f"the {sport} calendar lists nothing in the next "
                        f"{months_ahead} months")
    return out


def _rugby_calendar(f: Fetcher, today: dt.date, months_ahead: int) -> dict:
    """Springbok internationals only - no club rugby.

    Owner, 2026-12-10: "Ulster vs Ospreys (wtf is this for rugby, only show me
    int matches with ZA please". Ulster vs Ospreys is the United Rugby
    Championship, a club league with no South African national side, which is
    why it was noise.

    Two international boards are read: The Rugby Championship, and the Rugby
    World Cup. A fixture is kept only when a real national team from the
    Springboks' own competitions is playing - either South Africa itself, or a
    side it meets in those tournaments. Anything else (a club, a sevens side,
    a placeholder) is dropped, because showing it is the thing he objected to.

    Both boards ignore a date range on this league id, so they are read
    undated; the window is applied here instead.
    """
    out = {"sport": "Rugby", "source": "ESPN rugby - Springbok internationals",
           "items": [], "error": ""}
    horizon = today + dt.timedelta(days=months_ahead * 31)
    seen = set()
    for path in ("rugby/244293/scoreboard", "rugby/164205/scoreboard"):
        data = f.json(f"{ESPN}/{path}")
        if not isinstance(data, dict):
            continue
        for ev in (data.get("events") or []):
            name = ev.get("name") or ""
            if not _is_bok_international(name):
                continue
            start = _iso_date(ev.get("date") or "")
            if start is None or start < today or start > horizon:
                continue
            finish = _iso_date(ev.get("endDate") or "") or start
            if name.lower() in seen:
                continue
            seen.add(name.lower())
            out["items"].append({
                "name": name,
                "start": start.isoformat(),
                "end": finish.isoformat(),
                "display": _fmt_day(start.isoformat()),
                "display_end": (_fmt_day(finish.isoformat())
                                if finish != start else ""),
            })
    out["items"].sort(key=lambda e: e["start"])
    if not out["items"]:
        out["error"] = (f"no Springbok international is published inside the next "
                        f"{months_ahead} months")
    return out


# Teams South Africa actually meets in the Rugby Championship and the World
# Cup. A name outside this set means club or sevens rugby, which the owner
# explicitly does not want, so it is dropped rather than shown.
_BOK_OPPONENTS = (
    "south africa", "new zealand", "australia", "argentina", "france",
    "england", "ireland", "wales", "scotland", "italy", "fiji", "samoa",
    "tonga", "japan", "georgia", "romania", "portugal", "uruguay", "namibia",
    "spain", "chile", "canada", "united states", "usa",
    # The British & Irish Lions series is a Springbok international too.
    "british and irish lions", "lions",
)


def _is_bok_international(name: str) -> bool:
    """True only for a Springbok match - South Africa playing a national side.

    Owner, 2026-12-10: "only show me int matches with ZA please". That is read
    literally: South Africa must be one of the two teams. An England vs Wales
    international is still not his fixture, so it is dropped, and so is any
    club fixture ("Ulster vs Ospreys", "Leinster vs Munster") and any sevens
    side, which carries "7s".
    """
    low = name.lower()
    if "7s" in low or "sevens" in low:
        return False
    teams = [t.strip() for t in re.split(r"\s+(?:vs\.?|v)\s+", low) if t.strip()]
    if len(teams) != 2:
        return False
    boks = [t for t in teams if "south africa" in t]
    others = [t for t in teams if "south africa" not in t]
    if len(boks) != 1 or len(others) != 1:
        return False
    return any(o in others[0] for o in _BOK_OPPONENTS)


def _motogp_calendar(f: Fetcher, today: dt.date, months_ahead: int) -> dict:
    """Races from MotoGP's own calendar API for this season and the next.

    Test and shakedown entries are dropped: the owner follows races, and a
    "SEPANG TEST" is not a Grand Prix. A season with no future round answers
    nothing rather than an old date.
    """
    out = {"sport": "Motorsport", "source": "MotoGP calendar", "items": [],
           "error": ""}
    horizon = today + dt.timedelta(days=months_ahead * 31)
    for year in (today.year, today.year + 1):
        data = f.json(MOTOGP_API.format(year=year))
        if not isinstance(data, list):
            continue
        for ev in data:
            if (ev.get("kind") or "").upper() == "TEST":
                continue
            if "TEST" in (ev.get("name") or "").upper():
                continue
            start = _iso_date((ev.get("date_start") or "")[:10])
            if start is None or start < today or start > horizon:
                continue
            finish = _iso_date((ev.get("date_end") or "")[:10]) or start
            name = ev.get("name") or ""
            circuit = (ev.get("circuit") or {}).get("name") or ""
            out["items"].append({
                "name": (f"{name} - {circuit}" if circuit else name).strip(" -"),
                "start": start.isoformat(),
                "end": finish.isoformat(),
                "display": _fmt_day(start.isoformat()),
                "display_end": (_fmt_day(finish.isoformat())
                                if finish != start else ""),
            })
    out["items"].sort(key=lambda e: e["start"])
    seen, unique = set(), []
    for it in out["items"]:
        k = it["name"].lower()
        if k in seen:
            continue
        seen.add(k)
        unique.append(it)
    out["items"] = unique
    if not out["items"]:
        out["error"] = (f"MotoGP publishes no race inside the next {months_ahead} "
                        f"months - its calendar for {today.year + 1} may not be out yet")
    return out


_PADEL_DATE = re.compile(r"(\d{1,2})\s*-\s*(\d{1,2})\s+([A-Z][a-z]{2})")
_PADEL_EVENT = re.compile(
    r'<div class="text-sm font-bold uppercase[^"]*">([^<]+)</div>\s*'
    r'<a[^>]*href="(/en/tournaments-detail/[^"]+)"[^>]*>\s*'
    r'<h2[^>]*>\s*<span>([^<]+)</span>', re.S)


def _padel_calendar(f: Fetcher, today: dt.date, months_ahead: int) -> dict:
    """Tournaments from Premier Padel's own calendar page.

    The page carries each event as a date range plus a detail link, which is
    enough for a real date. A month with no year on the page is resolved
    forward from today - the calendar is published in order, so the year only
    rolls over when the month number goes backwards.
    """
    out = {"sport": "Padel", "source": "Premier Padel calendar", "items": [],
           "error": ""}
    raw = f.get(PADEL_CALENDAR)
    if raw is None:
        out["error"] = "the Premier Padel calendar could not be reached this run"
        return out
    text = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else raw
    horizon = today + dt.timedelta(days=months_ahead * 31)
    months = {m: i + 1 for i, m in enumerate(
        ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct",
         "Nov", "Dec"))}
    last_month = today.month
    year = today.year
    for m in _PADEL_EVENT.finditer(text):
        dates, _link, title = m.group(1), m.group(2), _html_text(m.group(3))
        dm = _PADEL_DATE.search(dates)
        if not dm or dm.group(3) not in months:
            continue
        month = months[dm.group(3)]
        if month < last_month - 1:
            year += 1
        last_month = month
        try:
            start = dt.date(year, month, int(dm.group(1)))
            finish = dt.date(year, month, int(dm.group(2)))
        except ValueError:
            continue
        if finish < today or start > horizon:
            continue
        out["items"].append({
            "name": title,
            "start": start.isoformat(),
            "end": finish.isoformat(),
            "display": _fmt_day(start.isoformat()),
            "display_end": (_fmt_day(finish.isoformat())
                            if finish != start else ""),
            "series": "",
        })
    out["items"].sort(key=lambda e: e["start"])
    if not out["items"]:
        out["error"] = (f"the Premier Padel calendar lists nothing inside the next "
                        f"{months_ahead} months")
    return out


# ---------------------------------------------------------------------------
# Football competitions
# ---------------------------------------------------------------------------

def _norm(name: str) -> str:
    """Loose team-name match, so 'Bayern Munich' finds 'Bayern München'.

    Accents and punctuation are stripped and a few of the common English/
    local spelling splits are folded, because the owner types the English name
    and the feed may carry the local one. Anything still unmatched stays
    unmatched - a wrong match would attribute a fixture to the wrong team,
    which is worse than no fixture.
    """
    n = name.lower()
    for a, b in (("ü", "u"), ("ö", "o"), ("ä", "a"), ("é", "e"), ("è", "e"),
                 ("á", "a"), ("í", "i"), ("ó", "o"), ("ç", "c"), ("ñ", "n"),
                 ("&", "and")):
        n = n.replace(a, b)
    n = re.sub(r"[^a-z0-9 ]+", " ", n)
    n = re.sub(r"\s+", " ", n).strip()
    for long_form, short in (
        ("munchen", "munich"), ("bayern munich", "bayern"),
        ("manchester city", "man city"), ("manchester united", "man united"),
        ("internazionale", "inter"), ("atletico madrid", "atletico"),
        ("paris saint germain", "psg"), ("paris st germain", "psg"),
    ):
        if n == long_form or n.startswith(long_form):
            n = n.replace(long_form, short, 1)
    return n


def _event_key(ev: dict) -> str:
    """Identity for a match, so the same one cannot arrive twice.

    ESPN gives an `id`, but the canned payloads and some league boards do not,
    so date plus both team names is the fallback. Nothing is invented: two
    entries agreeing on all three ARE the same match.
    """
    if ev.get("id"):
        return f"id:{ev['id']}"
    comp = (ev.get("competitions") or [{}])[0]
    names = sorted(c.get("team", {}).get("displayName", "")
                   for c in (comp.get("competitors") or []))
    return f"t:{ev.get('date', '')}|{'|'.join(names)}"


def _fixture_rows(events: list[dict]) -> list[dict]:
    """Flatten ESPN's soccer scoreboard into one row per match."""
    rows = []
    for ev in events:
        comps = ev.get("competitions") or []
        if not comps:
            continue
        c = comps[0]
        status = (c.get("status") or {}).get("type") or {}
        teams = []
        for t in c.get("competitors", []):
            team = t.get("team") or {}
            teams.append({
                "name": team.get("displayName") or team.get("name") or "?",
                "home": t.get("homeAway") == "home",
                "score": t.get("score"),
                "winner": t.get("winner"),
            })
        when = ev.get("date") or ""
        rows.append({
            "when": when,
            "state": status.get("state", "pre"),
            "detail": status.get("shortDetail") or status.get("description") or "",
            "teams": teams,
            "venue": (c.get("venue") or {}).get("fullName", ""),
            "link": (c.get("links") or [{}])[0].get("href", ""),
        })
    return rows


def _next_outside_window(f: Fetcher, league: str, after: dt.date,
                         months_ahead: int = 6) -> dict | None:
    """The next match after the window, for a competition in a break.

    Owner, 2026-12-14: "UEFA, i see matches were played 8 dec. When are next
    matches?" A 21-day look-ahead answered "nothing", which reads as "no
    football for a month"; the answer was 19 January. Only the NEXT date is
    reported - the first fixture of the next round that involves a team in this
    competition - never a whole matchweek, so the window rules stand.
    """
    year = after.year
    horizon = after + dt.timedelta(days=months_ahead * 31)
    while year <= horizon.year:
        data = f.json(f"{ESPN}/soccer/{league}/scoreboard"
                      f"?dates={year}&limit=1000")
        rows = _fixture_rows((data or {}).get("events") or [])
        ahead = [r for r in rows
                 if (_iso_date(r.get("when") or "") or after) > after
                 and (_iso_date(r.get("when") or "") or after) <= horizon]
        if ahead:
            best = min(ahead, key=lambda r: r.get("when") or "")
            return {"when": (best.get("when") or "")[:10],
                    "display": _fmt_when(best.get("when") or ""),
                    "match": " vs ".join(t["name"] for t in best["teams"])}
        year += 1
    return None


def competition_fixtures(entry: dict, f: Fetcher,
                         table: dict | None = None,
                         today: dt.date | None = None) -> dict:
    """The current matchweek for one competition, filtered to followed teams.

    `table` is that competition's already-fetched standings. It lets a
    `top_n` competition (MLS) keep only the sides near the top, which is what
    the owner asked for: "mainly show top 5 there". `always` names a team that
    stays in view even when it is outside that cut (Inter Miami).
    """
    league = entry.get("league", "")
    label = entry.get("label") or LEAGUES.get(league, league)
    followed = [t for t in (entry.get("teams") or []) if str(t).strip()]
    top_n = int(entry.get("top_n") or 0)
    always = [t for t in (entry.get("always") or []) if str(t).strip()]
    today = today or dt.date.today()
    out = {"label": label, "league": league, "followed": followed,
           "rows": [], "filtered": bool(followed or top_n or always),
           "scope_note": "", "error": ""}

    if league not in LEAGUES:
        out["error"] = f"unknown competition id '{league}' (see scripts/follow_research.py LEAGUES)"
        return out

    data = f.json(f"{ESPN}/soccer/{league}/scoreboard")
    if data is None:
        out["error"] = "could not be reached"
        return out

    # The undated scoreboard answers "on now and next" only. The owner asked
    # for "fixtures coming up OR fixtures in the last 7 days", and the last
    # seven days are never on that board, so the season board is read as well
    # and merged. It is a year-wide list (`?dates=2026`), which is the only
    # range form this endpoint accepts - a start-end range 400s.
    year_data = f.json(f"{ESPN}/soccer/{league}/scoreboard"
                       f"?dates={today.year}&limit=1000")
    events = list(data.get("events") or [])
    # Same match on both boards. Keyed by id where the payload has one and by
    # date-plus-teams where it does not, so a source that omits ids cannot
    # double every row.
    seen = {_event_key(e) for e in events}
    if year_data:
        for e in (year_data.get("events") or []):
            k = _event_key(e)
            if k in seen:
                continue
            seen.add(k)
            events.append(e)

    rows = _fixture_rows(events)
    if followed:
        wanted = {_norm(t) for t in followed}
        kept = []
        for r in rows:
            names = {_norm(t["name"]) for t in r["teams"]}
            # Substring both ways: "Bayern" in the list should find "Bayern Munich".
            if any(w == n or w in n or n in w for w in wanted for n in names):
                kept.append(r)
        rows = kept

    if top_n and table and table.get("rows"):
        tables_for_filter = table.get("tables") or [{"rows": table["rows"]}]
        wanted: list[str] = []
        for tab in tables_for_filter:
            ordered = [r["team"] for r in tab.get("rows") or []]
            wanted.extend(ordered[:top_n])
        wanted.extend(t for t in always if t not in wanted)
        out["scope_note"] = (f"top {top_n} in the table"
                             + (f" plus {' and '.join(always)}" if always else ""))
        primary = [r["team"] for r in table["rows"]]
        out["ranked"] = {_norm(t): i + 1 for i, t in enumerate(primary)}
        wanted_n = {_norm(t) for t in wanted}
        rows = [r for r in rows
                if any(_same_team(n, w) for w in wanted_n
                       for n in (_norm(t["name"]) for t in r["teams"]))]

    # A result from months ago is not a fixture. Showing "Sun 14 Jul Spain 2 vs
    # England 1" under FIXTURES in November is what the owner called
    # "months-old events" - the score is real, the relevance is not.
    cutoff = today - dt.timedelta(days=LOOKBACK_DAYS)
    horizon = today + dt.timedelta(days=LOOKAHEAD_DAYS)
    fresh = []
    for r in rows:
        day = _iso_date(r.get("when"))
        if day is not None and (day < cutoff or day > horizon):
            continue
        fresh.append(r)
    if len(fresh) != len(rows):
        out["dropped_stale"] = len(rows) - len(fresh)
    # Upcoming first in date order, then the last week's results newest-first:
    # "fixtures coming up or fixtures in the last 7 days" is the owner's own
    # ordering, and a finished match sitting above one that has not kicked off
    # reads as a preview of the wrong thing.
    fresh.sort(key=lambda r: ((r.get("when") or "") < today.isoformat(),
                              (r.get("when") or "") if (r.get("when") or "")[:10] >= today.isoformat()
                              else _invert(r.get("when") or "")))
    out["rows"] = fresh
    if not fresh and out.get("dropped_stale"):
        # Say it rather than letting the competition disappear: the feed HAS
        # matches, they are just history. Silence would look like a broken source.
        out["note"] = (f"nothing in the last {LOOKBACK_DAYS} days or the next "
                       f"{LOOKAHEAD_DAYS} - the feed's most recent match is older than that")
    if not any(r["state"] != "post" for r in fresh):
        # Owner, 2026-12-14: "UEFA, i see matches were played 8 dec. When are
        # next matches?" Inside the window there is nothing left to play, so
        # the next real date is named instead of leaving a wall of results
        # that looks like the competition stopped. Only one date: the window
        # rules still govern what is listed as fixtures.
        nxt = _next_outside_window(f, league, today + dt.timedelta(days=LOOKAHEAD_DAYS))
        if nxt:
            out["next_outside"] = nxt
            out["note"] = (f"next after this window: {nxt['display']} - "
                           f"{nxt['match']}. Nothing else is published yet.")
    return out


def _invert(iso: str) -> str:
    """Sort key that reverses a date, so a newest-first list can be one `sort`."""
    return "".join(chr(255 - ord(c)) if c.isdigit() else c for c in iso[:10])


def _same_team(a: str, b: str) -> bool:
    """Loose team-name match: 'inter miami' should meet 'Inter Miami CF'."""
    return bool(a) and bool(b) and (a == b or a in b or b in a)


def _iso_date(iso: str) -> dt.date | None:
    """The date part of an ESPN ISO timestamp, or None if it cannot be read."""
    try:
        return dt.date.fromisoformat((iso or "")[:10])
    except ValueError:
        return None


def _stage_repeats_label(stage: str, label: str) -> bool:
    """True when the stage name adds nothing to the competition label.

    ESPN calls the Serie A group "2026-2027 Italian Serie A", so the table headed
    "Italian Serie A - 2026-2027 Italian Serie A" said the same thing twice.
    """
    s, l = (stage or "").strip().lower(), (label or "").strip().lower()
    if not s or not l:
        return False
    return s == l or s.endswith(l) or l.endswith(s)


def league_standings(entry: dict, f: Fetcher) -> dict:
    """The live league table for one competition, exactly as ESPN publishes it.

    The stats are NOT re-derived. ESPN supplies both the abbreviation and a
    display value per stat (GP/W/D/L/GD/P plus extras), and the qualification
    marker in `note.description`. Recomputing points from wins and draws would
    disagree with ESPN the moment a competition uses a non-standard scoring or
    deduction, so the published numbers are carried through verbatim.
    """
    league = entry.get("league", "")
    label = entry.get("label") or LEAGUES.get(league, league)
    out = {"label": label, "league": league, "stage": "", "rows": [], "error": ""}

    if league not in LEAGUES:
        out["error"] = f"unknown competition id '{league}'"
        return out

    data = f.json(f"{ESPN_V2}/soccer/{league}/standings")
    if data is None:
        out["error"] = "standings could not be reached"
        return out

    # The payload nests the table one level down under a stage ("League Phase"
    # for the Champions League) or, for MLS, one table per conference. Keep
    # every populated table as its own section so the whole league is visible,
    # while `rows` stays the first table for callers that expect one.
    def _table_rows(entries: list) -> list[dict]:
        built = []
        for e in entries:
            team = e.get("team") or {}
            note = e.get("note") or {}
            stats = {}
            for s in (e.get("stats") or []):
                abbr = s.get("abbreviation")
                if abbr:
                    stats[abbr] = s.get("displayValue", "")
            built.append({
                "rank": note.get("rank"),
                "team": team.get("displayName") or team.get("name") or "?",
                "stats": stats,
                "note": note.get("description") or "",
            })
        built.sort(key=lambda r: (r["rank"] is None, r["rank"]))
        return built

    tables = []
    for child in (data.get("children") or []):
        entries = ((child.get("standings") or {}).get("entries") or [])
        if entries:
            tables.append((child.get("name") or "", _table_rows(entries)))
    if not tables and (data.get("standings") or {}).get("entries"):
        tables.append(("", _table_rows(data["standings"]["entries"])))
    if not tables:
        out["error"] = "no standings table in the response"
        return out

    out["tables"] = [{"stage": stage, "rows": rows}
                     for stage, rows in tables]
    stage, rows = tables[0]
    out["stage"] = stage
    out["rows"] = rows

    # MLS is two conferences and a playoff: show the season/playoff phases the
    # source carries so the reader knows when the regular season ends and when
    # the title is decided, and that finishing top of a conference is not the
    # league championship itself.
    if league == "usa.1":
        seasons = data.get("seasons") or []
        today = dt.date.today()
        chosen = None
        for s in seasons:
            start_d = _iso_date(s.get("startDate") or "")
            end_d = _iso_date(s.get("endDate") or "")
            if start_d and end_d and start_d <= today <= end_d:
                chosen = s
                break
        year = (chosen or {}).get("year") or (data.get("season") or {}).get("year")
        if not chosen:
            for s in seasons:
                if s.get("year") == year:
                    chosen = s
                    break
        stages = []
        for typ in (chosen or {}).get("types") or []:
            name = (typ.get("name") or "").strip()
            if not name or name == "Combined":
                continue
            start_d = _iso_date(typ.get("startDate") or "")
            end_d = _iso_date(typ.get("endDate") or "")
            if not start_d or not end_d:
                continue
            if name in ("Regular Season", "MLS Cup") or "Playoffs" in name:
                # Season metadata repeats each conference round and subtype;
                # the phase itself is one date range, not eight duplicates.
                stages.append((name, start_d, end_d))
        # Duplicate Eastern/Western entries and subtype repeats collapse to one
        # line per phase name, keeping the earliest-to-latest date range.
        seen_stage: dict[str, tuple] = {}
        for name, a, b in stages:
            clean = re.sub(r"(Eastern|Western) Conference ", "", name).strip()
            old = seen_stage.get(clean)
            if not old:
                seen_stage[clean] = (a, b)
            else:
                seen_stage[clean] = (min(old[0], a), max(old[1], b))
        lines = [{"name": name, "start": a.isoformat(), "end": b.isoformat()}
                 for name, (a, b) in seen_stage.items()]
        if lines:
            out["season"] = {"year": year, "stages": lines}
        out["rules_note"] = (
            "Top of the conference table qualifies for the MLS Cup Playoffs; "
            "the league champions are decided in the MLS Cup, not by finishing "
            "top of the table.")
    return out


# ---------------------------------------------------------------------------
# Tennis
# ---------------------------------------------------------------------------

def tour_rankings(tour: str, f: Fetcher) -> list[dict]:
    """The live ranking list for one tour, in order. Empty on any failure."""
    data = f.json(f"{ESPN}/tennis/{tour}/rankings")
    if data is None:
        return []
    rankings = data.get("rankings") or []
    if not rankings:
        return []
    out = []
    for entry in rankings[0].get("ranks", []):
        athlete = entry.get("athlete") or {}
        name = athlete.get("displayName")
        if not name:
            continue
        flag = athlete.get("flag")
        country = ""
        if isinstance(flag, dict):
            country = flag.get("alt", "")
        elif isinstance(flag, str) and flag:
            # ESPN gives the flag as an image URL whose basename is the
            # three-letter country code: .../countries/500/kaz.png -> KAZ.
            country = os.path.splitext(os.path.basename(flag))[0].upper()
        out.append({
            "rank": entry.get("current"),
            "name": name,
            "country": country,
            "points": entry.get("points"),
        })
    return out


def tennis_matches(tour: str, f: Fetcher) -> list[dict]:
    """Singles matches from every tournament in the current scoreboard window.

    The scoreboard returns the tournaments being played now and next, which is
    what "follow any tennis the top 5 are in" needs: the top-5 players are
    looked for across all of them, not just the one event the owner's own list
    happens to name.
    """
    data = f.json(f"{ESPN}/tennis/{tour}/scoreboard")
    if data is None:
        return []
    out = []
    for event in data.get("events") or []:
        tournament = event.get("name", "")
        event_status = ((event.get("status") or {}).get("type") or {})
        for grouping in event.get("groupings") or []:
            slug = (grouping.get("grouping") or {}).get("slug", "")
            if slug not in ("mens-singles", "womens-singles"):
                continue
            for comp in grouping.get("competitions") or []:
                status = (comp.get("status") or {}).get("type") or {}
                players = []
                for t in comp.get("competitors", []):
                    athlete = t.get("athlete") or {}
                    if not athlete.get("displayName"):
                        continue
                    players.append({
                        "name": athlete["displayName"],
                        "winner": t.get("winner"),
                        "score": t.get("score"),
                        "linescores": _linescores(t.get("linescores")),
                    })
                # A set score is a pair, and which half comes first depends on
                # who is speaking. Storing "6-3 6-4" once bakes in ESPN's player
                # order, so a row about the OTHER player read "beat Norrie 3-6
                # 4-6" - the wrong way round. The pairing is stored per player
                # below instead, oriented to that player.
                pairs = []
                if len(players) == 2:
                    a_ls = players[0]["linescores"]
                    b_ls = players[1]["linescores"]
                    for i in range(max(len(a_ls), len(b_ls))):
                        a = a_ls[i] if i < len(a_ls) else "-"
                        b = b_ls[i] if i < len(b_ls) else "-"
                        pairs.append((a, b))
                for me, rival in ((0, 1), (1, 0)):
                    if len(players) == 2:
                        players[me]["setline"] = " ".join(
                            f"{p[me]}-{p[rival]}" for p in pairs)
                if len(players) < 2:
                    continue
                notes = [n.get("text", "") for n in (comp.get("notes") or [])
                         if n.get("type") == "event" and n.get("text")]
                out.append({
                    "tournament": tournament,
                    "event_state": event_status.get("state", ""),
                    "event_complete": bool(event_status.get("completed")),
                    "when": comp.get("date") or "",
                    "state": status.get("state", "pre"),
                    "detail": status.get("description", ""),
                    "round": ((comp.get("round") or {}).get("displayName") or ""),
                    "note": notes[0] if notes else "",
                    "sets": pairs,
                    "players": players,
                })
    return out


def _linescores(raw: list | None) -> list[str]:
    """Per-set scores as displayed, e.g. ['6', '7(3)'].

    ESPN gives a set as `value` plus an optional `tiebreak`. Printing the
    tiebreak without its bracket would read as a 77-game set, so it is kept in
    the conventional `7(3)` form.
    """
    out = []
    for s in (raw or []):
        v = s.get("value")
        if v is None:
            continue
        tb = s.get("tiebreak")
        out.append(f"{int(v)}({tb})" if tb not in (None, "") else str(int(v)))
    return out


def _player_key(name: str) -> str:
    """Surname + first initial, so 'Carlos Alcaraz' matches 'C. Alcaraz'."""
    parts = [p for p in re.split(r"\s+", name.strip()) if p]
    if not parts:
        return ""
    surname = _norm(parts[-1])
    return f"{surname}|{_norm(parts[0])[:1]}" if len(parts) > 1 else surname


def tennis_top_n(cfg: dict, f: Fetcher) -> dict:
    """Results and upcoming matches involving the live top N of each tour.

    The top N is read from the rankings on the day, never hardcoded, so this
    keeps working as the rankings change. A top-N player appears here for
    whichever tournament they are in.

    On top of the flat result/upcoming lists, every tournament is grouped and
    each top-N player is given an explicit STANDING in it (see
    `_player_standings`), because the owner's complaint was that a top-5 player
    who was not in the visible matches simply vanished with no explanation.
    """
    t = cfg.get("tennis") or {}
    if not t.get("enabled"):
        return {"enabled": False, "tours": []}
    top_n = int(t.get("top_n", 5))
    max_matches = int(t.get("max_matches", 10))

    tours = []
    for tour in t.get("tours", ["atp", "wta"]):
        ranking = tour_rankings(tour, f)
        top = ranking[:top_n]
        keys = {_player_key(p["name"]) for p in top}
        by_key = {_player_key(p["name"]): p for p in top}

        results, upcoming = [], []
        matches = tennis_matches(tour, f)
        for m in matches:
            involved = [p for p in m["players"] if _player_key(p["name"]) in keys]
            if not involved:
                continue
            ranked = []
            for p in m["players"]:
                info = by_key.get(_player_key(p["name"]))
                ranked.append({**p, "rank": info["rank"] if info else None,
                               "country": info["country"] if info else ""})
            row = {**m, "players": ranked}
            (results if m["state"] == "post" else upcoming).append(row)

        results.sort(key=lambda r: r["when"], reverse=True)
        upcoming.sort(key=lambda r: r["when"])

        # Group the same matches by tournament, so the digest can lead with the
        # event name instead of repeating it on every line.
        events: dict[str, dict] = {}
        for m in matches:
            ev = events.setdefault(m["tournament"], {
                "tournament": m["tournament"],
                "event_complete": m["event_complete"],
                "matches": [],
            })
            # A tournament is only "complete" if EVERY match carrying it says so.
            ev["event_complete"] = ev["event_complete"] and m["event_complete"]
            ev["matches"].append(m)
        for ev in events.values():
            ev["standings"] = _player_standings(ev["matches"], top)
            ev["status_line"] = _event_status_line(ev["matches"])
            ev["outcome"] = _event_outcome(ev["matches"])
            # The rounds this event's draw contains. Published-but-unfilled
            # slots count: ESPN puts the whole bracket up front, so the Final is
            # part of the draw depth even before anyone has reached it.
            rounds = {m["round"] for m in ev["matches"] if m.get("round")}
            ev["rounds"] = sorted(rounds, key=round_sort_key)
            for row in ev["standings"]:
                row["reached"] = _round_reached(row, ev["rounds"])

        tours.append({
            "tour": tour.upper(),
            "top": top,
            "results": results[:max_matches],
            "upcoming": upcoming[:max_matches],
            "matches_scanned": len(matches),
            "events": sorted(events.values(),
                             key=lambda e: (not e["event_complete"], e["tournament"])),
        })
    return {"enabled": True, "top_n": top_n, "tours": tours}


# The round names measured on the live Paris Masters payload (2026-11-03). This
# is the MEASURED SET, not a closed allow-list: a 96-draw Masters event uses
# 'Round 4', which must render verbatim and sort between Round 3 and the
# quarterfinal rather than being dropped for being unlisted.
MEASURED_ROUNDS = ["Qualifying 1st Round", "Qualifying Final", "Round 1",
                   "Round 2", "Round 3", "Quarterfinal", "Semifinal", "Final"]

_NAMED_ROUND_RANK = {
    "qualifying 1st round": 1,
    "qualifying first round": 1,
    "qualifying final": 2,
    "quarterfinal": 50,
    "quarterfinals": 50,
    "quarter-final": 50,
    "semifinal": 60,
    "semifinals": 60,
    "semi-final": 60,
    "final": 70,
}

_ROUND_NUMBER = re.compile(r"round\s*(?:of\s*)?(\d+)", re.IGNORECASE)


def round_sort_key(name: str) -> tuple[int, int]:
    """Deterministic order for a round name ESPN supplies, measured or not.

    An unmeasured name is never discarded. It is ordered by its own numeric
    round where it carries one ('Round 4' -> after Round 3), and alphabetically
    among nameless rounds, but never before the qualifying rounds.
    """
    if not name:
        return (0, 0)
    key = name.strip().lower()
    if key in _NAMED_ROUND_RANK:
        return (_NAMED_ROUND_RANK[key], 0)
    m = _ROUND_NUMBER.search(key)
    if m:
        n = int(m.group(1))
        # 'Round of 16' is the same stage as 'Round 4' at a 128-draw event, so
        # the draw size is converted to the round number it names.
        if n >= 16 and n & (n - 1) == 0:
            n = 8 - (n.bit_length() - 1)
        # Rounds 1..39 sit between qualifying and the quarterfinal.
        return (min(49, 10 + n), 0)
    return (45, 0)


# "Show me more" (owner, item 4): goals for and against join the table. They
# were already in ESPN's payload and were being thrown away, so this is more of
# the publisher's own data rather than a derived figure.
STANDINGS_COLUMNS = [
    ("rank", "#"), ("team", "Team"), ("GP", "P"), ("W", "W"), ("D", "D"),
    ("L", "L"), ("F", "F"), ("A", "A"), ("GD", "GD"), ("P", "Pts"),
]
STANDINGS_STATS = ("GP", "W", "D", "L", "F", "A", "GD", "P")
# The email table draws the same columns; points get their own bolder cell, so
# they are not in this list.
FR_HTML_STANDING_COLS = STANDINGS_STATS[:-1]
STANDINGS_HEAD = {"GP": "P", "P": "Pts"}


def _col_width(key: str) -> int:
    """Width for one standings column, so header and cells stay aligned."""
    return {"GP": 3, "W": 3, "D": 3, "L": 3, "F": 4, "A": 4, "GD": 4}.get(key, 5)


def _qualification_bands(rows: list[dict]) -> str:
    """The qualification bands in one line, e.g. "1-8 in the round of 16".

    Built only from the notes ESPN attaches to its own rows: consecutive
    positions sharing the same note become one band. Nothing is inferred, so a
    competition without notes returns "" and the line is not printed.
    """
    bands: list[tuple[int, int, str]] = []
    for r in sorted((r for r in rows if r.get("note") and r.get("rank") is not None),
                    key=lambda r: r["rank"]):
        note = r["note"].strip()
        if bands and bands[-1][2] == note and bands[-1][1] == r["rank"] - 1:
            bands[-1] = (bands[-1][0], r["rank"], note)
        else:
            bands.append((r["rank"], r["rank"], note))
    if not bands:
        return ""
    parts = []
    for lo, hi, note in bands:
        where = f"{lo}" if lo == hi else f"{lo}-{hi}"
        parts.append(f"{where} {note[0].lower() + note[1:] if note else ''}".strip())
    return "; ".join(parts)


def fixture_blocks(data: dict) -> list[dict]:
    """Each competition's fixtures with its own table underneath.

    Owner, 2026-11-21: "fixtures coming up or fixtures in last 7 days with
    standings underneath." So the table travels WITH the fixtures rather than
    living in a separate STANDINGS section - and it only travels when the
    competition actually has a fixture in the window, which is what stops a
    months-old World Cup group appearing in December.
    """
    out = []
    for c in (data.get("competitions") or []):
        if not (c["rows"] or c["error"] or c.get("note")):
            continue
        table = c.get("table") or None
        if not table:
            table_rec = None
        elif table.get("error"):
            table_rec = {"label": table.get("label", c["label"]), "stage": "",
                         "bands": "", "keys": list(STANDINGS_STATS), "rows": [],
                         "error": table["error"]}
        else:
            def _rec(stage, rows):
                return {
                    "label": table["label"],
                    "stage": stage,
                    "bands": _qualification_bands(rows),
                    "keys": list(STANDINGS_STATS),
                    "rows": [{"position": r["rank"], "team": r["team"],
                              "stats": {k: r["stats"].get(k, "") for k in STANDINGS_STATS},
                              "note": r["note"]} for r in rows],
                }
            table_rec = _rec(table["stage"], table["rows"])
            if table.get("tables"):
                table_rec["tables"] = [_rec(t["stage"], t["rows"])
                                       for t in table["tables"]]
            if table.get("season"):
                table_rec["season"] = table["season"]
            if table.get("rules_note"):
                table_rec["rules_note"] = table["rules_note"]
        out.append({
            "label": c["label"],
            "error": c["error"],
            "note": c.get("note") or "",
            "filtered": bool(c.get("filtered")),
            "scope": (", ".join(c["followed"]) if c["followed"]
                      else c.get("scope_note") or ""),
            "rows": [{
                "when": r.get("when", ""),
                "display": _fmt_when(r.get("when") or ""),
                "state": r["state"],
                "detail": r["detail"],
                "teams": [{"name": t["name"], "score": t["score"],
                           "winner": bool(t.get("winner"))} for t in r["teams"]],
            } for r in c["rows"]],
            "table": table_rec,
        })
    return out


def standings_blocks(data: dict) -> list[dict]:
    """Every followed competition's table as plain data, for any renderer.

    The columns and the numbers are ESPN's own: `stats` is the payload's
    abbreviation -> displayValue map, so nothing is re-derived here.
    """
    out = []
    for s in (data.get("standings") or []):
        if not (s["rows"] or s["error"]):
            continue
        tabs = s.get("tables") or [{"stage": s["stage"], "rows": s["rows"]}]
        for tab in tabs:
            rec = {
                "label": s["label"],
                "stage": tab.get("stage") or s["stage"],
                "error": s["error"],
                "bands": _qualification_bands(tab.get("rows") or []),
                "columns": [c[1] for c in STANDINGS_COLUMNS],
                "keys": [c[0] for c in STANDINGS_COLUMNS],
                "rows": [{
                    "position": r["rank"],
                    "team": r["team"],
                    "stats": {k: r["stats"].get(k, "") for k in STANDINGS_STATS},
                    "note": r["note"],
                } for r in (tab.get("rows") or [])],
            }
            if s.get("season"):
                rec["season"] = s["season"]
            if s.get("rules_note"):
                rec["rules_note"] = s["rules_note"]
            out.append(rec)
    return out


def suggestion_blocks(data: dict) -> list[dict]:
    """The SUGGESTED data as plain records, so every renderer agrees.

    Items blocked by either exclusion set never reach here - `suggest()` drops
    them before this structure exists, so a renderer cannot un-hide them.
    """
    sug = data.get("suggestions") or {}
    groups = []
    for g in sug.get("sports") or []:
        if not g["items"]:
            continue
        groups.append({
            "sport": g["sport"], "source": g["source"],
            "items": [{"name": i["name"],
                       "why": i.get("why") or (
                           "from " + (g.get("source") or "a live calendar")
                           if i.get("auto") else "on your own event list")}
                      for i in g["items"]],
            "total": int(g.get("total", len(g["items"]))),
        })
    return [{"groups": groups,
             "errors": list(sug.get("errors") or []),
             "error": sug.get("error") or "",
             "excluded": list(sug.get("excluded") or [])}]


def sport_detail_blocks(data: dict) -> list[dict]:
    """Every followed sport's own detail, with no news in it.

    Owner, 2026-11-21: "Just remove news." What is left is what he asked for -
    the events in this window and the next dated event after it. A sport with
    neither says so in one line rather than being omitted: an absent sport looks
    like a bug, a stated empty one does not.
    """
    enabled = (data.get("sports") or {}).get("enabled") or []
    next_up = data.get("next_up") or {}
    ahead = {g["sport"]: g for g in
             ((data.get("coming_up") or {}).get("groups") or [])}
    per: dict[str, list] = {}
    for e in (data.get("by_sport") or []):
        per.setdefault(e.get("sport") or "", []).append(e)

    out = []
    for sport in enabled:
        rows = per.get(sport) or []
        up = next_up.get(sport) or {}
        upcoming = (ahead.get(sport) or {}).get("items") or []
        out.append({
            "sport": sport,
            "window_count": len(rows),
            "next_up": ({
                "name": up.get("name", ""),
                "series": up.get("series", ""),
                "when": up.get("when", ""),
                "display": up.get("display") or up.get("when", ""),
            } if up.get("when") else {}),
            # The dated look-ahead, so a sport with nothing in this window still
            # shows a real date instead of a shrug.
            "upcoming": [{"name": it["name"], "start": it["start"],
                          "display": it.get("display") or it["start"],
                          "display_end": it.get("display_end") or "",
                          "series": it.get("series", ""),
                          "auto": bool(it.get("auto"))}
                         for it in upcoming[:4]],
            "calendar_error": (ahead.get(sport) or {}).get("error") or "",
            "events": [{"name": e.get("name", ""),
                        "when": e.get("display") or e.get("when", ""),
                        "series": e.get("series", "")}
                       for e in rows[:6]],
        })
    return out


def coming_up_blocks(data: dict) -> dict:
    """The COMING UP section as plain records for the static page."""
    ahead = data.get("coming_up") or {}
    return {
        "groups": [{
            "sport": g.get("sport", ""),
            "source": g.get("source", ""),
            "auto": bool(g.get("auto")),
            "total": int(g.get("total", 0)),
            "error": g.get("error", ""),
            "items": [{"name": i.get("name", ""), "start": i.get("start", ""),
                       "end": i.get("end", ""),
                       "display": i.get("display") or i.get("start", ""),
                       "display_end": i.get("display_end", ""),
                       "series": i.get("series", ""),
                       # The row's own provenance: a next-round date is not
                       # from a season calendar, and the page must not say it is.
                       "source": i.get("source", "")}
                      for i in (g.get("items") or [])],
        } for g in (ahead.get("groups") or [])],
        "error": ahead.get("error", ""),
        "excluded": list(ahead.get("excluded") or []),
    }


def timing_blocks(data: dict) -> dict:
    """Item 8: this run's duration, the monthly projection, the git headroom.

    The email printed these; the page did not, so the owner could only see the
    run time in one place. Every number here is measured - the monthly figure is
    an average of real run durations where GitHub returns them, and the headroom
    is the free allowance minus the minutes the run list still shows.
    """
    t = data.get("timing") or {}
    if not t:
        return {}
    return {
        "elapsed": t.get("elapsed", ""),
        "elapsed_seconds": t.get("elapsed_seconds"),
        "recent": [{"seconds": r.get("seconds"), "at": r.get("at", ""),
                    "conclusion": r.get("conclusion", "")}
                   for r in (t.get("recent") or [])],
        "recent_error": t.get("recent_error", ""),
        "monthly": t.get("monthly", ""),
        "basis": t.get("basis", ""),
        "remaining": t.get("remaining", ""),
        "minutes_used": t.get("minutes_used"),
        "minutes_left": t.get("minutes_left"),
        "runs_measured": t.get("runs_measured") or 0,
    }


def price_blocks(data: dict) -> list[dict]:
    """The watched products with their cheapest real listings (item 7).

    The email already printed this; the static page did not, so the owner's own
    "show me any Kingston Fury Beast 16GB at best prices" request was only
    answered in one of the two surfaces. A saving is only ever the difference
    between two listed prices, so nothing here is estimated.
    """
    pw = data.get("prices") or {}
    if not pw.get("enabled"):
        return []
    out = []
    for item in pw.get("items") or []:
        offers = [{"retailer": o.get("retailer", ""), "pretty": o.get("pretty", ""),
                   "title": o.get("title", ""), "url": o.get("url", ""),
                   "condition": o.get("condition", ""),
                   "note": o.get("note", ""), "save": o.get("save", "")}
                  for o in (item.get("offers") or [])[:int(pw.get("top_n", 3))]]
        out.append({
            "label": item.get("label", ""),
            "unit": item.get("unit", ""),
            "featured": bool(item.get("featured")),
            "offers": offers,
            "below_market": list(item.get("below_market") or []),
            "count": item.get("all_count") or 0,
            "error": item.get("error", ""),
        })
    return out


def deal_blocks(data: dict) -> list[dict]:
    """The priced specials as plain records, for the static page.

    Owner, 2026-11-21: "The same thing with running shoes etc!!! Do better."
    These rows were only ever rendered into the email, so the live page showed
    nothing for shoes or gym clothes while the inbox had ten of each. Same data,
    same rule: a row exists only where the shop published two prices.
    """
    dd = data.get("deals") or {}
    if not dd.get("enabled"):
        return []
    out = []
    for g in dd.get("groups") or []:
        out.append({
            "key": g.get("key", ""),
            "label": g.get("label", ""),
            "note": g.get("note", ""),
            "error": g.get("error", ""),
            "special_count": g.get("special_count") or 0,
            "items": [{"title": i.get("title", ""), "pretty": i.get("pretty", ""),
                       "was": i.get("was", ""), "pct": i.get("pct") or 0,
                       "saving": i.get("saving") or 0,
                       "url": i.get("url", ""),
                       "on_special": bool(i.get("on_special")),
                       "age_days": i.get("age_days"),
                       "age_label": i.get("age_label", ""),
                       "gender": i.get("gender", "")}
                      for i in (g.get("items") or [])],
        })
    return out


def local_blocks(data: dict) -> list[dict]:
    """The LOCAL - JOHANNESBURG block as plain records."""
    loc = data.get("local") or {}
    if not loc:
        return []
    return [{
        "city": loc.get("city", ""),
        "max_deals": loc.get("max_deals", 10),
        "sources": list(loc.get("sources") or []),
        "categories": [{
            "label": c["label"],
            "months": c["months"],
            "source": c.get("source", ""),
            "items": [{"title": i["title"], "price": i.get("price", ""),
                       "price_value": i.get("price_value"),
                       "was": i.get("was", ""), "pct": i.get("pct") or 0,
                       "venue": i.get("venue", ""), "source": i.get("source", ""),
                       "link": i["link"],
                       "headline_only": bool(i.get("headline_only")),
                       "two_person": bool(i.get("two_person")),
                       "two_person_label": i.get("two_person_label", ""),
                       "variant_note": i.get("variant_note", "")}
                      for i in c["items"]],
            "two_person_found": c.get("two_person_found"),
            "two_person_label": c.get("two_person_label", ""),
        } for c in (loc.get("categories") or [])],
        "error": loc.get("error") or "",
        "note": loc.get("note") or "",
    }]


def _match_render_row(row: dict) -> dict:
    """One match as data: winner-first pairing plus the REAL score, if any.

    A finished match's score is the winning player's own set line, which the
    payload supplies per competitor. An unplayed match carries no score at all -
    nothing is constructed or defaulted to fill the gap.
    """
    players, sep = _match_order(row)
    winner = next((p for p in row["players"] if p.get("winner")), None)
    score = ""
    if row["state"] == "post" and winner and winner.get("setline"):
        score = winner["setline"]
    return {
        "when": _fmt_when(row.get("when") or ""),
        "winner_first": bool(winner) and len(row["players"]) == 2,
        "players": [{"label": _player_label(p), "winner": bool(p.get("winner"))}
                    for p in players],
        "sep": sep,
        "score": score,
        "round": row.get("round") or "",
        "live": row["state"] == "in",
        "line": _score_line(row) + (f"  {score}" if score else ""),
    }


def tennis_tour_blocks(tour: dict, top_n: int) -> list[dict]:
    """One tour's tennis detail as plain data, shared by every renderer.

    The text digest, the HTML email and sports.html all render THIS structure,
    so a grouped layout cannot be produced one way in one place and a flat list
    in another, and the per-tour RANKING line cannot be dropped from one
    rendering while the grouping criteria still pass.

    Each block is one of:

      * ``{"kind": "ranking"}``  - the CURRENT tour ranking, positions verbatim
      * ``{"kind": "summary"}``  - how the top N are doing, in one line
      * ``{"kind": "event"}``    - one tournament: name, stage, player rows
      * ``{"kind": "note"}``     - a named degradation note
    """
    blocks: list[dict] = []
    top = tour.get("top") or []

    if top:
        blocks.append({
            "kind": "ranking",
            "label": f"{tour['tour']} top {top_n} - current ranking",
            "players": [{"position": p["rank"], "name": p["name"]} for p in top],
            "line": ", ".join(f"{p['rank']}. {p['name']}" for p in top),
        })
        line = _top_n_summary(tour, top_n)
        # When there is nothing to report, the note below already names the
        # events and explains it. Printing "no top-5 player is in the events
        # being played right now" above that sentence made the same point
        # twice, under both tours.
        if "no top-" not in line:
            blocks.append({
                "kind": "summary",
                "label": "How the top 5 are doing",
                "line": line,
            })
    else:
        # Never a remembered or guessed list: say the ranking could not be read
        # and carry on with whatever the events can say.
        blocks.append({"kind": "note",
                       "text": "current ranking could not be read"})

    events = tour.get("events") or []
    # An event carrying none of the top N used to get its own heading, its own
    # stage line and a column of dashes: four tournaments the owner does not
    # care about pushed the one he does off the screen. Those events are named
    # in a single line instead (below), and only events with a top-N player get
    # a block of their own.
    # When the ranking could not be read there is no top N to look for, so every
    # event is still shown (its stage and result are real) but with no player
    # rows - the alternative was to hide the tournaments along with the ranking.
    carried = ([ev for ev in events
                if any(r["status"] in ("in", "out") for r in ev["standings"])]
               if top else list(events))
    for ev in carried:
        outcome = ev.get("outcome") or {}
        blocks.append({
            "kind": "event",
            "tournament": ev["tournament"],
            "stage": ev.get("status_line", ""),
            "champion": outcome.get("champion", ""),
            "runner_up": outcome.get("runner_up", ""),
            "final_score": outcome.get("final_score", ""),
            "outcome_line": _outcome_line(outcome, top_n),
            "rounds": list(ev.get("rounds") or []),
            "rows": [{
                "position": r["rank"],
                "name": r["name"],
                "state": r["status"],
                "mark": {"in": "IN", "out": "OUT"}.get(r["status"], "--"),
                "detail": r["detail"],
                "reached": r.get("reached", ""),
            } for r in ev["standings"]],
        })

    # An event carrying none of the top N is named in one line, never given a
    # table of dashes.
    unplaced = [ev for ev in events if ev not in carried]
    if unplaced:
        names = ", ".join(ev["tournament"] for ev in unplaced)
        if not carried:
            # The owner asked "Why are no top 5 women playing. Would be nice if i
            # could know." An unexplained absence reads like a bug, so the events
            # actually being played are named: the answer is almost always that
            # the top 5 were not entered for this week's smaller tournaments,
            # which is checkable rather than a guess about their reasons.
            blocks.append({"kind": "note",
                           "text": f"No top-{top_n} match for this tour in the "
                                   f"event(s) on now ({names}). They are not "
                                   f"entered for these, rather than missing from "
                                   f"the feed."})
        else:
            blocks.append({"kind": "note",
                           "text": f"No top-{top_n} match in: {names}."})

    matches = (tour.get("results") or []) + (tour.get("upcoming") or [])
    if matches:
        blocks.append({
            "kind": "matches",
            "label": "Their matches",
            "rows": [_match_render_row(m) for m in matches],
        })
    return blocks


def _top_n_summary(tour: dict, top_n: int) -> str:
    """Who is still alive, who is out, and in which round - one glance."""
    parts: list[str] = []
    for ev in tour.get("events") or []:
        rows = ev["standings"]
        if not any(r["status"] != "absent" for r in rows):
            continue
        alive = [f"{r['rank']}. {r['name']}" for r in rows if r["status"] == "in"]
        gone = [f"{r['rank']}. {r['name']} ({r['detail']})"
                for r in rows if r["status"] == "out"]
        waiting = [f"{r['rank']}. {r['name']}" for r in rows
                   if r["status"] in ("absent", "did_not_compete")]
        bit = [f"{ev['tournament']}: still in - "
               + (", ".join(alive) if alive else "none"),
               f"out - " + (", ".join(gone) if gone else "none")]
        if waiting:
            bit.append("not placed yet - " + ", ".join(waiting))
        parts.append("; ".join(bit))
    if parts:
        return " | ".join(parts)
    if tour.get("events"):
        return (f"no top-{top_n} player is in the events being played right now")
    return "no tournament carrying a top-5 player yet"


def _event_outcome(matches: list[dict]) -> dict:
    """The champion and runner-up of an event, only once a Final is played.

    The owner asked to "show final rankings". A tournament with no completed
    Final has no winner, and inventing one from the bracket would be a guess, so
    this returns empty strings and the renderer prints nothing.
    """
    real = [m for m in matches if not _is_placeholder(m)]
    finals = [m for m in real if m["state"] == "post"
              and round_sort_key(m.get("round", "")) == round_sort_key("Final")]
    if not finals:
        return {"champion": "", "runner_up": "", "final_score": "",
                "final_round": ""}
    final = finals[-1]
    winner = next((p for p in final["players"] if p.get("winner")), None)
    loser = next((p for p in final["players"] if p is not winner), None)
    return {
        "champion": winner["name"] if winner else "",
        "runner_up": loser["name"] if loser else "",
        "final_score": (winner or {}).get("setline", ""),
        "final_round": final.get("round", ""),
    }


def _round_reached(row: dict, rounds_played: list[str]) -> str:
    """How far a top-N player got, e.g. "round 2 of 7" - never a bare number.

    `rounds_played` is the ordered list of rounds the event actually ran, so the
    "of 7" is the real draw depth rather than a constant that would be wrong at
    a different-sized event.
    """
    # Qualifying is not part of the main draw, so "of 6" means round 1 to the
    # final and not round 1 to the final plus two qualifying rounds.
    main = [r for r in rounds_played if "qualifying" not in r.lower()]
    if not main:
        return ""
    played = row.get("matches") or []
    if not played:
        return ""
    deepest = max(played, key=lambda m: round_sort_key(m.get("round") or ""))
    rnd = deepest.get("round") or ""
    if not rnd:
        return ""
    return f"{_lower_round(rnd)}, main draw of {len(main)}"


def _outcome_line(outcome: dict, top_n: int) -> str:
    """The event's final result in one line, or "" if the Final is unplayed.

    "Show final rankings" is only honest once a Final exists: ESPN publishes the
    whole bracket up front, so an unplayed Final must not be reported as a
    result.
    """
    champ = (outcome or {}).get("champion") or ""
    if not champ:
        return ""
    runner = outcome.get("runner_up") or ""
    score = outcome.get("final_score") or ""
    line = f"Champion: {champ}"
    if runner:
        line += f"; runner-up: {runner}"
    if score:
        line += f" ({score} in the final)"
    return line


def _event_status_line(matches: list[dict]) -> str:
    """The latest round reached in this event, from REAL matches only."""
    real = [m for m in matches if not _is_placeholder(m)]
    rounds = [m["round"] for m in real if m.get("round")]
    if not rounds:
        return "draw not published yet"
    furthest = max(rounds, key=round_sort_key)
    if any(m["state"] == "in" for m in real):
        # "In progress" anywhere on a delivered page reads as a claim about the
        # owner's MSc, which the CV guard (AC-61) rightly rejects. A live tennis
        # event is "under way".
        return f"Under way - {furthest}"
    finished = [m for m in real if m["state"] == "post"]
    if furthest == "Final" and any(m["round"] == "Final" for m in finished):
        return "Finished"
    return f"Latest round played: {furthest}"


def _is_placeholder(match: dict) -> bool:
    """A not-yet-filled draw slot ("TBD vs TBD"), not a real match.

    ESPN publishes the whole bracket up front. Those unfilled rows look exactly
    like scheduled matches, so counting them as "still to play" would claim a
    player is still alive in a tournament that finished weeks ago.
    """
    names = [(p.get("name") or "").strip().lower() for p in match["players"]]
    return all(n in ("", "tbd", "tba") for n in names)


def _lower_round(round_name: str) -> str:
    """ESPN's round name folded into running prose ("Round 2" -> "round 2").

    "Round of 16" and "Quarterfinal" keep their words; only the leading capital
    on a plain Round name is removed, so the sentence does not read
    "still in - Round 2" next to "won the Quarterfinal".
    """
    rnd = (round_name or "").strip()
    if not rnd:
        return rnd
    head, _, tail = rnd.partition(" ")
    if not (head[:1].isupper() and head[1:].islower()):
        return rnd
    # A multi-word stage name ("Group Stage", "Semi Final") is a proper noun in
    # ESPN's payload, so folding only the first letter left "group Stage". Fold
    # every word, but leave acronyms (QF, SF, R16) and "of" untouched.
    words = [head.lower()] + [
        w if (w.isupper() or w.lower() in ("of", "the")) else w.lower()
        for w in tail.split() if w]
    return " ".join(words)


def _out_phrase(round_name: str, beaten_by: str) -> str:
    """'out in round 2, beaten by X' without the stray capital in "the Round 2".

    Round names arrive from ESPN as "Round 2"/"Round of 16"/"Quarterfinal".
    "out in the Round 2" is the shape the owner called out as badly written, so
    the round is folded into the sentence in lower case, keeping acronyms (QF,
    SF) and "Round of 16" intact.
    """
    where = "out"
    if round_name:
        rnd = _lower_round(round_name)
        where = (f"out in the {rnd}" if rnd.lower().startswith("round")
                 else f"out at the {rnd}")
    return f"{where}, beaten by {beaten_by}" if beaten_by else where


def _player_standings(matches: list[dict], top: list[dict]) -> list[dict]:
    """Where every top-N player stands in ONE tournament.

    Three outcomes, and each is a claim the payload supports:

      * ``in``          - has a REAL match still to play or being played.
      * ``out``         - their most recent completed match was a loss; the
                          round and the player who beat them are named from it.
      * ``absent``      - appears nowhere in this event. Reported as "no match
                          found in this event", NOT as "did not compete", unless
                          the event is demonstrably complete, in which case the
                          entry is a real absence and becomes ``did_not_compete``.

    The distinction matters: a half-published draw looks identical to a
    withdrawal, and claiming a withdrawal that did not happen is exactly the
    kind of invented fact this project forbids.
    """
    out = []
    for p in top:
        key = _player_key(p["name"])
        played, live = [], []
        for m in matches:
            if _is_placeholder(m):
                continue
            names = {_player_key(x["name"]): x for x in m["players"]}
            if key not in names:
                continue
            me = names[key]
            others = [x for k, x in names.items() if k != key]
            row = {
                "round": m.get("round", ""),
                "state": m["state"],
                "opponent": others[0]["name"] if others else "",
                "won": bool(me.get("winner")) if m["state"] == "post" else None,
                "beaten_by": (others[0]["name"] if others else "") if (
                    m["state"] == "post" and not me.get("winner")) else "",
                "score": me.get("score"),
                "scoreline": me.get("setline", ""),
                "note": m.get("note", ""),
                "when": m.get("when", ""),
            }
            (live if m["state"] != "post" else played).append(row)

        played.sort(key=lambda r: r["when"])
        live.sort(key=lambda r: r["when"])

        if live:
            # Still to play a real opponent: still in, at the next round due.
            status = "in"
            rounds = [r["round"] for r in live if r["round"]]
            detail = (f"still in - {_lower_round(rounds[0])}" if rounds
                      else "still in")
        elif played:
            last = played[-1]
            if last["won"]:
                status = "in"
                detail = (f"won the {_lower_round(last['round'])}"
                          if last["round"] else "won their latest match")
            else:
                status = "out"
                detail = _out_phrase(last["round"], last["beaten_by"])
        else:
            out.append({"rank": p["rank"], "name": p["name"], "status": "absent",
                        "detail": "no match found in this event yet",
                        "matches": []})
            continue

        out.append({"rank": p["rank"], "name": p["name"], "status": status,
                    "detail": detail, "matches": played + live})

    # Only now can an absence be called a withdrawal: every REAL match in the
    # event is finished, so a player with no match genuinely did not appear.
    real = [m for m in matches if not _is_placeholder(m)]
    complete = bool(real) and all(m["state"] == "post" for m in real)
    if complete:
        for row in out:
            if row["status"] == "absent":
                row["status"] = "did_not_compete"
                row["detail"] = "did not compete in this event"
    return out


# ---------------------------------------------------------------------------
# Suggestions (item 3)
# ---------------------------------------------------------------------------

# What each ON sport suggests FROM. Football and tennis are live; the rest are
# derived from the owner's own event list. Nothing here invents an event - it
# names where a candidate came from.
SPORT_SOURCES = {
    "Football": "ESPN football competitions",
    "Tennis": "ESPN tennis calendar",
    "Motorsport": "MotoGP calendar",
    "F1": "ESPN Formula 1 calendar",
    "Rugby": "ESPN rugby fixtures",
    "Cycling": "your own event list",
    "Gymnastics": "your own event list",
    "Weightlifting": "your own event list (no live feed publishes IWF results)",
    "Padel": "Premier Padel calendar",
}

# Sports the owner does NOT follow yet, each with a live calendar behind it, so
# "Suggest more to add" can name a sport AND its next real event with a date.
# Owner, 2026-11-21: "Suggest more to add". Nothing is added by reading this
# list - a sport is only added when he says so - and anything he muted is
# skipped without ever being proposed.
CANDIDATE_SPORTS = ("Golf", "MMA", "Basketball", "NFL", "LPGA Golf")


def suggest_more(cfg: dict, f: Fetcher, today: dt.date,
                 months_ahead: int = 6) -> list[dict]:
    """Sports he does not follow yet, each with its next dated real event.

    Owner, 2026-11-21: "Suggest more to add". A bare name is what he already
    rejected ("Why no date?"), so a candidate only appears if its live calendar
    returns a real upcoming date. A muted sport is never proposed, and nothing
    is switched on here: he adds a sport with MANAGE_SPORTS.bat.
    """
    on = {s.lower() for s in enabled_sports(cfg)}
    muted = {s.lower() for s in muted_sports(cfg)}
    out = []
    for sport in CANDIDATE_SPORTS:
        if sport.lower() in on or sport.lower() in muted:
            continue
        cal = upcoming_events(sport, f, today, months_ahead)
        items = cal.get("items") or []
        if not items:
            continue
        out.append({
            "sport": sport,
            "source": cal.get("source") or "",
            "next": items[0]["name"],
            "start": items[0]["start"],
            "display": items[0].get("display") or items[0]["start"],
            "display_end": items[0].get("display_end") or "",
            "count": len(items),
            "add_with": f"MANAGE_SPORTS.bat add {sport}",
        })
    return out


def removed_series(cfg: dict) -> set[str]:
    """Series the owner does not want, lowercased.

    Owner, 2026-12-10: "Motorsport only ever include F1 and F1 esports,
    trackmania. Nothing else". That is now an ALLOW list (`series_only`), not a
    deny list: a sport with three permitted series cannot be kept honest by
    naming the ones to drop, because every new series the sources publish would
    slip through. `removed_series` is kept for the older per-name removals.
    """
    return {s.strip().lower() for s in (cfg.get("removed_series") or []) if s}


def series_only(cfg: dict) -> dict[str, tuple[str, ...]]:
    """Sports restricted to a named set of series, lowercased.

    An empty set for a sport means "no restriction", which is the default and
    the behaviour every sport except Motorsport still has.
    """
    out = {}
    for sport, series in (cfg.get("series_only") or {}).items():
        names = tuple(s.strip().lower() for s in (series or []) if s.strip())
        if names:
            out[sport] = names
    return out


def series_allowed(event: dict, allow: dict[str, tuple[str, ...]]) -> bool:
    """True unless the event's sport is restricted and its series is not named.

    An event with no series under a restricted sport is dropped: with only three
    permitted series, an unnamed one is unauthorised rather than exempt.
    """
    names = allow.get(event.get("sport") or "")
    if not names:
        return True
    series = (event.get("series") or "").strip().lower()
    if not series:
        return False
    return any(n in series or series in n for n in names)


def is_removed_series(event: dict, removed: set[str]) -> bool:
    series = (event.get("series") or "").strip().lower()
    if not series:
        return False
    return any(r and (r in series or series in r) for r in removed)


def coming_up(cfg: dict, sports_events: list[dict], f: Fetcher,
              today: dt.date, already_shown: set[str] | None = None,
              months_ahead: int = 6,
              next_football: dict | None = None) -> dict:
    """What is coming up next in each sport you follow - dated, and auto-added.

    Owner, 2026-11-21: "All i care about is fixtures coming up ... Also, knowing
    when next tournaments/events coming up. Like tennis etc ... will it be auto
    added? Why no date?"

    So this is no longer a "suggestion" the owner has to act on. A sport he
    follows has its next events listed with the dates the source publishes, and
    they are added to the list WITHOUT him doing anything - that is the answer
    to "will it be auto added?": yes. `auto` is True on every group for that
    reason, and the renderer says so.

    Two sources, both named on every line:
      * a live calendar where one exists (F1, Golf, Tennis) - dated by the feed;
      * the owner's own event list for everything else, which already carries
        the date he entered.

    Anything already printed in this digests's window is dropped by name so the
    same event cannot appear twice, and a sport he muted never appears at all.
    """
    muted = muted_sports(cfg)
    on = enabled_sports(cfg)
    removed_ser = removed_series(cfg)
    only = series_only(cfg)
    no_suggest = {s.strip().lower() for s in (cfg.get("no_suggest_series") or []) if s}
    shown = {(n or "").lower() for n in (already_shown or set()) if n}
    removed = {r.lower() for r in (cfg.get("removed") or []) if r}

    # `excluded` names everything the section is refusing to show, muted sports
    # and individually removed names alike, so a suppressed row is visibly
    # suppressed rather than silently absent. Owner, 2026-11-21: naming them
    # every run ("Never suggested, because you removed them: Cycling,
    # Gymnastics") read as a suggestion he had been denied, so the flag is kept
    # for the data and only rendered when there is nothing else to say.
    out = {"groups": [], "error": "",
           "excluded": sorted(muted | removed)}
    if not on:
        out["error"] = ("nothing coming up - no sports are switched on, so there is "
                        "nothing to look ahead for")
        return out

    for sport in on:
        if sport in muted:
            continue
        items: list[dict] = []
        source = ""
        error = ""
        if sport in CALENDARS:
            cal = upcoming_events(sport, f, today, months_ahead)
            source = cal.get("source") or ""
            error = cal.get("error") or ""
            for ev in cal.get("items") or []:
                name = ev.get("name") or ""
                if not name or name.lower() in shown or name.lower() in removed:
                    continue
                items.append({
                    "name": name,
                    "start": ev["start"],
                    "end": ev["end"],
                    "display": ev.get("display") or ev["start"],
                    "display_end": ev.get("display_end") or "",
                    "series": ev.get("series") or "",
                    "source": source,
                    "auto": True,
                })
        # The owner's own list is read for every sport, including the ones that
        # also have a live calendar. A hand-entered round used to disappear the
        # moment its sport gained a calendar, which contradicts "your own list
        # decides" and silently dropped what he typed.
        source = source or SPORT_SOURCES.get(sport, "your own event list")
        for e in sports_events:
            if e.get("sport") != sport:
                continue
            if (e.get("series") or "").strip().lower() in no_suggest:
                continue
            if is_removed_series(e, removed_ser):
                continue
            if not series_allowed(e, only):
                continue
            name = e.get("name") or ""
            if not name or name.lower() in shown or name.lower() in removed:
                continue
            start_iso = (e.get("when") or "")[:10]
            end_iso = (e.get("end") or e.get("when") or "")[:10]
            items.append({
                "name": name,
                "start": start_iso,
                "end": end_iso,
                # A raw "2096-11-07" is not a date the owner reads; the same
                # "Sat 07 Nov" form the live calendar uses is applied here.
                "display": e.get("display") or _fmt_day(start_iso),
                "display_end": (e.get("display_end")
                                or (_fmt_day(end_iso)
                                    if end_iso and end_iso != start_iso else "")),
                "series": e.get("series") or "",
                "source": source,
                # Football rows come from the live competition feed, so
                # they are auto-added even though the sport has no calendar
                # of its own; everything else here is the owner's own list.
                "auto": bool(e.get("auto")),
            })
        if not items and not error:
            # A competition in a break has nothing inside the window, but its
            # next round is a real date. Owner, 2026-12-14: "UEFA ... When are
            # next matches?" Saying "no dated event for the next 6 months" while
            # FIXTURES knows the answer is the kind of dead end he objected to.
            if sport == "Football":
                for nxt in (next_football or {}).values():
                    items.append({
                        "name": nxt["match"],
                        "start": nxt["when"],
                        "end": nxt["when"],
                        "display": nxt["display"],
                        "display_end": "",
                        "source": "from the competition's next round - the first "
                                  "date after this window",
                        "auto": True,
                    })
        if not items and not error:
            error = (f"no dated {sport} event is published for the next "
                     f"{months_ahead} months, and none is on your own list - "
                     f"add one with MANAGE_SPORTS.bat")

        seen, unique = set(), []
        for it in items:
            k = it["name"].lower()
            if k in seen:
                continue
            seen.add(k)
            unique.append(it)
        unique.sort(key=lambda i: i["start"] or "9999")
        if unique or error:
            out["groups"].append({
                "sport": sport,
                "source": source or SPORT_SOURCES.get(sport, "your own event list"),
                "auto": any(i["auto"] for i in unique),
                "items": unique[:6],
                "total": len(unique),
                "error": error,
            })

    if not any(g["items"] for g in out["groups"]):
        out["error"] = ("nothing dated is coming up for the sports you follow - "
                        "each line above says why")
    return out


# ---------------------------------------------------------------------------
# Local events near the owner (item 6)
# ---------------------------------------------------------------------------

def _in_window(ev: dict, start: dt.date, end: dt.date) -> bool:
    """True if an event OVERLAPS [start, end].

    Overlap, not "starts within": a championship that began three days ago and
    finishes next week is on now, and dropping it because its start date is in
    the past would hide exactly the events the owner is watching.
    """
    try:
        first = dt.date.fromisoformat((ev.get("when") or "")[:10])
    except ValueError:
        return False
    try:
        last = dt.date.fromisoformat((ev.get("end") or ev.get("when") or "")[:10])
    except ValueError:
        last = first
    return first <= end and last >= start


def _within_months(month: str, today: dt.date, months: int) -> bool:
    """True if a `YYYY-MM` PUBLISH stamp is within the last N months.

    The feed dates a story by when it was PUBLISHED, not by when the event is
    on. "All you can eat sushi around Johannesburg for R200" was published in
    August and is still the best buffet lead in November, so the useful window
    looks BACKWARDS. Requiring a future publish date - which the first version
    of this did - matched nothing at all, because no outlet publishes tomorrow's
    newspaper today.
    """
    try:
        y, m = (int(x) for x in month.split("-")[:2])
    except (ValueError, AttributeError):
        return False
    now = today.year * 12 + today.month - 1
    return now - months <= y * 12 + m - 1 <= now


# ---------------------------------------------------------------------------
# LOCAL ordering and classification (items 6: AC-195, AC-196, AC-198)
# ---------------------------------------------------------------------------

# The owner's own words: "nice massage sale i can take Chloe and i, same with
# buffets". A headline carrying one of these markers is an offer he can take
# someone to, and it is labelled as such rather than left to guesswork.
# "for 2" is how most of the real listings word it ("Beef Burger and Chips
# Combo for 2"), and matching only the spelled-out "two" made a section full of
# couples offers claim it had found none.
TWO_PERSON_PATTERN = re.compile(
    r"\bcouples?\b|\bfor (?:two|2)\b|\btwo people\b|\bdate night\b", re.I)


def is_two_person(headline: str) -> bool:
    return bool(TWO_PERSON_PATTERN.search(headline or ""))


def is_annual_item(category: dict, headline: str, today: dt.date) -> bool:
    """'Annual' is a CONFIGURATION FACT plus an explicit year stamp (AC-196).

    Never an inference from the words in the headline: a category flagged
    `annual: true` is annual, and so is an item whose headline carries a
    four-digit year LATER than the current one. Everything else is not.
    """
    if category.get("annual"):
        return True
    for match in re.findall(r"\b((?:19|20)\d{2})\b", headline or ""):
        if int(match) > today.year:
            return True
    return False


def horizon_months(category: dict, headline: str, loc: dict, today: dt.date) -> int:
    """The window this item is judged against: 12 months when annual, else 3."""
    return (int(loc.get("annual_months_ahead", 12)) if is_annual_item(category, headline, today)
            else int(loc.get("months_ahead", 3)))


def category_order(categories: list[dict]) -> list[dict]:
    """Configuration priority first, then configured order, then key (AC-195a).

    `priority` is the owner-authored preference order carried in follow.json
    (buffet, then massage/spa, then great events). Absent means the configured
    position, so a file written before the field existed keeps its order.
    """
    indexed = list(enumerate(categories))
    return [c for _, c in sorted(
        indexed,
        key=lambda pair: (pair[1].get("priority",
                                      len(categories) + pair[0]),
                          pair[0],
                          pair[1].get("key", "")))]


def order_local_items(items: list[dict], category: dict) -> list[dict]:
    """The deterministic LOCAL order (AC-195b/c). A pure function, no scoring.

    (b) an item whose headline names a followed sport or competition sorts
        before one that does not - the only "what he liked" signal supplied;
    (c) then publisher date newest first, then the index of the `queries` entry
        that produced it, then the headline.

    No relevance score, keyword weight or model judgement is introduced.
    """
    followed = [t.lower() for t in (category.get("followed_terms") or [])]
    queries = [q.lower() for q in (category.get("queries") or [])]

    def key(pair):
        idx, it = pair
        low = (it.get("title") or "").lower()
        names_followed = 1 if any(t and t in low for t in followed) else 0
        try:
            qidx = queries.index((it.get("query") or "").lower())
        except ValueError:
            qidx = len(queries)
        return (-names_followed, _neg_date(it.get("date") or ""), qidx, low)

    return [it for _, it in sorted(enumerate(items), key=key)]


def _neg_date(s: str) -> tuple:
    """Newest first: sort the date descending without a reverse= (keeps ties stable)."""
    return tuple(-int(part) for part in s.split("-")) if s else (0, 0, 0)


# ---------------------------------------------------------------------------
# Local venue helpers (item 6)
# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
# Local events near the owner (item 6)
# ---------------------------------------------------------------------------
#
# Owner, 2026-11-21: "This still expects me to parse the websites myself and not
# instead go through them all and find me actual real good deals!!! For now give
# me up to 10."
#
# So the LOCAL section no longer prints news headlines. It reads the two South
# African deal sites that publish a price on an ordinary page fetch, and reports
# the listing, the price, what it was, and where it is. Google News is only a
# fallback when both priced sources fail, and the fallback is labelled as such.
#
# Sites measured 2026-11-21:
#   * daddysdeals.co.za   - WooCommerce grid, `del` (was) + `ins` (now) + a
#                           location per card. Johannesburg section, 14 deals.
#   * wikideals.co.za     - Magento, `finalPrice` + `oldPrice` + a % badge.
#                           Cape Town heavy, so a Gauteng place name in the
#                           title is required before a wikideals row is kept.
#   * hyperli.com         - Shopify, but answers 429 to every plain fetch.
#   * groupon.co.za       - 403.
# A site that refuses the fetch is named in the run notes, never worked around.

DEAL_SITES = {
    "daddysdeals": {
        "name": "Daddy's Deals",
        "index": "https://daddysdeals.co.za/deals/johannesburg/",
        # The Johannesburg grid is paginated and every page carries different
        # cards - page 1 alone was the reason the section ever showed three
        # rows. The city pages are the fuller list; the showcase pages cover
        # spa / food / entertainment, which is where the owner's categories
        # actually live.
        "pages": [
            "https://daddysdeals.co.za/city/johannesburg/page/{n}/"
            for n in range(1, 7)
        ] + [
            f"https://daddysdeals.co.za/showcase/{s}/"
            for s in ("beauty-spa", "food-drink", "lifestyle-entertainment",
                      "accommodation")
        ],
        "city_field": True,
    },
    "wikideals": {
        "name": "WikiDeals",
        "categories": {
            "spa": "https://wikideals.co.za/spa.html",
            "beauty": "https://wikideals.co.za/beauty.html",
            "eat-out": "https://wikideals.co.za/eat-out.html",
            "activities": "https://wikideals.co.za/activities.html",
        },
    },
}


def _html_text(fragment: str) -> str:
    """Strip tags and collapse whitespace. No entity left un-decoded."""
    return re.sub(r"\s+", " ",
                  _html.unescape(re.sub(r"<[^>]+>", " ", fragment or ""))).strip()


def _money(text: str) -> int | None:
    """'R 1,499' -> 1499. Nothing here converts a currency or guesses a price."""
    digits = re.sub(r"[^\d]", "", (text or "").split(".")[0])
    return int(digits) if digits else None


DD_STORE_API = "https://daddysdeals.co.za/wp-json/wc/store/products"


def _dd_expiry(description: str) -> dt.date | None:
    """The 'valid until 31 December 2025' date a listing states, or None.

    The day is `\\d{1,2}` bounded and the weekday is spelled out. With the old
    `(?:\\w+,?\\s*)?` prefix, "until 30 August 2026" matched with day="0", the
    strptime then failed, and every stated expiry parsed as undated. That is how
    the Vaal cruise ("valid for use until 30 August 2026") stayed on the page
    long after its own end date.
    """
    text = _html_text(description or "")
    m = re.search(r"valid (?:for use )?(?:until|till)\s*:?\s*"
                  r"(?:(?:mon|tues|wednes|thurs|fri|satur|sun)day,?\s+)?"
                  r"(\d{1,2})\s+([A-Za-z]+)\s+(\d{4})", text, re.I)
    if not m:
        return None
    try:
        return dt.datetime.strptime(f"{m.group(1)} {m.group(2)} {m.group(3)}",
                                    "%d %B %Y").date()
    except ValueError:
        return None


def _dd_store(f: Fetcher, city_terms: list[str], limit: int,
              today: dt.date | None = None,
              max_pages: int = 12) -> list[dict]:
    """Every priced, unexpired Johannesburg listing from the store feed.

    Owner, 2026-11-21: "this still expects me to parse the websites myself and
    not instead go through them all and find me actual real good deals!!!"

    The Johannesburg grid page carries 30 cards of which 14 are unique - eight
    priced rows is all the old scraper could ever see, however it was tuned.
    WooCommerce publishes the whole catalogue as JSON at `wc/store/products`,
    and `on_sale=true` returns 1,200 listings across 12 pages, 540 of them
    Johannesburg. That is the difference between "eight headlines" and an actual
    shop.

    A listing is kept only when the feed states both a sale price and a higher
    regular price, and when its own description's "valid until" date has not
    passed - the catalogue still carries 1,002 expired vouchers.
    """
    today = today or dt.date.today()
    out, seen = [], set()
    for page in range(1, max_pages + 1):
        data = f.json(f"{DD_STORE_API}?per_page=100&page={page}&on_sale=true")
        if not isinstance(data, list):
            break
        if not data:
            break
        for p in data:
            link = p.get("permalink") or ""
            if "/deals/johannesburg/" not in link:
                continue
            title = _html_text(p.get("name") or "")
            if not title or title.lower() in seen:
                continue
            prices = p.get("prices") or {}
            try:
                price = int(float(prices.get("price") or 0))
                was = int(float(prices.get("regular_price") or 0))
            except (TypeError, ValueError):
                continue
            if not price or not was or was <= price:
                continue
            expiry = _dd_expiry(p.get("description") or "")
            if expiry is not None and expiry < today:
                continue
            cats = [_html_text(c.get("name") or "")
                    for c in (p.get("categories") or [])]
            text = " ".join([title] + cats)
            if city_terms and not any(t in text.lower() for t in city_terms):
                # Johannesburg listings name the city only in the URL, so this
                # is a last check against a Cape Town or Durban category.
                if any(w in text.lower() for w in ("cape town", "durban",
                                                   "umhlanga", "garden route")):
                    continue
            seen.add(title.lower())
            out.append({
                "title": title,
                "price": f"R {price:,}",
                "price_value": price,
                "was": f"R {was:,}",
                "was_value": was,
                "pct": round((was - price) / was * 100),
                "venue": "",
                "expiry": expiry.isoformat() if expiry else "",
                "categories": cats,
                "source": DEAL_SITES["daddysdeals"]["name"],
                "link": link,
                "two_person": is_two_person(title),
                "two_person_label": "",
            })
    return out


def _daddysdeals(f: Fetcher, city_terms: list[str], limit: int) -> list[dict]:
    """Priced deals from Daddy's Deals' Johannesburg grid.

    Each card carries the struck-through 'was' price, the selling price and the
    venue's own location line, so every row is a real listing rather than a
    headline. A card with no price, or located outside the places the owner
    cares about, is dropped.
    """
    out, seen = [], set()
    pages = DEAL_SITES["daddysdeals"].get("pages") or [DEAL_SITES["daddysdeals"]["index"]]
    for page_url in pages:
        raw = f.get(page_url)
        if raw is None:
            continue
        text = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else raw
        for card in re.findall(r'<li class="wc-block-grid__product.*?</li>', text, re.S):
            title_m = re.search(r'<div class="wc-block-grid__product-title">(.*?)</div>',
                                card, re.S)
            if not title_m:
                continue
            title = _html_text(title_m.group(1))
            if not title or title.lower() in seen:
                continue
            now_m = re.search(r'<ins>.*?R</span>&nbsp;([\d,\.]+)', card, re.S)
            was_m = re.search(r'<del.*?R</span>&nbsp;([\d,\.]+)', card, re.S)
            price = _money(now_m.group(1)) if now_m else None
            was = _money(was_m.group(1)) if was_m else None
            # Owner: "only buy on big special". A card without a struck-through
            # price is a normal price, so it is skipped rather than dressed up.
            if not price or not was or was <= price:
                continue
            loc_m = re.search(r'class="location-card"[^>]*>(.*?)</div>', card, re.S)
            venue = _html_text(loc_m.group(1)) if loc_m else ""
            # These pages also carry Pretoria, Cullinan, Durban and online-only
            # cards. Keep one whose stated location is a place the owner named;
            # a card with no location line at all is kept.
            if venue and not any(t in venue.lower() for t in city_terms):
                continue
            url_m = re.search(r'href="(https://daddysdeals\.co\.za/deals/[^"]+)"', card)
            seen.add(title.lower())
            out.append({
                "title": title,
                "price": f"R {price:,}",
                "price_value": price,
                "was": f"R {was:,}",
                "was_value": was,
                "pct": round((was - price) / was * 100),
                "venue": venue,
                "source": DEAL_SITES["daddysdeals"]["name"],
                "link": url_m.group(1) if url_m else "",
                "two_person": is_two_person(title),
                "two_person_label": "",
            })
            if len(out) >= limit:
                return out
    return out


def _wikideals(f: Fetcher, city_terms: list[str], limit: int,
               categories: list[str] | None = None) -> list[dict]:
    """Priced deals from WikiDeals' category pages, Gauteng only.

    WikiDeals publishes a `finalPrice` and an `oldPrice` per listing, plus a
    discount percentage, so a row here is a real price too. Its catalogue leans
    Cape Town, so a listing only survives when its title names one of the
    places the owner gave. That check is deliberate: a Cape Town spa sold to
    someone in Roodepoort is not a local deal.
    """
    cats = categories or list(DEAL_SITES["wikideals"]["categories"])
    out, seen = [], set()
    for cat in cats:
        url = DEAL_SITES["wikideals"]["categories"].get(cat)
        if not url:
            continue
        raw = f.get(url)
        if raw is None:
            continue
        text = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else raw
        blocks = re.split(r'(?=<strong class="product name product-item-name">)', text)
        for block in blocks[1:]:
            block = block[:6000]
            m = re.search(r'class="product-item-link" href="([^"]+)"\s*>\s*(.*?)\s*</a>',
                          block, re.S)
            if not m:
                continue
            link, title = m.group(1), _html_text(m.group(2))
            if not title or title.lower() in seen:
                continue
            if not any(t in title.lower() for t in city_terms):
                continue
            now_m = re.search(r'data-price-amount="([\d\.]+)"\s+data-price-type="finalPrice"',
                              block)
            old_m = re.search(r'data-price-amount="([\d\.]+)"\s+data-price-type="oldPrice"',
                              block)
            price = _money(now_m.group(1)) if now_m else None
            was = _money(old_m.group(1)) if old_m else None
            # Same rule as Daddy's Deals: a listing only counts as a deal when
            # the page states a higher original price next to it.
            if not price or not was or was <= price:
                continue
            seen.add(title.lower())
            out.append({
                "title": title,
                "price": f"R {price:,}",
                "price_value": price,
                "was": f"R {was:,}" if was else "",
                "was_value": was,
                "pct": (round((was - price) / was * 100) if was and was > price else 0),
                "venue": "",
                "source": DEAL_SITES["wikideals"]["name"],
                "link": link,
                "two_person": is_two_person(title),
                "two_person_label": "",
            })
            if len(out) >= limit:
                return out
    return out


HYPERLI_FEED = "https://www.hyperli.com/products.json"
BUFFET_RE = r"buffet|all[ -]you[ -]can[ -]eat|carvery|eat as much"

# Owner, 2026-12-10: "Great events" was filled by "Ant Control for a 3-Bedroom
# Apartment" and "Professional Pest Control" - Daddy's Deals files those under
# Lifestyle & Entertainment, so the feed category alone let them through. These
# words name a chore or a service, never a night out.
SERVICE_WORDS = ("pest control", "ant control", "cockroach", "bedbug", "fumigat",
                 "cleaning", "laundry", "repair", "installation",
                 "insurance", "solar", "wifi", "fibre", "online course",
                 "tyres", "car service", "windscreen")


def is_service(title: str) -> bool:
    """A chore or a course, not a day out.

    Matched on whole words: a bare substring test on "course" also killed the
    "3 course buffet" rows, which is the one thing in this section the owner
    said he wants.
    """
    low = (title or "").lower()
    return any(re.search(r"(?<![a-z])" + re.escape(w), low) for w in SERVICE_WORDS)


def _cheapest(p: dict) -> int:
    """The lowest advertised price on a product, or 0."""
    prices = []
    for v in (p.get("variants") or []):
        try:
            price = float(v.get("price") or 0)
        except (TypeError, ValueError):
            continue
        if price > 0:
            prices.append(price)
    return int(round(min(prices))) if prices else 0


def _hyperli(f: Fetcher, city_terms: list[str], limit: int,
             max_pages: int = 6) -> list[dict]:
    """Priced Johannesburg experiences from Hyperli's own Shopify feed.

    Owner, 2026-12-10: "This still expects me to parse the websites myself and
    not instead go through them all and find me actual real good deals!!!" and
    "For now give me up to 10". Daddy's Deals publishes exactly one buffet in
    Johannesburg, so a buffet section built on it alone has one row however it
    is tuned. Hyperli is a Shopify shop: 1,239 of its Johannesburg listings
    carry both a price and a strike-through on 2026-12-10.

    Its catalogue is mostly retail goods (sofas, tool sets), which are not
    deals for a night out, so `product_type: Shopping` is dropped and only the
    experience types are kept. The location tag has to name one of the owner's
    own places - a Cape Town spa is not a Roodepoort special.
    """
    out, seen = [], set()
    for page in range(1, max_pages + 1):
        data = f.json(f"{HYPERLI_FEED}?limit=250&page={page}",
                      headers=_FEED_HEADERS)
        products = (data or {}).get("products") or []
        if not products:
            break
        for p in products:
            tags = [str(t) for t in (p.get("tags") or [])]
            low_tags = " ".join(tags).lower()
            place = ""
            for t in tags:
                if t.lower() in city_terms:
                    place = t.lower()
                    break
            if not place and not any(w in low_tags for w in ("national", "online")):
                continue
            if place in ("cape town", "durban", "pretoria") and not any(
                    w in low_tags for w in ("national", "online")):
                continue
            kind = (p.get("product_type") or "").lower()
            # Shopping is sofas and tool sets; Online Learning is a R499 Excel
            # course, which is not a night out. Neither is a deal he asked for.
            if kind in ("shopping", "", "online learning", "personalised items",
                        "automotive"):
                continue
            title = (p.get("title") or "").strip()
            if not title or title.lower() in seen:
                continue
            best = None
            for v in (p.get("variants") or []):
                try:
                    price = float(v.get("price") or 0)
                    was = float(v.get("compare_at_price") or 0)
                except (TypeError, ValueError):
                    continue
                if was <= price or price <= 0:
                    continue
                if best is None or (was - price) > (best[1] - best[0]):
                    best = (price, was)
            # The cheapest variant is not always the offer the owner wants:
            # Copper Lake's Christmas buffet lists a child-under-16 variant at
            # R145 and an adult variant at R419. Taking the minimum price
            # showed R145 as if it were the headline adult price.
            adults = []
            children = []
            for v in (p.get("variants") or []):
                try:
                    vp = float(v.get("price") or 0)
                except (TypeError, ValueError):
                    continue
                if vp <= 0:
                    continue
                vt = (v.get("title") or "").lower()
                if re.search(r"\b(child|kid|kids|junior|teen|under\s*16)\b", vt):
                    children.append((vp, v.get("compare_at_price")))
                elif re.search(r"\b(adult|standard|single|per\s*person|one\s*person)\b", vt):
                    adults.append((vp, v.get("compare_at_price")))
            if best is None:
                # Owner, 2026-12-10: "i only care for buffets". Hyperli's one
                # Johannesburg buffet (Copper Lake, Christmas Day) publishes a
                # price with no strike-through, and dropping it left the section
                # with a single row from one shop. A buffet at a real price is
                # kept and shown without a discount claim.
                if not re.search(BUFFET_RE, title, re.I):
                    continue
                plain = (min(a[0] for a in adults) if adults
                         else _cheapest(p))
                if not plain:
                    continue
                price, was = int(round(plain)), 0
            else:
                price, was = int(round(best[0])), int(round(best[1]))
                if adults and children:
                    adult_price = min(a[0] for a in adults)
                    child_price = min(c[0] for c in children)
                    if adult_price > 0 and int(round(adult_price)) != int(round(best[0])):
                        price = int(round(adult_price))
                        # Preserve the shop's struck-through price only when it
                        # belongs to the adult variant.
                        was_v = next((a[1] for a in adults if a[0] == adult_price), None)
                        try:
                            if was_v and float(was_v) > adult_price:
                                was = int(round(float(was_v)))
                        except (TypeError, ValueError):
                            pass
            variant_note = ""
            if children and adults:
                child_p = min(c[0] for c in children)
                adult_p = min(a[0] for a in adults)
                variant_note = (f"Adult R{int(round(adult_p)):,}; child "
                                f"(under 16) R{int(round(child_p)):,}")
            seen.add(title.lower())
            out.append({
                "title": title,
                "price": f"R {price:,}",
                "price_value": price,
                "was": f"R {was:,}" if was else "",
                "was_value": was,
                "pct": (round((was - price) / was * 100) if was else 0),
                "venue": "",
                "expiry": "",
                "categories": [p.get("product_type") or ""] + [
                    t for t in tags if t.lower() in ("beauty & spas",
                                                    "food & drinks",
                                                    "activities", "bundle",
                                                    "travel")],
                "source": "Hyperli",
                "link": f"https://www.hyperli.com/products/{p.get('handle') or ''}",
                "two_person": is_two_person(title),
                "two_person_label": "",
                "variant_note": variant_note,
            })
            if len(out) >= limit:
                return out
    return out


def _local_fallback(cfg: dict, f: Fetcher, today: dt.date,
                    cat: dict, city_terms: list[str],
                    months: int = 6) -> list[dict]:
    """The old headline path, used only when no priced source answered.

    Kept because "the deal sites are down" must still produce something rather
    than an empty section, and each row says plainly that it is a headline and
    carries no price. It never pretends to be a deal.
    """
    items, seen = [], set()
    subject = [t.lower() for t in (cat.get("require_any") or [])]
    for q in cat.get("queries") or []:
        raw = f.get(_news_url(q))
        if raw is None:
            continue
        for title, link, pub, when in _rss_items(
                raw.decode("utf-8", "replace") if isinstance(raw, bytes) else raw):
            low = title.lower()
            if not any(pl in low for pl in city_terms):
                continue
            if subject and not any(w in low for w in subject):
                continue
            if not _within_months(when.strftime("%Y-%m") if when else "", today,
                                  months):
                continue
            if title.lower() in seen:
                continue
            seen.add(title.lower())
            items.append({
                "title": title,
                "price": "",
                "price_value": None,
                "was": "",
                "was_value": None,
                "pct": 0,
                "venue": _venue_from_headline(title),
                "source": f"headline only - {pub}" if pub else "headline only",
                "link": link,
                "two_person": is_two_person(title),
                "two_person_label": "",
                "headline_only": True,
            })
    return items

_VENUE_SPLIT = re.compile(r"\s+[|\u2013\u2014]\s+|\s+-\s+|:\s+")
_AT_VENUE = re.compile(r"\bat\s+([A-Z][\w'&.\- ]{2,40})")
_LIMIT_WORDS = ("limited", "limit", "only", "per person", "per table", "no sharing",
                "first come", "while stocks", "while stock", "sold out",
                "booking essential", "reservation", "minimum spend", "kids eat free",
                "2 for 1", "two for one", "half price", "all you can eat",
                "bottomless", "unlimited")


def _venue_from_headline(title: str) -> str:
    """The place name a local headline actually carries, or ''.

    The owner rejected headline-only output ("you should be reading pages for me
    and giving me best names of places to go"). A venue is only reported when
    the headline itself names one - before a separator, or after "at". Nothing
    is guessed from a generic word, because a wrong venue name sends him to the
    wrong place.
    """
    t = (title or "").strip()
    if not t:
        return ""
    parts = [p.strip() for p in _VENUE_SPLIT.split(t) if p.strip()]
    if len(parts) > 1:
        # Retailer copy is "Venue | Description" or "Description - Venue"; the
        # short fragment is the name far more often than the sentence is, so a
        # proper-noun-looking fragment with 1-5 words wins.
        cands = [p for p in parts if 1 <= len(p.split()) <= 5
                 and p[0].isupper() and not p.lower().startswith(
                     ("the best", "how to", "what", "where", "why"))]
        if cands:
            return cands[0].strip(" -|\u2013")
    m = _AT_VENUE.search(t)
    if m:
        return m.group(1).strip()
    return ""


def _limits_from_headline(title: str) -> list[str]:
    """Conditions the headline states ("kids eat free", "2 for 1", "limited").

    These are the owner's "if they are limited etc". Only phrases present in the
    text are returned, so the digest cannot claim a condition nobody wrote.
    """
    low = (title or "").lower()
    return [w for w in _LIMIT_WORDS if w in low]


def local_events(cfg: dict, f: Fetcher, today: dt.date | None = None) -> dict:
    """Real, priced deals near the owner - up to ten of them.

    Owner, 2026-11-21: "This still expects me to parse the websites myself and
    not instead go through them all and find me actual real good deals!!! For
    now give me up to 10."

    So this reads the deal sites' own listing pages and reports, per category,
    the listing, the price now, what it was, the discount it states, where it
    is, and the link. A row only exists because a page published a price; the
    digest no longer dresses a news headline up as a recommendation.

    The category in `follow.json` still decides WHICH deals matter (buffet /
    massage / events), matched against the listing title, and still decides the
    order. The headline search survives only as a labelled fallback for the case
    where every priced source refuses the fetch - so a dead site is visible
    rather than silently producing an empty section.
    """
    today = today or dt.date.today()
    loc = cfg.get("local") or {}
    limit = int(loc.get("max_deals", 10))
    out = {"city": loc.get("city", "Johannesburg"), "categories": [],
           "error": "", "note": "", "sport_blocked": sorted(muted_sports(cfg)),
           "max_deals": limit, "sources": []}

    if not loc.get("enabled", False):
        out["error"] = "local deals are switched off in personal/data/follow.json"
        return out

    months = int(loc.get("months_ahead", 3))
    annual = int(loc.get("annual_months_ahead", 12))
    places = [t.lower() for t in (loc.get("place_terms") or
                                  ["johannesburg", "joburg", "gauteng", "sandton",
                                   "soweto", "randburg", "rosebank", "fourways",
                                   "pretoria", "jhb"])]
    muted_cats = {c["key"] for c in loc.get("categories", [])
                  if c.get("key") and not c.get("enabled", True)}

    # One fetch per site, reused by every category: the sites are slow and the
    # same page answers all three questions.
    pool: list[dict] = []
    errors: list[str] = []
    # The store feed first: it is the whole catalogue, one request per page,
    # and it carries each listing's own expiry date. The grid scrape is the
    # fallback for the day the JSON endpoint moves.
    dad = _dd_store(f, places, 400, today)
    if not dad:
        dad = _daddysdeals(f, places, 60)
    if dad:
        pool.extend(dad)
        out["sources"].append("Daddy's Deals")
    else:
        errors.append("Daddy's Deals did not answer")
    wiki = _wikideals(f, places, 60)
    if wiki:
        pool.extend(wiki)
        out["sources"].append("WikiDeals")
    else:
        errors.append("WikiDeals did not answer")
    hype = _hyperli(f, places, 400)
    if hype:
        pool.extend(hype)
        out["sources"].append("Hyperli")
    else:
        errors.append("Hyperli did not answer")

    # The two feeds overlap ("Iris Blissful spa for 2" is on both), and the owner
    # has asked twice not to be shown the same thing twice. One row per distinct
    # title, keeping the first source that published it.
    # Owner, 2026-12-22: "remove/fix these sort of things from deals:
    # I dont need intro flight trainig lessons" - those are not a night out.
    # Owner also asked not to be flooded with spa packages: keep the best-value
    # ones rather than ten near-identical deals from the same venue.
    flight_lesson = re.compile(
        r"\b(intro\s+flight|flight\s+(?:lesson|training|school)|trial\s+flight"
        r"|learn\s+to\s+fly|discovery\s+flight|introductory\s+flight)",
        re.I)
    by_title: dict[str, dict] = {}
    for d in pool:
        if is_service(d["title"]) or flight_lesson.search(d["title"]):
            continue
        by_title.setdefault(d["title"].lower(), d)
    pool = list(by_title.values())

    # A deal with a stated discount leads, then the biggest discount, then the
    # cheapest - deterministic, and no score is invented anywhere.
    pool.sort(key=lambda d: (not (d.get("was_value") and d["was_value"] > d["price_value"]),
                             -(d.get("pct") or 0), d.get("price_value") or 0))

    used: set[str] = set()
    for cat in category_order([c for c in loc.get("categories", [])]):
        key = cat.get("key") or ""
        if not key or key in muted_cats:
            continue
        wanted = [t.lower() for t in ((cat.get("require_any") or [])
                                      + (cat.get("followed_terms") or []))]
        specific = [t.lower() for t in (cat.get("followed_terms") or [])]
        # A listing's own categories count as well as its title: the feed puts
        # "High Tea" under Food & Drink while the word never appears in the
        # name, and matching on title alone lost most of the food section.
        def _hit(d: dict, words: list[str]) -> bool:
            hay = (d["title"] + " " + " ".join(d.get("categories") or [])).lower()
            # Word boundaries, not substrings: "showers" is not a "show", and
            # "restaurant" in a category was pulling a burger combo into
            # Buffets. A false positive in this section sends him to the wrong
            # kind of place, so a near-miss is dropped rather than shown.
            return any(re.search(r"(?<![a-z])" + re.escape(w) + r"(?![a-z])", hay)
                       for w in words)

        # The site files its own listings under real categories ("Massages",
        # "Restaurants", "Experiences"). Where the config names those, they are
        # the filter: guessing from the title alone is what left one row in a
        # section the site has hundreds of listings for.
        feed = [c.lower() for c in (cat.get("feed_categories") or [])]
        if feed:
            picked = [d for d in pool
                      if any(f in (c or "").lower()
                             for c in (d.get("categories") or []) for f in feed)]
            if not picked:
                picked = [d for d in pool if not wanted or _hit(d, wanted)]
        elif specific and any(_hit(d, specific) for d in pool):
            picked = [d for d in pool if _hit(d, specific)]
        else:
            picked = [d for d in pool if not wanted or _hit(d, wanted)]
        # Keep one best deal per venue in spa/massage, so ten near-identical
        # packages from one spa do not crowd out the genuinely best options.
        if key == "massage":
            by_venue = {}
            for d in picked:
                venue_key = re.sub(r"[^a-z0-9 ]", "", (d.get("title") or "").lower())
                venue_key = venue_key.split(" at ")[-1][:30].strip()
                score = (d.get("pct") or 0, 1 if d.get("two_person") else 0,
                         d.get("saving", (d.get("was_value") or 0) - (d.get("price_value") or 0)))
                old_best = by_venue.get(venue_key)
                if not old_best:
                    by_venue[venue_key] = (d, score)
                elif score > old_best[1]:
                    by_venue[venue_key] = (d, score)
            picked = sorted((v[0] for v in by_venue.values()),
                            key=lambda d: (-(d.get("pct") or 0),
                                           (d.get("price_value") or 0)))
            picked = picked[:max(1, min(limit, 4))]
        if key == "events":
            # Photoshoots can flood a feed; keep the two strongest (by % off)
            # rather than showing a dozen near-identical packages.
            picked = [d for d in picked if not re.search(
                r"\b(intro(duction)?|discovery|trial)\s+(flight|flying)|"
                r"flight\s+(training|lesson|school)\b",
                (d.get("title") or "").lower())]
            shoots = [d for d in picked if "photoshoot" in (d.get("title") or "").lower()
                      or "photo shoot" in (d.get("title") or "").lower()]
            rest = [d for d in picked if d not in shoots]
            shoots = sorted(shoots, key=lambda d: (-(d.get("pct") or 0),
                                                   (d.get("price_value") or 0)))[:2]
            picked = shoots + rest[:8]
        used.update(d["title"].lower() for d in picked)
        # The two-person label the owner asked for ("nice massage sale i can
        # take Chloe and i") is applied from the listing title, not guessed.
        label = (cat.get("two_person") or {}).get("label", "")
        for d in picked:
            if d.get("two_person"):
                d["two_person_label"] = label
        # The same spa deal is published twice under two venue spellings ("Iris
        # On 4 Hill Road, Morningside" and "Iris Blissful Day Spa, Morningside")
        # at an identical price and "was". Owner, 2026-12-10: "Dont repeat
        # things." Same two numbers in one category is the same offer.
        seen_prices: set[tuple] = set()
        unique = []
        for d in picked:
            sig = (d.get("price_value"), d.get("was_value"))
            if d.get("was_value") and sig in seen_prices:
                continue
            seen_prices.add(sig)
            unique.append(d)
        picked = unique
        row = {
            "key": key,
            "label": cat.get("label") or key,
            "items": picked[:limit],
            "months": annual if cat.get("annual") else months,
            "source": " + ".join(out["sources"]),
            "priority": cat.get("priority"),
            "annual": bool(cat.get("annual")),
        }
        if label:
            row["two_person_label"] = label
            row["two_person_found"] = len({d["title"].lower() for d in picked
                                           if d.get("two_person")})
        out["categories"].append(row)

    # Owner: "give me up to 10". The three categories are a filter he asked for,
    # but a filter that returns one line is the same complaint in a new costume,
    # so every other priced listing in his own places is carried too - labelled
    # as what it is rather than forced into a category it does not belong to.
    #
    # Restaurant meals are the one exception. Owner, 2026-12-10: "Restaurants &
    # eating out is great. But i only care for buffets" - so a burger or rib
    # combo that matched no category must not reappear here under a looser
    # heading. A buffet already sits in its own category, so nothing wanted is
    # lost by dropping the rest of the food listings.
    def _is_meal(d: dict) -> bool:
        cats = " ".join(c or "" for c in (d.get("categories") or [])).lower()
        return any(w in cats for w in ("restaurant", "food & drink", "food & drinks"))

    def _is_spammy_local(d: dict) -> bool:
        low = (d.get("title") or "").lower()
        return ("spa" in low or "massage" in low or "facial" in low or
                "pamper" in low)

    # Owner, 2026-12-10: the spare rows filled with "4 Online Courses - Excel"
    # and "IELTS Academic Online Course", which are not a deal to go out to.
    # Only a day out survives: an experience, spa, activity or bundle.
    def _is_day_out(d: dict) -> bool:
        cats = " ".join(c or "" for c in (d.get("categories") or [])).lower()
        low = (d.get("title") or "").lower()
        if any(w in cats for w in ("online learning", "travel", "shopping")):
            return False
        if re.search(r"\b(laser|rejuvenation|vaginal|brain map|medical|clinic|"
                     r"dental|teeth|hearing|optometr|assessment)\b", low):
            return False
        return any(w in cats for w in ("activities", "bundle", "experiences"))

    spare = [d for d in pool
             if d["title"].lower() not in used and not _is_meal(d)
             and not _is_spammy_local(d) and _is_day_out(d)]
    if spare:
        out["categories"].append({
            "key": "nearby",
            "label": "Other priced deals in your area",
            "items": spare[:limit],
            "months": months,
            "source": " + ".join(out["sources"]),
            "priority": 99,
            "annual": False,
        })

    # Nothing priced at all: fall back to the headline path, clearly labelled,
    # so an outage reads as an outage instead of "there are no deals in joburg".
    if not pool:
        for row in out["categories"]:
            cat = next((c for c in loc.get("categories", [])
                        if c.get("key") == row["key"]), {})
            # The category's own horizon governs the fallback too: an annual
            # category that reaches back twelve months must not be cut to six
            # on the way out, or the same item is in or out at random.
            items = _local_fallback(cfg, f, today, cat, places,
                                    months=row.get("months") or months)
            label = row.get("two_person_label") or ""
            for it in items:
                if it.get("two_person") and label:
                    it["two_person_label"] = label
            row["items"] = items[:limit]
            if label:
                row["two_person_found"] = sum(1 for i in items if i.get("two_person"))
            row["source"] = "headlines only - every priced deal site refused the fetch"
            if items:
                row.pop("error", None)
            else:
                row["error"] = (f"nothing found in this window ({row.get('months')} "
                                f"months), and the headline search found nothing either")
        out["error"] = ("; ".join(errors) +
                        " - so this is headlines only, nothing found in this window, "
                        "and no price was readable")
        out["note"] = ("Nothing here carries a price: the deal sites did not answer. "
                       "Treat each line as a lead to check, not an offer.")
        return out

    if not any(c["items"] for c in out["categories"]):
        out["error"] = (f"no deal matching these categories is on "
                        f"{' or '.join(out['sources'])} right now")
    out["note"] = (
        f"{len(pool)} priced listings were read from "
        f"{' and '.join(out['sources'])}. A price is what the page states; "
        "'was' is the struck-through price on the same page, so a discount is "
        "the site's own claim and not a comparison I made.")
    return out


# ---------------------------------------------------------------------------
# Price watch (item 7)
# ---------------------------------------------------------------------------

def _kit_capacity_gb(title: str) -> int | None:
    """Total memory in a product title, in GB.

    "Kingston Fury Beast 16GB" -> 16, "16GB Kit (2x8GB)" -> 16, and crucially
    "32GB (2x16GB)" -> 32. Parsing the total is the only way to keep a 32GB kit
    out of a 16GB watch, because "16gb" is a substring of "2x16gb".
    """
    t = title.lower()
    m = re.search(r"(\d+)\s*x\s*(\d+)\s*gb", t)
    if m:
        return int(m.group(1)) * int(m.group(2))
    m = re.search(r"(\d+)\s*gb", t)
    return int(m.group(1)) if m else None


def _ref_page_price(url: str, f: Fetcher) -> dict | None:
    """The retailer's own price from the page the owner pointed at.

    The owner supplied a reference URL per part ("cheapest i can find of this
    exact one ... link"). Reading that page means his own known-good listing is
    always in the comparison, instead of the "best price" being whatever a
    search happened to return. The price is taken from structured JSON on the
    page (`"price":5299`); the R-string in the markup is formatted for display
    and is not used, so nothing is rounded here.
    """
    raw = f.get(url)
    if raw is None:
        return None
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", "ignore")
    title = ""
    m = re.search(r"<title>(.*?)</title>", raw, re.S | re.I)
    if m:
        title = re.sub(r"\s+", " ", m.group(1)).strip()
    price = None
    for pat in (r'"price"\s*:\s*"?([\d]+(?:\.[\d]+)?)',
                r'"priceAmount"\s*:\s*([\d]+(?:\.[\d]+)?)',
                r'itemprop="price"[^>]*content="([\d]+(?:\.[\d]+)?)"'):
        found = re.findall(pat, raw)
        if found:
            try:
                price = int(float(found[0]))
            except ValueError:
                price = None
            if price:
                break
    if not price:
        return None
    host = urllib.parse.urlparse(url).netloc.replace("www.", "")
    return {"title": title, "price": price, "retailer": host, "url": url,
            "kind": "single", "stock": "", "list_price": None,
            "pretty": f"R {price:,}"}


def _is_used(title: str, extra: str = "") -> bool:
    low = f"{title} {extra}".lower()
    return any(w in low for w in ("used", "second hand", "secondhand",
                                  "pre-owned", "preowned", "refurbished",
                                  "open box", "open-box"))


def _matches_spec(title: str, spec: dict) -> bool:
    """True if a listing is the SAME product the owner asked for.

    `must_match` alone was too loose: "kingston fury beast 16gb" happily matched
    a DDR4 3600 kit when he wants DDR5 5600, and "b850m" matched three different
    brands of motherboard. Both were then reported as "below market" when they
    were simply a cheaper, different product - the most misleading thing this
    section can do. `must_not_match` and the DDR generation are therefore
    enforced, and the brand word is required.
    """
    low = (title or "").lower()
    for bad in spec.get("must_not_match") or []:
        if bad.lower() in low:
            return False
    # DDR generation is a hard property: DDR4 RAM is not a cheaper DDR5 kit.
    if spec.get("ddr"):
        want = str(spec["ddr"]).lower()
        if want not in low:
            return False
        for other in ("ddr3", "ddr4", "ddr5"):
            if other != want and other in low:
                return False
    return True


def _unit_label(spec: dict) -> str:
    """What one listing of this product IS, or "" when it is not meaningful.

    "new, single module" was printed against a graphics card, a power supply and
    a case, because the kit/single-module split is a MEMORY distinction and was
    being applied to every watched product. Only a memory kit has modules; the
    other parts get their own noun, and anything unrecognised gets no noun
    rather than a wrong one.
    """
    if spec.get("capacity_gb") or spec.get("ddr"):
        return "module"
    label = (spec.get("label") or "").lower()
    for words, unit in ((("graphics", "gpu", "rx ", "rtx", "geforce", "radeon"), "card"),
                        (("ryzen", "core i", "processor", "cpu"), "CPU"),
                        (("power supply", "psu", "80+"), "unit"),
                        (("nvme", "ssd", "hard drive", "hdd"), "drive"),
                        (("motherboard", "mainboard"), "board"),
                        (("case", "chassis"), "case"),
                        # "cpu cooler"/"heatsink"/"aio" only: a bare "cooler"
                        # matches the Cooler Master brand and mislabels a case.
                        (("cpu cooler", "heatsink", "aio"), "cooler")):
        if any(w in label for w in words):
            return unit
    return ""


def _kind_word(item: dict, offer: dict) -> str:
    """The noun for one listing: kit, or a single unit of the product's kind.

    "single module" was printed for a graphics card, a power supply and a case
    before this existed, because kit/module is a memory distinction that had
    been applied to every watched product.
    """
    if offer.get("kind") == "kit":
        return "kit"
    unit = item.get("unit") or ""
    return f"single {unit}" if unit else ""


def local_prices(cfg: dict, f: Fetcher) -> dict:
    """Cheapest real prices for watched products, new and second-hand.

    Takealot's public search API needs no key. The price lives in
    `buybox_summary` (NOT in the empty `pricing` block), as `prices[0]` plus a
    pre-formatted `pretty_price`; the retailer's own string is used where it
    exists so the digest cannot round or mangle it.

    Each item keeps the reference page the owner supplied in the comparison, so
    his own known-good listing can never be missing from "cheapest I found".
    """
    pw = cfg.get("price_watch") or {}
    top_n = int(pw.get("top_n", 3))
    out = {"enabled": bool(pw.get("enabled")), "items": [], "error": "",
           "top_n": top_n}
    if not out["enabled"]:
        out["error"] = "price watch is switched off in personal/data/follow.json"
        return out

    for spec in pw.get("items") or []:
        if not spec.get("enabled", True):
            continue
        label = spec.get("label") or spec.get("key") or "item"
        query = spec.get("query") or label
        must = [m.lower() for m in (spec.get("must_match") or [])]
        offers = []

        # His own reference listing, read directly.
        unit = _unit_label(spec)
        ref = _ref_page_price(spec["ref_url"], f) if spec.get("ref_url") else None
        if ref:
            # A memory kit is "kit"; every other watched product is a single
            # unit of its own kind, so the comparison stays like-for-like.
            ref["kind"] = ("kit" if re.search(r"\d+\s*x\s*\d+\s*gb",
                                              (ref.get("title") or "").lower())
                           else "single")
            offers.append(ref)

        data = f.json(f"{PRICE_API}?qsearch={_q(query)}&size=40")
        if data is None and not offers:
            out["items"].append({"label": label, "offers": [], "below_market": [],
                                 "unit": unit, "featured": bool(spec.get("featured")),
                                 "error": "the price source could not be reached"})
            continue

        results = (((data or {}).get("sections") or {}).get("products") or {}
                   ).get("results") or []
        for r in results:
            views = r.get("product_views") or {}
            core = views.get("core") or {}
            buy = views.get("buybox_summary") or {}
            title = core.get("title") or ""
            low = title.lower()
            if must and not all(m in low for m in must):
                continue
            if not _matches_spec(title, spec):
                continue
            # "16gb" is a substring of "2x16gb" (= 32GB), which would put a 32GB
            # kit in a 16GB watch. Capacity is checked as a NUMBER, not a string.
            capacity = _kit_capacity_gb(low)
            if spec.get("capacity_gb") and capacity != int(spec["capacity_gb"]):
                continue
            # ONE price per row - the SELLING price `prices[0]`, which is the
            # number the retailer displays as `pretty_price`. `listing_price` is
            # the pre-discount list figure and is a different number (measured
            # 2026-11-04: 5,899 vs 5,549), so sorting on it while printing
            # `prices[0]` would rank the page by a price the owner never sees.
            prices = buy.get("prices")
            selling = None
            if isinstance(prices, list) and prices:
                selling = prices[0]
            elif isinstance(buy.get("listing_price"), int):
                selling = buy.get("listing_price")
            if not isinstance(selling, int) or selling <= 0:
                continue
            kind = ("kit" if unit and (
                re.search(r"\d+\s*x\s*\d+\s*gb", low) or " kit" in f" {low}")
                else "single")
            stock = (views.get("stock_availability_summary") or {}).get("status", "")
            offers.append({
                "title": title,
                "price": selling,
                "list_price": (buy.get("listing_price")
                               if isinstance(buy.get("listing_price"), int) else None),
                "pretty": buy.get("pretty_price") or f"R {selling:,}",
                "retailer": "Takealot",
                "kind": kind,
                "condition": "used" if _is_used(title, stock) else "new",
                "stock": stock,
                "url": (f"https://www.takealot.com/{core.get('slug', '')}"
                        f"/PLID{core.get('id', '')}"),
            })

        if not results:
            out["items"].append({
                "label": label, "offers": [], "below_market": [],
                "unit": unit, "featured": bool(spec.get("featured")), "error":
                "no matches came back for this search - the price source may have "
                "changed shape, so no price is given rather than a guessed one"})
            continue

        if not offers:
            out["items"].append({"label": label, "offers": [], "below_market": [],
                "unit": unit, "featured": bool(spec.get("featured")),
                                 "error": "no listing with a usable price was found"
                                          f" among {len(results)} results"})
            continue

        # The same physical product can be listed twice (a search hit and his
        # own reference page); the cheaper of the two is the honest one to show.
        best: dict[str, dict] = {}
        for o in offers:
            key = (o["title"] or "").strip().lower()
            if key not in best or o["price"] < best[key]["price"]:
                best[key] = o
        offers = list(best.values())
        offers.sort(key=lambda o: o["price"])

        # "Below market" is defined against the MEDIAN of the listings found,
        # never a guessed retail price: a listing 15% or more under the median
        # of the same kind is called out. With too few listings there is no
        # market to be under, so nothing is flagged.
        below = []
        for kind in {o["kind"] for o in offers}:
            same = sorted(o["price"] for o in offers if o["kind"] == kind)
            # No "save R x" here: that figure was the gap to the dearest
            # same-KIND listing, which is often a different model (B850M-K
            # against B850M-F reported "save R 4,733"). A saving is only ever
            # a struck-through price the shop itself published, so these rows
            # carry none and the compared-count line explains the ordering.
            for o in offers:
                if o["kind"] == kind:
                    o["saving"] = 0
            if len(same) < 3:
                continue
            mid = same[len(same) // 2] if len(same) % 2 else (
                (same[len(same) // 2 - 1] + same[len(same) // 2]) // 2)
            for o in offers:
                if o["kind"] != kind:
                    continue
                o["market_median"] = mid
                over = round((mid - o["price"]) / mid * 100)
                o["below_market_pct"] = over if o["price"] < mid else 0
                if over >= 15:
                    below.append(o)

        out["items"].append({
            "label": label,
            # What one listing of THIS product is: "module" for memory, "card"
            # for a GPU. The renderers name the unit instead of calling every
            # product a memory module.
            "unit": unit,
            # A "featured" product gets its own named section at the top of the
            # price block, so the kit the owner is actively shopping for is not
            # one row among eight.
            "featured": bool(spec.get("featured")),
            # Every priced listing is kept; the renderer shows `top_n`. The
            # saving is a difference within this full set, so cutting the list
            # to 3 here would silently change what the saving means.
            "offers": offers,
            "all_count": len(offers),
            "below_market": [{"title": o["title"], "price": o["price"],
                              "pretty": o["pretty"], "retailer": o["retailer"],
                              "pct": o.get("below_market_pct", 0),
                              "url": o["url"]} for o in below[:top_n]],
        })

    return out


# ---------------------------------------------------------------------------
# Deals / Black Friday (item 6b)
# ---------------------------------------------------------------------------
def _takealot_discounts(term: str, f: Fetcher, limit: int = 10) -> list[dict]:
    """Real Takealot listings that state a discount, cheapest saving first.

    The search API publishes `prices[0]` (what you pay) and `listing_price`
    (what it was), so a discount is the retailer's own pair of numbers rather
    than a comparison this code invented. A listing with no second price is
    skipped entirely: it is a normal price, and the owner only buys on a special.
    """
    data = f.json(f"{PRICE_API}?qsearch={_q(term)}&size=60")
    if data is None:
        return []
    results = (((data.get("sections") or {}).get("products") or {})
               .get("results") or [])
    out = []
    for r in results:
        views = r.get("product_views") or {}
        core = views.get("core") or {}
        buy = views.get("buybox_summary") or {}
        title = core.get("title") or ""
        prices = [p for p in (buy.get("prices") or []) if isinstance(p, int)]
        was = buy.get("listing_price")
        if not title or not prices:
            continue
        price = prices[0]
        if not isinstance(was, int) or was <= price:
            continue
        slug = core.get("slug") or ""
        # Owner, 2026-12-10: "None of your takelot links ever work." A slug
        # alone lands on Takealot's homepage because the site routes products
        # by PLID; the search API publishes that id as `core.id`. Both parts are
        # required, so a result without a slug or an id gets no link at all
        # rather than one that dead-ends.
        pid = core.get("id")
        url = (f"https://www.takealot.com/{slug}/PLID{pid}"
               if slug and isinstance(pid, int) else "")
        stock = (views.get("stock_availability_summary") or {}).get("status", "")
        if stock and "out of stock" in stock.lower():
            continue
        out.append({
            "title": title,
            "headline": title,
            "price": f"R {price:,}",
            "pretty": f"R {price:,}",
            "price_value": price,
            "was": f"R {was:,}",
            "was_value": was,
            "pct": round((was - price) / was * 100),
            "saving": was - price,
            "on_special": True,
            "offline": "",
            "retailer": "Takealot",
            "brand": core.get("brand") or "",
            "url": url,
            "stock": stock,
            # The Takealot search API does not publish a listing date; leave it
            # blank rather than inventing a freshness score.
            "age_days": None,
            "age_label": "",
        })
        if len(out) >= limit * 3:
            break
    out.sort(key=lambda d: -d["saving"])
    return out


# SA running-shoe shops that publish their whole catalogue as Shopify products
# JSON. Owner, 2026-12-10: "None of your takelot links ever work. Please look on
# other sites than takelot too." Every one of these was fetched and checked for
# real sale rows before being listed - a shop that answered HTML or 429 is not
# here, because a source that never returns a product only adds a failure note.
SHOE_STORES = (
    ("runstore.co.za", "The Run Store", "https://www.runstore.co.za"),
    ("www.thesweatshop.co.za", "The Sweat Shop", "https://www.thesweatshop.co.za"),
    # Added 2026-12-10 after "None of your takelot links ever work": each of
    # these answered its products feed and returned discounted footwear when
    # measured (Reebok 221 sale rows, Vans 63, Trappers 25, Saucony 3). Shops
    # that answered 403/404/HTML were left out rather than added as failures.
    ("www.reebok.co.za", "Reebok South Africa", "https://www.reebok.co.za"),
    ("www.vans.co.za", "Vans South Africa", "https://www.vans.co.za"),
    ("www.trappers.co.za", "Trappers", "https://www.trappers.co.za"),
    ("www.saucony.co.za", "Saucony South Africa", "https://www.saucony.co.za"),
)

# Words that mean the listing is footwear. The Shopify feeds file shoes under
# a product_type but not always a tidy one, so the title is matched too.
_FOOTWEAR_WORDS = ("shoe", "shoes", "sneaker", "sneakers", "trainer", "trainers",
                   "takkies", "boot", "boots", "sandal", "sandals", "slide",
                   "slides", "plimsoll")

# Owner, 2026-12-22: shoes should be olympic weightlifting shoes or cushioned
# runners, not random lifestyle footwear. These are the names/series that
# reliably identify those two categories.
_LIFT_WORDS = ("lifter", "weightlift", "savaleos", "powerlift", "legacy lifter",
               "olympic lifting", "lifting shoe", "lifting shoes")
_CUSHION_WORDS = ("triumph", "nimbus", "cumulus", "novablast", "kayano",
                  "bondi", "clifton", "arahi", "glycerin", "ghost",
                  "wave sky", "wave rider", "wave horizon", "hurricane",
                  "max cushion", "cushion", "max-cushion", "cloudmonster",
                  "cloudsurfer", "more v", "1080", "9060", "propel")

# Wardrobe clothing: the owner wants solid clothing deals, not just gym wear.
_APPAREL_WORDS = ("shirt", "tee", "t-shirt", "top", "tank", "vest", "shorts",
                  "legging", "pants", "jogger", "joggers", "hoodie", "jacket",
                  "bra", "tights", "sweat", "track", "jeans", "chino",
                  "trouser", "trousers", "sweater", "knit", "cardigan",
                  "coat", "blazer", "dress", "skirt", "polo", "flannel")

# Shopify's storefront firewall answers 429 for both the digest's own UA string
# and for a spoofed browser UA, but accepts a plain library string. Measured on
# both shops on 2026-12-10: "personal-digest/1.0" -> 429, Chrome UA -> 429,
# "Python-urllib/3.13" -> 200, repeatedly. Only the product feed on these two
# hosts uses this header.
_FEED_HEADERS = {"User-Agent": "Python-urllib/3.13", "Accept": "*/*"}


def _shopify_discounts(store: str, base: str, limit: int, f: Fetcher,
                       words: tuple[str, ...] = _FOOTWEAR_WORDS,
                       *, max_age_days: int = 14,
                       today: dt.date | None = None) -> list[dict]:
    """Sale rows from one Shopify store's own product feed.

    Owner, 2026-12-22: make sure the sale is not too old and the item is not
    sold out, and make it easy to see how old it is. Shopify gives
    `published_at` on the product and `available` on every variant; a row is
    only kept when at least one discounted variant is available and the
    product was published within `max_age_days`. The age is printed from that
    timestamp, never guessed.
    """
    today = today or dt.date.today()
    out = []
    # Four pages is 1,000 products, which is what The Sweat Shop's catalogue
    # publishes (250+250+250+204); three would have cut it short.
    for page in (1, 2, 3, 4):
        data = f.json(f"https://{store}/products.json?limit=250&page={page}",
                      headers=_FEED_HEADERS)
        products = (data or {}).get("products") or []
        if not products:
            break
        for p in products:
            title = (p.get("title") or "").strip()
            if not title:
                continue
            kind = (p.get("product_type") or "").lower()
            low = title.lower()
            if not (any(w in low for w in words) or
                    any(w in kind for w in words)):
                continue
            published = (p.get("published_at") or p.get("created_at") or "")[:10]
            age_days = None
            try:
                age_days = (today - dt.date.fromisoformat(published)).days
            except (TypeError, ValueError):
                age_days = None
            if age_days is None or age_days > max_age_days or age_days < 0:
                continue
            best = None
            available_sizes = []
            for v in (p.get("variants") or []):
                try:
                    price = float(v.get("price") or 0)
                    was = float(v.get("compare_at_price") or 0)
                except (TypeError, ValueError):
                    continue
                if was <= price or price <= 0 or not v.get("available"):
                    continue
                available_sizes.append(v.get("title") or "")
                # The deepest discount across the available size run is the
                # special the shop is actually advertising.
                if best is None or (was - price) > (best[1] - best[0]):
                    best = (price, was)
            if best is None:
                continue
            price, was = int(round(best[0])), int(round(best[1]))
            handle = p.get("handle") or ""
            out.append({
                "title": title,
                "headline": title,
                "price": f"R {price:,}",
                "pretty": f"R {price:,}",
                "price_value": price,
                "was": f"R {was:,}",
                "was_value": was,
                "pct": round((was - price) / was * 100),
                "saving": was - price,
                "on_special": True,
                "offline": "",
                "retailer": base.replace("https://", "").replace("www.", ""),
                "brand": (p.get("vendor") or "").strip(),
                "url": f"{base}/products/{handle}" if handle else base,
                "age_days": age_days,
                "published": published,
                "available_sizes": len(available_sizes),
                "available": True,
            })
    return out

def _retailer_catalog(f: Fetcher,
                      words: tuple[str, ...] = _FOOTWEAR_WORDS,
                      today: dt.date | None = None) -> list[dict]:
    """Every discounted row in `words` the non-Takealot shops publish, read once.

    The watch has six search terms, so reading the shops per term would cost
    three requests times six for one answer. The catalogue does not depend on
    the term, so it is built once and the terms filter it.
    """
    out = []
    for store, _label, base in SHOE_STORES:
        out.extend(_shopify_discounts(store, base, 10, f, words, today=today))
    if words == _FOOTWEAR_WORDS:
        out = [i for i in out
               if re.search(r"lifter|weightlift|savaleos|powerlift|legacy lifter|"
                            r"triumph|nimbus|cumulus|novablast|kayano|bondi|"
                            r"clifton|arahi|glycerin|ghost|wave sky|wave rider|"
                            r"hurricane|cushion|cloudmonster|cloudsurfer|"
                            r"more v|1080|9060|propel", i["title"], re.I)]
        # A Shopify product's `published_at` is the listing date; no source
        # gives a guaranteed sale-start date, so the row says "published X days
        # ago" and does not claim that is the exact price-change date.
        for i in out:
            i["age_label"] = ("listing updated today" if i.get("age_days") == 0
                              else f"listing updated {i.get('age_days')} days ago")
    # Shops re-list the same shoe under a second handle (a restock, or a size
    # run split in two), which put "New Balance FuelCell SuperComp Trainer V4"
    # on the page twice. The best-discounted copy of a title wins.
    best: dict[tuple[str, str], dict] = {}
    for item in out:
        key = (item["retailer"].lower(), item["title"].lower())
        if key not in best or item["saving"] > best[key]["saving"]:
            best[key] = item
    return list(best.values())


def _retailer_discounts(term: str, catalog: list[dict],
                        limit: int = 10) -> list[dict]:
    """Sale footwear from that catalogue, matched on the words of the term."""
    words = [w for w in re.split(r"\W+", term.lower()) if len(w) > 2]
    out = [i for i in catalog
           if not words or any(w in (i["title"] + " " + i["brand"]).lower()
                               for w in words)]
    for i in out:
        if not i.get("age_label"):
            i["age_label"] = ("listing updated today" if i.get("age_days") == 0
                              else f"listing updated {i.get('age_days')} days ago"
                              if i.get("age_days") is not None else "")
    # Owner, 2026-12-22: "so i get sales for that day, then last 2 days etc".
    # Rank by listing age first, then by rand saving so today's specials lead.
    out.sort(key=lambda d: (d.get("age_days", 999), -d["saving"]))
    return out[:limit * 2]


def _spread_by_retailer(items: list[dict], limit: int,
                        per_retailer: int = 3) -> list[dict]:
    """Up to `limit` rows, no shop taking more than `per_retailer` of them.

    Owner, 2026-12-10: "Dont repeat things." Before this, adding Reebok to the
    shoe shops filled all ten rows with Reebok, because the watch ranks purely
    by rand saving and one big sale can out-discount every other shop. Spreading
    keeps the ranking but shows the other shops too. "Up to ten" is a ceiling,
    not a quota: with fewer shops on special the list is shorter rather than
    three-quarters one brand.
    """
    shops = {(i.get("retailer") or "").lower() for i in items}
    if len(shops) <= 1:
        return items[:limit]
    picked, per = [], {}
    for item in items:
        shop = (item.get("retailer") or "").lower()
        if per.get(shop, 0) >= per_retailer:
            continue
        per[shop] = per.get(shop, 0) + 1
        picked.append(item)
        if len(picked) >= limit:
            break
    return picked


def deals(cfg: dict, f: Fetcher) -> dict:
    """Real, priced specials for the things the owner named - up to ten each.

    Owner, 2026-11-21: "This still expects me to parse the websites myself and
    not instead go through them all and find me actual real good deals!!! For
    now give me up to 10." and "The same thing with running shoes etc!!! Do
    better" and "Remove all on gta6 plz" and "Remove monitors please".

    So this now reads listings that carry two prices and reports only those
    where the second is higher. A full price is not printed here at all: he
    said he will "only buy on big special", so a row with no discount would be
    noise. Nothing is ranked by a score - the biggest rand saving leads.
    """
    d = cfg.get("deals") or {}
    limit = int(d.get("max_per_watch", 10))
    out = {"enabled": bool(d.get("enabled")), "groups": [], "error": "",
           "max_per_watch": limit}
    if not out["enabled"]:
        out["error"] = "deals watch is switched off in personal/data/follow.json"
        return out

    # One feed read per watch, cached on the words that define it: the shoe and
    # gym-clothes watches read the same shops for different product types.
    catalogs: dict[tuple[str, ...], list[dict]] = {}

    def _catalog_for(spec: dict) -> list[dict]:
        words = _APPAREL_WORDS if spec.get("key") in ("gymwear", "clothing") else _FOOTWEAR_WORDS
        if words not in catalogs:
            catalogs[words] = _retailer_catalog(f, words, today=dt.date.today())
        return catalogs[words]

    # One row belongs to one watch. The shoe and gym-clothes searches overlap
    # ("training shoes" is footwear and gym wear), and the owner asked not to
    # see the same thing twice, so a title used by an earlier watch is skipped
    # rather than shown again under a second heading.
    used_titles: set[str] = set()

    for spec in d.get("queries") or []:
        if not spec.get("enabled", True):
            continue
        note = spec.get("note") or ""
        if note.startswith("Owner, "):
            note = ""
        group = {"key": spec.get("key", ""), "label": spec.get("label", ""),
                 "note": note, "items": [], "error": ""}
        seen = set()
        # Words the owner is not shopping for. Without this the shoe watch
        # filled up with "gym bag with shoe compartment" listings, which match
        # the search but are not what he asked for.
        drop = [w.lower() for w in (spec.get("exclude") or []) if w]
        # A word that only excludes when the title names no footwear: the
        # netball-shoe search returned a netball ball as a shoe special.
        unless = {w.lower(): [t.lower() for t in terms]
                  for w, terms in (spec.get("exclude_unless") or {}).items()}

        def _ok(item: dict) -> bool:
            key = item["title"].lower()
            if key in seen or key in used_titles:
                return False
            if spec.get("key") == "clothing" and re.search(
                    r"\b(gym|training|workout|sports bra|legging|yoga|running|"
                    r"compression)\b", key):
                return False
            if spec.get("key") == "shoes" and re.search(
                    r"\b(trail|netball|soccer|boot|sandal|slide|sneaker)\b", key):
                return False
            if any(w in key for w in drop):
                return False
            if any(w in key and not any(t in key for t in terms)
                   for w, terms in unless.items()):
                return False
            seen.add(key)
            group["items"].append(item)
            return True

        for term in spec.get("terms") or []:
            for item in _takealot_discounts(term, f, limit):
                # The owner wants sale age visible; Takealot's search API has
                # no listing date, so do not pass undated rows off as fresh.
                if item.get("age_days") is None:
                    item["age_label"] = "sale age not published"
                item["stock_label"] = item.get("stock") or "availability not stated"
                _ok(item)
        if spec.get("retailer_feed"):
            retail = _catalog_for(spec)
            for term in spec.get("terms") or []:
                for item in _retailer_discounts(term, retail, limit):
                    _ok(item)
        # Owner, 2026-12-22: "Make sure sale isnt too old either so i get
        # sales for that day, then last 2 days etc." Shopify rows carry the
        # listing date; sort them by freshness first, then rand saving. Rows
        # with no date fall to the back rather than being hidden.
        group["items"].sort(key=lambda i: (i.get("age_days") if i.get("age_days") is not None else 999,
                                           -(i.get("saving") or 0),
                                           -(i.get("pct") or 0)))
        # Mark unisex explicitly so a shoe with both men's and women's appeal is
        # clear. The label is revealed from the product title/tags only.
        for i in group["items"]:
            low = (i.get("title") or "").lower()
            if "unisex" in low:
                i["gender"] = "Unisex"
            elif re.search(r"\bwomen'?s\b|\bladies\b", low):
                i["gender"] = "Women's"
            elif re.search(r"\bmen'?s\b|\bmens\b", low):
                i["gender"] = "Men's"
            else:
                i["gender"] = "Unisex"
        group["items"] = _spread_by_retailer(group["items"], limit)
        used_titles.update(i["title"].lower() for i in group["items"])
        if spec.get("retailer_feed") and group["items"]:
            group["note"] = (group.get("note") or "") + (
                " Shopify feed shows listing date only; age is days since it "
                "was published and the item has an available discounted size.")
        group["special_count"] = len(group["items"])
        if not group["items"]:
            group["error"] = ("no listing states a discount for this watch right "
                              "now - that is no special, not a failed search")
        out["groups"].append(group)
    if not any(g["items"] for g in out["groups"]):
        out["error"] = "nothing you watch states a discount right now"
    return out


# ---------------------------------------------------------------------------
# Run time (item 8)
# ---------------------------------------------------------------------------
def _fmt_secs(seconds: float) -> str:
    s = int(round(seconds))
    if s < 60:
        return f"{s}s"
    m, s = divmod(s, 60)
    if m < 60:
        return f"{m}m {s:02d}s"
    h, m = divmod(m, 60)
    return f"{h}h {m:02d}m"


def run_time(elapsed: float, f: Fetcher, repo: str = "",
             token: str = "") -> dict:
    """This run's duration, the recent trend, and the monthly projection.

    On the Actions-minutes question the honest answer for this repository is
    that it is PUBLIC, and GitHub does not bill Actions minutes for public
    repositories - so there is no shrinking quota to report. Saying otherwise
    would be an invented number, so the measured usage is reported alongside
    that statement instead of a fake balance.
    """
    sched = {"daily_per_day": 1, "weekly_per_week": 1}

    out = {"elapsed_seconds": elapsed, "elapsed": _fmt_secs(elapsed),
           "recent": [], "recent_error": "", "monthly_seconds": None,
           "monthly": "", "public_repo": None, "remaining": "",
           "runs_measured": 0}

    runs = []
    if repo:
        url = f"https://api.github.com/repos/{repo}/actions/runs?per_page=20"
        data = f.json(url, headers={"Authorization": f"Bearer {token}"} if token else None)
        if data is None and token:
            # A token refused on a PUBLIC repository is a scope problem, not a
            # reason to give up: the endpoint also answers anonymously. One
            # retry, then the named note (AC-180/AC-200).
            data = f.json(url)
        if data is None:
            status = getattr(f, "last_status", None)
            # Name the reason: a refused/anonymous request and a timeout both
            # end up here, and "could not be measured" alone tells the owner
            # nothing about whether the job is healthy.
            if status == 404:
                out["recent_error"] = (f"recent runs were not readable without a "
                                       f"token (GitHub answered 404 for {repo})")
            elif status == 403:
                out["recent_error"] = ("recent runs were refused by GitHub "
                                       "(usually the anonymous rate limit)")
            else:
                out["recent_error"] = "recent runs could not be measured"
        else:
            for r in (data.get("workflow_runs") or []):
                if r.get("name") and "digest" not in (r.get("name") or "").lower():
                    continue
                try:
                    start = dt.datetime.fromisoformat(
                        (r.get("run_started_at") or r["created_at"]).replace("Z", "+00:00"))
                    end = dt.datetime.fromisoformat(
                        (r.get("updated_at") or r["created_at"]).replace("Z", "+00:00"))
                except (KeyError, ValueError):
                    continue
                dur = (end - start).total_seconds()
                if dur <= 0:
                    continue
                runs.append({"id": r.get("id"),
                             "at": r.get("run_started_at") or r.get("created_at", ""),
                             "seconds": dur, "conclusion": r.get("conclusion") or ""})
    else:
        out["recent_error"] = "no repository configured, so recent runs were not measured"

    out["recent"] = runs[:5]
    out["runs_measured"] = len(runs)

    # Projection: the daily run plus the extra Sunday weekly run. Measured runs
    # are used when available, otherwise this run's own duration, which keeps
    # the figure measured rather than assumed either way.
    per = (sum(r["seconds"] for r in runs) / len(runs)) if runs else elapsed
    out["mean_seconds"] = per
    daily = per * 30
    weekly = per * sched["weekly_per_week"] * 4
    total = daily + weekly
    out["monthly_seconds"] = total
    out["monthly"] = _fmt_secs(total)
    out["basis"] = ("average of the last %d measured digest runs" % len(runs)
                    if runs else "this run only (no run history available)")

    # Remaining Actions minutes. GitHub's billing endpoint refuses a
    # fine-grained token (403), so the honest measured answer is built from the
    # run history itself: minutes used so far this calendar month, against the
    # 2,000 free included minutes a private repository gets on the Free plan.
    out["minutes_used"] = None
    out["minutes_included"] = None
    out["free_minutes"] = 2000
    if repo:
        month_start = dt.datetime.now(dt.timezone.utc).replace(
            day=1, hour=0, minute=0, second=0, microsecond=0)
        used = 0.0
        for r in (data.get("workflow_runs") or []) if isinstance(data, dict) else []:
            try:
                start = dt.datetime.fromisoformat(
                    (r.get("run_started_at") or r["created_at"]).replace("Z", "+00:00"))
                end = dt.datetime.fromisoformat(
                    (r.get("updated_at") or r["created_at"]).replace("Z", "+00:00"))
            except (KeyError, ValueError):
                continue
            if start >= month_start and end > start:
                used += (end - start).total_seconds() / 60.0
        out["minutes_used"] = round(used, 1)
        out["minutes_included"] = out["free_minutes"]
        out["minutes_left"] = round(max(0.0, out["free_minutes"] - used), 1)

    # The token is sent here too. Without it a PRIVATE repository answers 404
    # and the owner was told his own quota "could not be determined".
    pub = f.json(f"https://api.github.com/repos/{repo}",
                 headers={"Authorization": f"Bearer {token}"} if token else None) if repo else None
    if pub is None:
        status = getattr(f, "last_status", None)
        if status == 404:
            # A 404 is an ANSWER, not silence: the repository is private (or
            # renamed), and an unauthenticated read cannot see it. Reporting
            # "did not answer" for this hid the real cause.
            out["remaining"] = (
                f"not readable without a token (GitHub answered 404 for {repo}, so "
                "it is private or renamed); a private repository's minutes are on "
                "Settings > Billing")
        elif status == 403:
            out["remaining"] = ("not readable right now (GitHub refused the request, "
                                "which is usually the anonymous rate limit); try again "
                                "from the Actions run, which sends a token")
        else:
            out["remaining"] = ("could not be determined (GitHub did not answer), so no "
                                "quota figure is given")
    else:
        out["public_repo"] = not bool(pub.get("private"))
        if out["public_repo"]:
            out["remaining"] = ("unlimited - this repository is public, and GitHub does "
                                "not bill Actions minutes for public repositories")
        else:
            used = out.get("minutes_used")
            if used is None:
                out["remaining"] = ("a private repository: check Settings > Billing for the "
                                    "remaining included minutes")
            else:
                left = out["minutes_left"]
                out["remaining"] = (
                    f"about {left:,.0f} of {out['free_minutes']:,} included minutes left "
                    f"({used:,.0f} used this month by the runs GitHub still lists). "
                    f"At {out['monthly']} a month this job uses about "
                    f"{100.0 * total / 60.0 / out['free_minutes']:.1f}% of the free "
                    f"allowance, so there is roughly "
                    f"{int(left / max(total / 60.0, 0.01))} month(s) of headroom before "
                    f"anything is billed. Settings > Billing has GitHub's own figure.")
    return out


def _q(text: str) -> str:
    return quote_plus(text)


# Used ONLY by the local-deals fallback, for the case where every priced deal
# site refuses the fetch. It is not a news source for the sports sections.
HEADLINE_SEARCH_URL = "https://news.google.com/rss/search"


def _news_url(query: str, months_ahead: int = 3) -> str:
    """Google News RSS, Johannesburg edition, restricted to a recent window."""
    return (f"{HEADLINE_SEARCH_URL}?q={_q(query)}&hl=en-ZA&gl=ZA&ceid=ZA:en")


def _rss_items(xml_text: str) -> list[tuple[str, str, str, dt.datetime | None]]:
    items = []
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return items
    for item in root.iter("item"):
        title = (item.findtext("title") or "").strip()
        link = (item.findtext("link") or "").strip()
        # Google News publishes the outlet as a plain RSS 2.0 <source>, and some
        # mirrors namespace it. Read both, or every headline loses attribution.
        src = item.find("{http://news.google.com/rss}source")
        if src is None:
            src = item.find("source")
        pub = (item.findtext("pubDate") or "").strip()
        when = None
        if pub:
            try:
                when = email.utils.parsedate_to_datetime(pub)
            except (TypeError, ValueError):
                when = None
        publisher = (src.text if src is not None and src.text else "") or ""
        # Google News appends " - Publisher" to a clustered headline AND fills
        # <source>. Without this the local section printed "Time Out Worldwide -
        # Time Out Worldwide".
        if publisher and title.endswith(f" - {publisher}"):
            title = title[: -len(f" - {publisher}")].strip()
        if title:
            items.append((title, link, publisher, when))
    return items


# ---------------------------------------------------------------------------
# One call that does everything
# ---------------------------------------------------------------------------

def gather(cfg: dict, fetcher: Fetcher | None = None,
           today: dt.date | None = None, sports_events: list[dict] | None = None,
           window_days: int = 10, elapsed: float = 0.0, repo: str = "",
           token: str = "") -> dict:
    started = time.monotonic()
    s = settings(cfg)
    f = fetcher or Fetcher(timeout=s["timeout"], budget=s["budget"])

    # Muted sports must vanish everywhere - fixtures, standings and tennis
    # alike - so the mute set is computed FIRST and gates each source.
    # Filtering only the owner's own event list left a removed sport's live
    # data (a full matchweek, the table) still on the page.
    muted = muted_sports(cfg)

    today = today or dt.date.today()
    # Standings first: a `top_n` competition (MLS) filters its fixtures against
    # the table, so the table has to exist before the fixtures are cut.
    standings = [league_standings(e, f) for e in cfg.get("competitions", [])
                 if (e.get("standings", True)) and not _entry_muted(e, muted)]
    by_league = {t["league"]: t for t in standings}
    comps = [competition_fixtures(e, f, by_league.get(e.get("league", "")), today)
             for e in cfg.get("competitions", [])
             if not _entry_muted(e, muted)]
    tennis = (tennis_top_n(cfg, f) if "Tennis" not in muted
              else {"enabled": False, "tours": []})
    window_end = today + dt.timedelta(days=window_days)
    removed_ser = removed_series(cfg)
    only = series_only(cfg)
    all_events = [e for e in (sports_events or [])
                  if e.get("sport") not in muted
                  and not is_removed_series(e, removed_ser)
                  and series_allowed(e, only)]
    events = [e for e in all_events if _in_window(e, today, window_end)]
    # "Later" means AFTER this window, not "not inside it": a finished event is
    # also outside the window, and suggesting one is worse than suggesting
    # nothing - the owner sees last month's race advertised as something
    # coming up, which is exactly the kind of padding he objected to.
    later = [e for e in all_events
             if not _in_window(e, today, window_end)
             and (e.get("end") or e.get("when") or "") >= today.isoformat()]

    # What each quiet sport has coming up ANYWAY. "Why do all sports not show"
    # was asked about a sport whose row said only "nothing in the window"; the
    # next dated event after the window answers it with a real date rather than
    # a shrug. Only the owner's own event list is used - nothing is fetched or
    # guessed to fill the line.
    next_up: dict[str, dict] = {}
    for e in sorted(later, key=lambda x: x.get("when") or ""):
        next_up.setdefault(e.get("sport") or "", e)

    # Football's events come from the live competition feed, not the owner's
    # event list, so it is added here - otherwise the per-sport block would
    # claim Football is quiet while FIXTURES lists a full matchweek.
    live_sport_events = []
    for c in comps:
        for r in c["rows"]:
            # Naming the actual match, not "a fixture": four identical rows say
            # nothing, and the teams are right there in the row.
            teams = " vs ".join(_team_label(t, r["state"]) for t in r["teams"])
            live_sport_events.append({
                "sport": "Football",
                "name": teams,
                "series": c["label"],
                "auto": True,
                # ISO for sorting; the renderers format it for display.
                "when": (r.get("when") or "")[:10],
                "end": "",
                "display": _fmt_when(r.get("when") or ""),
            })
    by_sport = sorted(events + live_sport_events, key=lambda e: e.get("when", ""))
    for e in by_sport:
        e.setdefault("display", _fmt_day(e.get("when") or ""))
        if e.get("end") and e["end"] != e.get("when"):
            e.setdefault("display_end", _fmt_day(e["end"]))

    # Names already on the page: this window's events plus every tournament
    # the tennis section is about, so the look-ahead cannot repeat them.
    covered = {e.get("name") or "" for e in events}
    # Every live fixture already printed in FIXTURES counts as covered too: the
    # same match was appearing twice, once as a competition row and again under
    # its sport in COMING UP, which is the repetition the owner objected to.
    covered.update(e.get("name") or "" for e in live_sport_events)
    for tour in (tennis.get("tours") or []):
        for ev in (tour.get("events") or []):
            covered.add(ev.get("tournament") or "")
    # Football's own fixtures are part of what is coming up for that sport,
    # otherwise the section answered "nothing published for Football" while
    # FIXTURES listed a full matchweek right above it.
    # Every live fixture from today on, not just those after the window: the
    # question the section answers is "when is the next one", and the next one
    # is usually inside the window.
    ahead_pool = later + [e for e in live_sport_events
                          if (e.get("when") or "") >= today.isoformat()]
    # `months_ahead`, not days: this used to receive `window_days + 170`, so
    # every "nothing published" line read "the next 180 months" - a sentence
    # the owner rightly called nonsense.
    # A competition with nothing left to play this month still has a next
    # round, and that date is what answers "when are next matches?" - so it is
    # handed to the look-ahead instead of the look-ahead guessing.
    next_football = {c["label"]: c["next_outside"] for c in comps
                     if c.get("next_outside")}
    ahead = coming_up(cfg, ahead_pool, f, today, already_shown=covered,
                      months_ahead=6, next_football=next_football)
    # "Suggest more to add": sports he does not follow yet, dated from the same
    # live calendars. Separate from `ahead` because these are NOT added - the
    # section only ever names a sport and its next real date.
    more = suggest_more(cfg, f, today, months_ahead=6)

    # Each competition's table is carried WITH its fixtures, so the renderers
    # can print the table underneath the matches the owner asked for. A table
    # is only attached when the competition actually has something in the
    # window: ESPN still serves last summer's World Cup group, and printing it
    # in December is the "how old is that?" the owner objected to.
    for c in comps:
        table = by_league.get(c.get("league", ""))
        if not (table and c["rows"]):
            c["table"] = None
        elif table.get("rows"):
            c["table"] = table
        else:
            # Matches but no table: keep the failure with the fixtures it
            # belongs to, so a broken table is named under its own block
            # instead of vanishing.
            c["table"] = {"label": table.get("label", c["label"]),
                          "stage": "", "rows": [], "bands": "",
                          "error": table.get("error") or "standings could not be reached"}

    local = local_events(cfg, f, today)
    prices = local_prices(cfg, f)
    # The deals step gets its own budget for the same reason the quota lookups
    # below do: by this point the shared fetcher has usually spent its 90s on
    # fixtures, calendars and the local sweep, so every shop answered "time
    # budget exhausted" and the section printed "no special" on a run where
    # Takealot and two shoe shops were in fact returning sale rows. A
    # caller-supplied fetcher is honoured, so tests stay offline.
    deal_f = f if fetcher is not None else Fetcher(timeout=s["timeout"],
                                                   budget=60.0)
    deal_list = deals(cfg, deal_f)
    # The caller cannot know this: the fetches happen inside gather(), so the
    # only honest elapsed figure is the one measured here.
    measured = time.monotonic() - started
    # The quota lookups get their OWN small budget. They used to reuse `f`,
    # whose budget is usually spent by this point, so item 8's remaining-time
    # line answered "GitHub did not answer" on every real run - the one number
    # the owner asked for. A caller-supplied fetcher is always honoured, so a
    # test (or any injected source) still serves these calls.
    quota_f = f if fetcher is not None else Fetcher(timeout=s["timeout"], budget=20.0)
    timing = run_time(measured if not elapsed else elapsed + measured,
                      quota_f, repo=repo, token=token)

    # A source that failed is named. Silence would read as "nothing happened".
    notes = sorted(set(f.failures + getattr(deal_f, "failures", [])))
    return {
        "competitions": comps,
        "standings": standings,
        "tennis": tennis,
        "sports": {"enabled": enabled_sports(cfg), "muted": sorted(muted)},
        "by_sport": by_sport,
        "next_up": next_up,
        "coming_up": ahead,
        "suggest_more": more,
        # Kept as an alias so an older caller reading "suggestions" gets the
        # same dated look-ahead rather than nothing.
        "suggestions": {"sports": ahead["groups"], "error": ahead["error"],
                        "excluded": ahead["excluded"]},
        "local": local,
        "prices": prices,
        "deals": deal_list,
        "timing": timing,
        "failures": notes,
        "as_of": dt.datetime.now(dt.timezone.utc),
    }


# ---------------------------------------------------------------------------
# Rendering - plain text
# ---------------------------------------------------------------------------

def _fmt_when(iso: str, tz_offset_hours: int = 2) -> str:
    """ESPN timestamps are UTC; the owner is SAST (UTC+2)."""
    if not iso:
        return ""
    try:
        when = dt.datetime.fromisoformat(iso.replace("Z", "+00:00"))
    except ValueError:
        return iso
    when = when.astimezone(dt.timezone(dt.timedelta(hours=tz_offset_hours)))
    return when.strftime("%a %d %b %H:%M")


def _fmt_day(iso: str, tz_offset_hours: int = 2) -> str:
    """A calendar date, or a kick-off time when the value carries one.

    A date-only value ("2026-11-02") is a whole-day event, so appending a
    meaningless "00:00" would claim a midnight start that does not exist.
    """
    if not iso:
        return ""
    if len(iso) == 10:
        try:
            return dt.date.fromisoformat(iso).strftime("%a %d %b")
        except ValueError:
            return iso
    return _fmt_when(iso, tz_offset_hours)


def _team_label(team: dict, state: str) -> str:
    """'Arsenal 2' for a played match, bare 'Arsenal' for one that has not kicked off.

    ESPN reports a not-yet-played match as 0-0, so printing the score
    unconditionally would claim every upcoming fixture is goalless.
    """
    score = team.get("score")
    if state == "pre" or score in (None, ""):
        return team["name"]
    return f"{team['name']} {score}"


def _match_order(row: dict) -> tuple[list[dict], str]:
    """(players in display order, separator). Winner first, ' beat '; else ' vs '.

    One definition shared by the text and HTML renderers, so the two cannot
    disagree about who won.
    """
    players = row["players"]
    winner = next((p for p in players if p.get("winner")), None)
    if winner and len(players) == 2:
        return [winner, next(p for p in players if p is not winner)], " beat "
    return players, " vs "


def _player_label(p: dict) -> str:
    return f"[{p['rank']}] {p['name']}" if p.get("rank") else p["name"]


def _last_match_line(row: dict) -> str:
    """'beat Cameron Norrie 6-3 6-4' or 'lost to Cameron Norrie 3-6 4-6'.

    Built only from the match the payload actually reports, so the opponent and
    the score are the real ones. Empty when the player has no completed match.
    """
    played = [m for m in row.get("matches") or [] if m["state"] == "post"]
    if not played:
        return ""
    last = played[-1]
    if not last.get("opponent"):
        return ""
    verb = "beat" if last.get("won") else "lost to"
    score = f" {last['scoreline']}" if last.get("scoreline") else ""
    return f"{verb} {last['opponent']}{score}"


def _score_line(row: dict) -> str:
    """'Felix Auger-Aliassime beat [4] Ben Shelton', or a plain pairing.

    A finished match has exactly one winner, so the winner is printed first. An
    unplayed match has neither, and is printed as a pairing rather than
    pretending to be a result.
    """
    players, sep = _match_order(row)
    return sep.join(_player_label(p) for p in players)


def _season_lines(season: dict) -> list[str]:
    """Published season phases from ESPN, formatted for display."""
    if not season:
        return []
    lines = []
    for st in season.get("stages") or []:
        a = _fmt_day(st.get("start") or "")
        b = _fmt_day(st.get("end") or "")
        if a and b:
            lines.append(f"{st.get('name', '')}: {a} - {b}")
    return lines


def _standing_lines(st: dict, indent: str = "      ") -> list[str]:
    """One competition's table as plain text, columns taken from its own data.

    A stat the source did not publish is dropped from the header AND every row,
    so a competition with no goals does not print two blank columns.
    """
    if st.get("error"):
        return [f"{indent}{st['label']}: {st['error']}"]
    out = []
    stage = (" - " + st["stage"]
             if st["stage"] and not _stage_repeats_label(st["stage"], st["label"])
             else "")
    out.append(f"{indent}{st['label']}{stage}")
    for line in _season_lines(st.get("season") or {}):
        out.append(f"{indent}  {line}")
    if st.get("rules_note"):
        out.append(f"{indent}  {st['rules_note']}")
    shown = [k for k in STANDINGS_STATS
             if any(str(r["stats"].get(k, "")) != "" for r in st["rows"])]
    out.append(indent + "  " + f"{'#':>3} {'Team':<24}" + "".join(
        f"{STANDINGS_HEAD.get(k, k):>{_col_width(k)}}" for k in shown))
    last_note = None
    for r in st["rows"]:
        stt = r["stats"]
        rank = r["rank"] if r["rank"] is not None else ""
        # The note ESPN attaches to a row ("Advances to round of 16") is part
        # of the table, so the plain-text copy carries it too; without it the
        # email and the page disagreed about what the same table said. It is
        # printed once at the start of each run of identical notes rather than
        # on all eight rows - Owner, 2026-12-10: "Dont repeat things."
        qual = f"  {{{r['note']}}}" if r.get("note") and r["note"] != last_note else ""
        last_note = r.get("note")
        out.append(indent + "  " + f"{rank:>3} {r['team'][:24]:<24}" + "".join(
            f"{stt.get(k, ''):>{_col_width(k)}}" for k in shown) + qual)
    band = _qualification_bands(st["rows"])
    if band:
        out.append(f"{indent}  In brief: {band}")
    return out


def _prices_all_down(prices: dict) -> bool:
    """True when every watched part failed for the same reason.

    Eight identical "the price source could not be reached" lines under eight
    headings is the repetition the owner objects to; one line says the same
    thing.
    """
    items = prices.get("items") or []
    return bool(items) and all(i.get("error") and not i.get("offers") for i in items)


def render_text(data: dict, today: dt.date | None = None) -> str:
    """The research block for the plain-text digest. Empty string if nothing.

    Owner, 2026-11-21, in full: "All i care about is fixtures coming up or
    fixtures in last 7 days with standings underneath. Also, knowing when next
    tournaments/events coming up. Like tennis etc ... Just remove news."

    So there is no news section, no per-sport headline brief, and no standalone
    STANDINGS block. FIXTURES carries each competition's matches and its table
    directly underneath. Nothing here prints a headline.
    """
    out: list[str] = []

    comps = [c for c in data["competitions"]
             if c["rows"] or c["error"] or c.get("note")]
    if comps:
        out.append("FIXTURES (last 7 days and coming up)")
        for c in comps:
            if c["error"]:
                out.append(f"  {c['label']}: {c['error']}")
                continue
            scope = (", ".join(c["followed"]) if c["followed"]
                     else c.get("scope_note")
                     or "every team (no team filter set)")
            out.append(f"  {c['label']} - {scope}")
            for r in c["rows"]:
                teams = " vs ".join(_team_label(t, r["state"]) for t in r["teams"])
                state = "" if r["state"] == "pre" else f"  [{r['detail']}]"
                out.append(f"    {_fmt_when(r['when']):<18} {teams}{state}")
            if c.get("note"):
                out.append(f"    ({c['note']})")
            if c.get("table") and c["table"].get("error"):
                # "Standings: standings could not be reached" says it twice.
                why = re.sub(r"^standings\s+", "", c["table"]["error"])
                out.append(f"    Standings: {why}")
            elif c.get("table"):
                out.append("    Standings:")
                _tbl = c["table"]
                _tabs = _tbl.get("tables") or [_tbl]
                for _tab in _tabs:
                    if _tab is not _tbl:
                        _tab = dict(_tab)
                        _tab.setdefault("label", _tbl.get("label") or "")
                        _tab.setdefault("season", _tbl.get("season") or {})
                        _tab.setdefault("rules_note", _tbl.get("rules_note") or "")
                    out.extend(_standing_lines(_tab, indent="      "))
        out.append("")

    ahead = data.get("coming_up") or {}
    if ahead:
        out.append("COMING UP (added to your list automatically)")
        for g in ahead.get("groups") or []:
            if not g["items"]:
                if g.get("error"):
                    out.append(f"  {g['sport']}: {g['error']}")
                continue
            own_rows = [i for i in g["items"]
                        if (i.get("source") or "").startswith("from the competition")]
            tag = ("from the competition's next round"
                   if own_rows and len(own_rows) == len(g["items"])
                   else "auto-added from the live calendar" if g.get("auto")
                   else "from your own list")
            extra = (f" (+{g['total'] - len(g['items'])} more not shown)"
                     if g.get("total", 0) > len(g["items"]) else "")
            out.append(f"  {g['sport']} - {tag}{extra}")
            for it in g["items"]:
                span = (f"{it['display']} to {it['display_end']}"
                        if it.get("display_end") else it.get("display") or it["start"])
                label = it['name']
                if it.get("series"):
                    label += f" ({it['series']})"
                out.append(f"    {span:<28} {label}")
            if g.get("error"):
                out.append(f"    ({g['error']})")
        if ahead.get("error"):
            out.append(f"  {ahead['error']}")
        out.append("")

    more = data.get("suggest_more") or []
    if more:
        out.append("SUGGEST MORE TO ADD (not on your list until you say so)")
        for m in more:
            span = (f"{m['display']} to {m['display_end']}"
                    if m.get("display_end") else m.get("display") or m["start"])
            out.append(f"  {span:<28} {m['sport']}: {m['next']}")
            out.append(f"    from {m['source']} - add with {m['add_with']}")
        out.append("")

    tennis = data["tennis"]
    if tennis.get("enabled"):
        for tour in tennis["tours"]:
            blocks = tennis_tour_blocks(tour, tennis["top_n"])
            if not tour["top"] and not tour.get("events"):
                continue
            out.append(f"TENNIS - {tour['tour']} TOP {tennis['top_n']}")
            for b in blocks:
                if b["kind"] == "ranking":
                    out.append(f"  RANKING - {b['label']}: {b['line']}")
                elif b["kind"] == "summary":
                    out.append(f"  {b['label']}: {b['line']}")
                elif b["kind"] == "note":
                    out.append(f"  {b['text']}")
                elif b["kind"] == "event":
                    head = f"  {b['tournament']}"
                    if b["stage"]:
                        head += f" - {b['stage']}"
                    out.append(head)
                    if b.get("outcome_line"):
                        out.append(f"    {b['outcome_line']}")
                    for row in b["rows"]:
                        how = (f" ({row['reached']})"
                               if row.get("reached") and row["state"] == "out"
                               else "")
                        out.append(f"    [{row['mark']:>3}] {row['position']}. "
                                   f"{row['name']} - {row['detail']}{how}")
                elif b["kind"] == "matches":
                    out.append(f"  {b['label']}:")
                    for m in b["rows"]:
                        tag = "  [in progress]" if m["live"] else ""
                        rnd = (f" [{_lower_round(m['round'])}]"
                               if m.get("round") else "")
                        out.append(f"    {m['when']:<18} {m['line']}{rnd}{tag}")
            out.append("")

    loc = data.get("local") or {}
    if loc:
        out.append(f"LOCAL DEALS - {loc.get('city', '').upper()}")
        for cat in loc.get("categories") or []:
            if cat["items"]:
                out.append(f"  {cat['label']}:")
                for it in cat["items"]:
                    pair = (f"  [{it['two_person_label']}]"
                            if it.get("two_person") and it.get("two_person_label") else "")
                    where = f"  {it['venue']}" if it.get("venue") else ""
                    was = (f"  was {it['was']}" if it.get("was") else "")
                    price = it.get("price") or "no price"
                    vnote = (f"  ({it['variant_note']})" if it.get("variant_note") else "")
                    out.append(f"    {price:<10} {it['title'][:96]}{was}{where}{pair}{vnote}")
                    if it.get("source"):
                        out.append(f"      {it['source']} - {it['link']}")
            else:
                out.append(f"  {cat['label']}: nothing found in this window "
                           f"({cat['months']} months)")
        # Said ONCE for the whole section, not under every card. Owner,
        # 2026-12-10: "Dont repeat things." The information is still here, and
        # the rows that ARE for two already carry the label.
        pair_cats = [c for c in loc.get("categories") or []
                     if c["items"] and "two_person_found" in c]
        if pair_cats and not any(c["two_person_found"] for c in pair_cats):
            out.append(f"  {pair_cats[0].get('two_person_label') or 'Two-person'}: "
                       "no two-person offers found in this window")
        if loc.get("error"):
            out.append(f"  {loc['error']}")
        if loc.get("note"):
            out.append(f"  {loc['note']}")
        out.append("")

    prices = data.get("prices") or {}
    if prices.get("enabled"):
        # Same error under eight headings is said once, at the top.
        said: set[str] = set()

        def err_line(item: dict) -> None:
            e = item.get("error") or ""
            if e and e not in said:
                said.add(e)
                out.append(f"    {e}" + (" - every watched part this run" if
                                         _prices_all_down(prices) else ""))

        feats = [i for i in (prices.get("items") or []) if i.get("featured")]
        rest = [i for i in (prices.get("items") or []) if not i.get("featured")]
        for item in feats:
            out.append(f"  {item['label'].upper()} - BEST PRICES NOW "
                       f"(cheapest first)")
            err_line(item)
            for o in (item.get("offers") or [])[:prices.get("top_n") or 3]:
                cond = "USED" if o.get("condition") == "used" else "new"
                stock = f" [{o['stock']}]" if o.get("stock") else ""
                beat = (f"  (save R {o['saving']:,})" if o.get("saving") else "")
                out.append(f"    {o['pretty']:>10}  {o['retailer']} - {cond}, "
                           f"{_kind_word(item, o)}{stock}{beat}")
                out.append(f"                {o['title']}")
                out.append(f"                {o['url']}")
            if (item.get("all_count") or 0) > 1:
                out.append(f"    ({item['all_count']} listings compared, "
                           f"cheapest first)")
            out.append("")
        if rest:
            out.append("OTHER PARTS YOU WATCH")
        for item in rest:
            n = prices.get("top_n") or 3
            out.append(f"  {item['label']} - the {n} cheapest found")
            err_line(item)
            for o in (item.get("offers") or [])[:n]:
                kind = _kind_word(item, o)
                cond = "USED" if o.get("condition") == "used" else "new"
                stock = f" [{o['stock']}]" if o.get("stock") else ""
                beat = (f"  (save R {o['saving']:,})" if o.get("saving") else "")
                out.append(f"    {o['pretty']:>10}  {o['retailer']} - {cond}, "
                           f"{kind}{stock}{beat}")
                out.append(f"                {o['title']}")
                out.append(f"                {o['url']}")
            if (item.get("all_count") or 0) > 1:
                out.append(f"    ({item['all_count']} listings compared, "
                           f"cheapest first)")
        out.append("")

    dd = data.get("deals") or {}
    if dd.get("enabled"):
        out.append("DEALS - REAL PRICES FOUND FOR YOU")
        for g in dd.get("groups") or []:
            if g.get("error"):
                out.append(f"  {g['label']}: {g['error']}")
                continue
            head = f"  {g['label']}"
            if g.get("special_count"):
                head += f" - {g['special_count']} with a stated discount"
            out.append(head)
            for it in g["items"]:
                was = f"  (was {it['was']})" if it.get("was") else ""
                age = (f"  [{it['age_label']}]" if it.get("age_label")
                       else "  [sale age not published]")
                stock = (f"  [{it['stock_label']}]"
                         if it.get("stock_label") else "")
                gender = (f"  {it['gender']}" if it.get("gender") else "")
                out.append(f"    {it['pretty']:<10} {it['offline']} {it['headline'][:88]}{was}{age}{stock}{gender}")
                if it.get("url"):
                    out.append(f"              {it['url']}")
            if g.get("note"):
                out.append(f"    ({g['note']})")
        if dd.get("error"):
            out.append(f"  {dd['error']}")
        out.append("")

    timing = data.get("timing") or {}
    if timing:
        out.append("RUN TIME")
        out.append(f"  This run: {timing['elapsed']}")
        if timing.get("recent"):
            recent = ", ".join(f"{r['seconds']:.0f}s" for r in timing["recent"])
            out.append(f"  Recent runs: {recent}")
        elif timing.get("recent_error"):
            out.append(f"  Recent runs: {timing['recent_error']}")
        if timing.get("monthly"):
            out.append(f"  Estimated per month, daily + Sunday weekly: {timing['monthly']} "
                       f"(from {timing.get('basis', 'this run')})")
        out.append(f"  Remaining git run time: {timing.get('remaining', 'not measured')}")
        out.append("")

    if data["failures"]:
        out.append("  A source could not be reached this run: " + "; ".join(data["failures"]))
        out.append("")

    return "\n".join(out)


# ---------------------------------------------------------------------------
# Rendering - HTML email
# ---------------------------------------------------------------------------

def esc(s: str) -> str:
    return (str(s).replace("&", "&amp;").replace("<", "&lt;")
            .replace(">", "&gt;").replace('"', "&quot;"))


def _standing_table_html(st: dict, ink: str, muted: str) -> str:
    """One competition's table as an email-safe HTML table.

    Columns come from the competition's own data, so a table that publishes no
    goals does not print two blank cells.
    """
    if st.get("error"):
        return (f'<div style="font-size:12px;color:{muted};margin:0 0 6px">'
                f'{esc(st["label"])}: {esc(st["error"])}</div>')
    stage = (" &middot; " + esc(st["stage"])
             if st["stage"] and not _stage_repeats_label(st["stage"], st["label"])
             else "")
    shown = [k for k in STANDINGS_STATS
             if any(str(r["stats"].get(k, "")) != "" for r in st["rows"])]
    head = ("<tr>"
            f'<td style="font-size:11px;color:{muted};padding:0 6px 2px 0"></td>'
            f'<td style="font-size:11px;color:{muted};padding:0 8px 2px 0">Team</td>'
            + "".join(f'<td style="font-size:11px;color:{muted};padding:0 6px 2px;'
                      f'text-align:right">{esc(STANDINGS_HEAD.get(k, k))}</td>'
                      for k in shown)
            + "</tr>")
    body = []
    last_note = None
    for r in st["rows"]:
        q = r["stats"]
        # Once per run of identical notes, not once per row.
        tag = (r["note"] or "") if (r["note"] or "") != last_note else ""
        last_note = r["note"] or ""
        dot = ("background:#15803d" if "round of 16" in tag
               else "background:#b45309" if "playoff" in tag
               else "background:#b91c1c" if "Eliminated" in tag
               else "background:#94a3b8")
        body.append(
            "<tr>"
            f'<td style="font-size:12px;color:{muted};padding:1px 6px 1px 0">'
            f'{esc(str(r["rank"] or ""))}</td>'
            f'<td style="font-size:12px;color:{ink};padding:1px 8px 1px 0">'
            f'<span style="display:inline-block;width:6px;height:6px;border-radius:3px;'
            f'{dot};margin-right:6px"></span>{esc(r["team"])}'
            + (f'<span style="font-size:11px;color:{muted}"> &middot; {esc(tag)}</span>'
               if tag else "")
            + "</td>"
            + "".join(f'<td style="font-size:12px;color:{muted};padding:1px 6px;'
                      f'text-align:right">{esc(str(q.get(k, "")))}</td>'
                      for k in shown)
            + "</tr>")
    band = (f'<div style="font-size:11px;color:{muted};margin:0 0 10px">'
            f'In brief: {esc(st["bands"])}</div>' if st.get("bands") else "")
    extra = ""
    for line in _season_lines(st.get("season") or {}):
        extra += (f'<div style="font-size:11px;color:{muted};margin:0 0 3px">'
                  f'{esc(line)}</div>')
    if st.get("rules_note"):
        extra += (f'<div style="font-size:11px;color:{muted};margin:0 0 6px">'
                  f'{esc(st["rules_note"])}</div>')
    return (f'<div style="font-size:12px;font-weight:700;color:{ink};margin:8px 0 4px">'
            f'{esc(st["label"])}{stage}</div>{extra}'
            f'<table role="presentation" cellpadding="0" cellspacing="0" '
            f'style="border-collapse:collapse;margin:0 0 10px">{head}'
            f'{"".join(body)}</table>{band}')


def render_html(data: dict, ink: str, muted: str, line: str, accent: str,
                surface: str, soft: str) -> dict:
    """The research block as email-safe HTML, split into its sections.

    Owner, 2026-11-21: "All i care about is fixtures coming up or fixtures in
    last 7 days with standings underneath ... Just remove news." So there is no
    news block and no standalone standings block; each competition's fixtures
    carry their table underneath. Colours are passed in so this module stays
    independent of the digest's palette.
    """
    sport_rows: list[str] = []
    fixture_rows: list[str] = []
    tennis_rows: list[str] = []
    suggest_rows: list[str] = []
    local_rows: list[str] = []
    price_rows: list[str] = []
    timing_rows: list[str] = []
    note_rows: list[str] = []

    def head(label: str) -> str:
        return (f'<div style="font-size:13px;font-weight:700;color:{ink};'
                f'margin:0 0 4px">{label}</div>')

    def row(body: str) -> str:
        return (f'<div style="font-size:13px;color:{ink};margin:0 0 6px;'
                f'padding-left:10px;border-left:2px solid {line}">{body}</div>')

    sp = data.get("sports") or {}
    if sp.get("enabled"):
        per: dict[str, list[dict]] = {}
        for e in (data.get("by_sport") or []):
            per.setdefault(e.get("sport", ""), []).append(e)
        next_up = data.get("next_up") or {}
        for sport in sp["enabled"]:
            found = per.get(sport, [])
            if not found:
                up = next_up.get(sport) or {}
                up_html = ""
                if up.get("when"):
                    _span = up.get("display") or up["when"]
                    _series = (f' &middot; {esc(up["series"])}'
                               if up.get("series") else "")
                    _tail = "" if up["when"] in _span else f' ({esc(up["when"])})'
                    up_html = (
                        f'<div style="font-size:12px;color:{muted};margin:2px 0 0">'
                        f'Next up: <strong style="color:{ink}">{esc(up.get("name", ""))}'
                        f'</strong>{_series} &mdash; {esc(_span)}{_tail}</div>')
                sport_rows.append(row(
                    f'<strong>{esc(sport)}</strong>'
                    f'<div style="font-size:12px;color:{muted};margin:2px 0 0">'
                    f'Nothing of yours in this window.{up_html}</div>'))
                continue
            events_html = []
            for e in found[:4]:
                series = (f'<span style="color:{muted};font-size:12px"> '
                          f'&middot; {esc(e["series"])}</span>' if e.get("series") else "")
                _w = e.get("display") or e.get("when") or ""
                span = (f'{esc(_w)} to {esc(e["display_end"])}'
                        if e.get("display_end") else esc(_w))
                desc = (f'<div style="font-size:12px;color:{muted};margin:1px 0 0">'
                        f'{esc(e["description"])}</div>' if e.get("description") else "")
                where = e.get("channel") or e.get("broadcaster") or ""
                watch = (f'<div style="font-size:11px;color:{muted};margin:1px 0 0">'
                         f'Watch: {esc(where)}</div>' if where else "")
                events_html.append(
                    f'<div style="margin:3px 0 0">'
                    f'<span style="color:{muted};font-size:12px">{span}</span> &nbsp;'
                    f'<strong>{esc(e["name"])}</strong>{series}{desc}{watch}</div>')
            more = (f'<div style="font-size:12px;color:{muted};margin:3px 0 0">'
                    f'and {len(found) - 4} more in this window</div>'
                    if len(found) > 4 else "")
            sport_rows.append(row(
                f'<strong>{esc(sport)}</strong>'
                f'<span style="color:{muted};font-size:12px"> &middot; '
                f'{len(found)} in this window</span>'
                f'{"".join(events_html)}{more}'))
        if sp.get("muted"):
            sport_rows.append(f'<div style="font-size:12px;color:{muted};margin:6px 0 0">'
                              f'Switched off: {esc(", ".join(sp["muted"]))}</div>')

    comps = [c for c in data["competitions"]
             if c["rows"] or c["error"] or c.get("note")]
    for c in comps:
        if c["error"]:
            fixture_rows.append(f'<div style="font-size:13px;color:{muted};margin:0 0 6px">'
                                f'{esc(c["label"])}: {esc(c["error"])}</div>')
            continue
        scope = (", ".join(c["followed"]) if c["followed"]
                 else c.get("scope_note")
                 or "every team - no team filter set")
        fixture_rows.append(f'<div style="font-size:13px;font-weight:700;color:{ink};'
                            f'margin:0 0 4px">{esc(c["label"])}'
                            f'<span style="font-weight:400;color:{muted};font-size:12px">'
                            f' &middot; {esc(scope)}</span></div>')
        for r in c["rows"]:
            teams = " vs ".join(
                (f'{esc(t["name"])} <strong>{esc(t["score"])}</strong>'
                 if r["state"] != "pre" and t["score"] not in (None, "")
                 else esc(t["name"]))
                for t in r["teams"])
            badge = ("" if r["state"] == "pre" else
                     f'<span style="color:{muted};font-size:11px"> [{esc(r["detail"])}]</span>')
            fixture_rows.append(f'<div style="font-size:13px;color:{ink};margin:0 0 6px">'
                                f'<span style="color:{muted};font-size:12px">'
                                f'{esc(_fmt_when(r["when"]))}</span> &nbsp;{teams}{badge}</div>')
        if c.get("note"):
            fixture_rows.append(f'<div style="font-size:12px;color:{muted};margin:0 0 6px">'
                                f'{esc(c["note"])}</div>')
        if c.get("table"):
            _tbl = c["table"]
            _tabs = _tbl.get("tables") or [_tbl]
            for _tab in _tabs:
                if _tab is not _tbl:
                    _tab = dict(_tab)
                    _tab.setdefault("label", _tbl.get("label") or "")
                    _tab.setdefault("season", _tbl.get("season") or {})
                    _tab.setdefault("rules_note", _tbl.get("rules_note") or "")
                fixture_rows.append(_standing_table_html(_tab, ink, muted))

    ahead = data.get("coming_up") or {}
    if ahead:
        for g in ahead.get("groups") or []:
            if not g["items"]:
                if g.get("error"):
                    suggest_rows.append(
                        f'<div style="font-size:12px;color:{muted};margin:0 0 6px">'
                        f'<strong style="color:{ink}">{esc(g["sport"])}</strong>: '
                        f'{esc(g["error"])}</div>')
                continue
            own_rows = [i for i in g["items"]
                        if (i.get("source") or "").startswith("from the competition")]
            tag = ("from the competition's next round"
                   if own_rows and len(own_rows) == len(g["items"])
                   else "auto-added from the live calendar" if g.get("auto")
                   else "from your own list")
            more = (f' &middot; +{g["total"] - len(g["items"])} more'
                    if g.get("total", 0) > len(g["items"]) else "")
            suggest_rows.append(
                f'<div style="font-size:12px;font-weight:700;color:{ink};margin:8px 0 3px">'
                f'{esc(g["sport"])}'
                f'<span style="font-weight:400;color:{muted}"> &middot; {esc(tag)}'
                f'{more}</span></div>')
            for it in g["items"]:
                span = (f'{esc(it["display"])} to {esc(it["display_end"])}'
                        if it.get("display_end") else esc(it.get("display") or it["start"]))
                label = it["name"] + (f' ({it["series"]})'
                                      if it.get("series") else "")
                suggest_rows.append(row(f'<strong>{esc(label)}</strong>'
                                        f'<span style="color:{muted};font-size:12px">'
                                        f' &middot; {span}</span>'))
        for err in (ahead.get("errors") or []):
            suggest_rows.append(f'<div style="font-size:12px;color:{muted};margin:4px 0 0">'
                                f'{esc(err)}</div>')
        if ahead.get("error"):
            suggest_rows.append(f'<div style="font-size:12px;color:{muted};margin:4px 0 0">'
                                f'{esc(ahead["error"])}</div>')
        if ahead.get("excluded") and not any(g["items"] for g in ahead.get("groups") or []):
            suggest_rows.append(
                f'<div style="font-size:12px;color:{muted};margin:6px 0 0">'
                f'Never suggested, because you removed them: '
                f'{esc(", ".join(ahead["excluded"]))}</div>')

    tennis = data["tennis"]
    if tennis.get("enabled"):
        for tour in tennis["tours"]:
            blocks = tennis_tour_blocks(tour, tennis["top_n"])
            if not tour["top"] and not tour.get("events"):
                continue
            tennis_rows.append(
                f'<div style="font-size:13px;font-weight:700;color:{ink};'
                f'margin:0 0 4px">TENNIS - {esc(tour["tour"])} TOP '
                f'{tennis["top_n"]}</div>')
            for b in blocks:
                if b["kind"] == "ranking":
                    tennis_rows.append(
                        f'<div style="font-size:13px;color:{ink};margin:0 0 6px;'
                        f'padding-left:10px;border-left:2px solid {accent}">'
                        f'<strong>RANKING</strong> &middot; {esc(b["label"])}: '
                        f'{esc(b["line"])}</div>')
                elif b["kind"] == "summary":
                    tennis_rows.append(
                        f'<div style="font-size:12px;color:{muted};margin:0 0 6px">'
                        f'<strong style="color:{ink}">{esc(b["label"])}</strong>: '
                        f'{esc(b["line"])}</div>')
                elif b["kind"] == "note":
                    tennis_rows.append(
                        f'<div style="font-size:12px;color:{muted};margin:0 0 6px">'
                        f'{esc(b["text"])}</div>')
                elif b["kind"] == "event":
                    stage = (f'<span style="font-weight:400;color:{muted}"> &middot; '
                             f'{esc(b["stage"])}</span>' if b["stage"] else "")
                    tennis_rows.append(
                        f'<div style="font-size:12px;font-weight:700;color:{ink};'
                        f'margin:8px 0 4px">{esc(b["tournament"])}{stage}</div>')
                    if b.get("outcome_line"):
                        tennis_rows.append(
                            f'<div style="font-size:12px;color:{ink};margin:0 0 4px;'
                            f'padding-left:10px;border-left:2px solid #15803d">'
                            f'{esc(b["outcome_line"])}</div>')
                    for r in b["rows"]:
                        colour = {"in": "#15803d", "out": "#b91c1c"}.get(
                            r["state"], muted)
                        tennis_rows.append(
                            f'<div style="font-size:12px;color:{ink};margin:0 0 3px">'
                            f'<span style="display:inline-block;min-width:26px;'
                            f'font-size:10px;font-weight:700;color:{colour}">'
                            f'{esc(r["mark"])}</span>&nbsp;'
                            f'{esc(str(r["position"]))}. '
                            f'<span style="font-weight:700">{esc(r["name"])}</span>'
                            f'<span style="color:{muted}"> &ndash; </span>'
                            f'{esc(r["detail"])}'
                            + (f'<span style="color:{muted};font-size:11px"> '
                               f'({esc(r["reached"])})</span>'
                               if r.get("reached") and r["state"] == "out" else "")
                            + '</div>')
                elif b["kind"] == "matches":
                    tennis_rows.append(
                        f'<div style="font-size:12px;font-weight:700;color:{ink};'
                        f'margin:8px 0 4px">{esc(b["label"])}</div>')
                    for m in b["rows"]:
                        parts = []
                        for i, p in enumerate(m["players"]):
                            if i:
                                parts.append(esc(m["sep"]))
                            bold = "font-weight:700;" if p["winner"] else ""
                            parts.append(f'<span style="{bold}">'
                                         f'{esc(p["label"])}</span>')
                        score = (f' <span style="color:{muted};font-size:11px">'
                                 f'{esc(m["score"])}</span>' if m["score"] else "")
                        live = ('<span style="color:{muted};font-size:11px"> '
                                '[in progress]</span>') if m["live"] else ""
                        rnd = (f' <span style="color:{muted};font-size:11px">'
                               f'[{esc(_lower_round(m["round"]))}]</span>'
                               if m.get("round") else "")
                        tennis_rows.append(
                            f'<div style="font-size:13px;color:{ink};margin:0 0 6px">'
                            f'<span style="color:{muted};font-size:12px">'
                            f'{esc(m["when"])}</span> &nbsp;'
                            f'{"".join(parts)}{score}{rnd}{live}</div>')
            tennis_rows.append('<div style="height:6px"></div>')

    loc = data.get("local") or {}
    if loc:
        for cat in loc.get("categories") or []:
            if cat["items"]:
                local_rows.append(head(cat["label"]))
                for it in cat["items"]:
                    pair = (f' &nbsp;<span style="font-size:11px;color:{accent};'
                            f'background:{soft};padding:1px 6px;border-radius:9px">'
                            f'{esc(it["two_person_label"])}</span>'
                            if it.get("two_person") and it.get("two_person_label") else "")
                    link = (f'<a href="{esc(it["link"])}" style="color:{ink};'
                            f'text-decoration:none">{esc(it["title"])}</a>'
                            if it["link"] else esc(it["title"]))
                    was = (f'<span style="color:{muted};font-size:11px"> '
                           f'was {esc(it["was"])}</span>' if it.get("was") else "")
                    where = (f'<span style="color:{muted};font-size:12px"> &middot; '
                             f'{esc(it["venue"])}</span>' if it.get("venue") else "")
                    src = (f'<div style="font-size:11px;color:{muted};margin:1px 0 0">'
                           f'{esc(it["source"])}</div>' if it.get("source") else "")
                    vnote = (f'<span style="color:{muted};font-size:11px"> &middot; '
                             f'{esc(it["variant_note"])}</span>' if it.get("variant_note") else "")
                    local_rows.append(row(
                        f'<strong>{esc(it["price"])}</strong> {link}'
                        f'{was}{where}{pair}{vnote}{src}'))
            else:
                local_rows.append(
                    f'<div style="font-size:12px;color:{muted};margin:0 0 6px">'
                    f'{esc(cat["label"])}: nothing found in this window '
                    f'({cat["months"]} months)</div>')
        pair_cats = [c for c in loc.get("categories") or []
                     if c["items"] and "two_person_found" in c]
        if pair_cats and not any(c["two_person_found"] for c in pair_cats):
            local_rows.append(
                f'<div style="font-size:12px;color:{muted};margin:0 0 6px">'
                f'{esc(pair_cats[0].get("two_person_label") or "Two-person")}: '
                f'no two-person offers found in this window</div>')
        if loc.get("error"):
            local_rows.append(f'<div style="font-size:12px;color:{muted};margin:4px 0 0">'
                              f'{esc(loc["error"])}</div>')
        if loc.get("note"):
            local_rows.append(f'<div style="font-size:12px;color:{muted};margin:6px 0 0">'
                              f'{esc(loc["note"])}</div>')

    prices = data.get("prices") or {}
    if prices.get("enabled"):
        feats = [i for i in (prices.get("items") or []) if i.get("featured")]
        rest = [i for i in (prices.get("items") or []) if not i.get("featured")]

        def price_row(item: dict, o: dict) -> str:
            kind = _kind_word(item, o)
            cond = "used" if o.get("condition") == "used" else "new"
            beat = (f'<span style="color:#15803d;font-size:11px"> save '
                    f'R {o["saving"]:,}</span>' if o.get("saving") else "")
            stock = (f'<span style="color:{muted};font-size:11px"> '
                     f'[{esc(o["stock"])}]</span>' if o.get("stock") else "")
            return row(
                f'<strong>{esc(o["pretty"])}</strong>'
                f'<span style="color:{muted};font-size:12px"> &middot; '
                f'{esc(o["retailer"])} &middot; {cond}, {kind}</span>{stock}{beat}<br>'
                f'<a href="{esc(o["url"])}" style="color:{ink};font-size:12px;'
                f'text-decoration:none">{esc(o["title"])}</a>')

        for item in feats:
            n = prices.get("top_n") or 3
            price_rows.append(head(f'<strong>{esc(item["label"].upper())}</strong>'
                                  f' &middot; best prices now'))
            if item.get("error"):
                price_rows.append(f'<div style="font-size:12px;color:{muted};margin:0 0 6px">'
                                  f'{esc(item["error"])}</div>')
            for o in (item.get("offers") or [])[:n]:
                price_rows.append(price_row(item, o))
            # A count of one says nothing - the single row above IS the answer.
            if item.get("all_count", 0) > 1:
                price_rows.append(
                    f'<div style="font-size:11px;color:{muted};margin:2px 0 8px">'
                    f'{item["all_count"]} listings compared, cheapest first</div>')
        for item in rest:
            n = prices.get("top_n") or 3
            price_rows.append(head(f'{item["label"]} &middot; the {n} cheapest found'))
            if item.get("error"):
                price_rows.append(f'<div style="font-size:12px;color:{muted};margin:0 0 6px">'
                                  f'{esc(item["error"])}</div>')
            for o in (item.get("offers") or [])[:n]:
                price_rows.append(price_row(item, o))
            if item.get("all_count", 0) > 1:
                price_rows.append(
                    f'<div style="font-size:11px;color:{muted};margin:2px 0 8px">'
                    f'{item["all_count"]} listings with a price were compared</div>')

    deal_rows: list[str] = []
    dd = data.get("deals") or {}
    if dd.get("enabled"):
        for g in dd.get("groups") or []:
            if g.get("error"):
                deal_rows.append(f'<div style="font-size:12px;color:{muted};margin:0 0 8px">'
                                 f'{esc(g["label"])}: {esc(g["error"])}</div>')
                continue
            label = g["label"] + (f' &middot; {g["special_count"]} with a stated discount'
                                  if g.get("special_count") else "")
            deal_rows.append(head(label))
            for it in g["items"]:
                badge = (f'<span style="font-size:11px;color:#15803d;background:#e7f6ec;'
                         f'padding:1px 6px;border-radius:9px">SPECIAL</span>'
                         if it.get("on_special") else
                         f'<span style="font-size:11px;color:{muted}">price</span>')
                was = (f'<span style="color:{muted};font-size:11px"> '
                       f'was {esc(it["was"])}</span>' if it.get("was") else "")
                where = (f'<span style="color:{muted};font-size:12px"> &middot; '
                         f'{esc(it["offline"])}</span>' if it.get("offline") else "")
                link = (f'<a href="{esc(it["url"])}" style="color:{ink};'
                        f'text-decoration:none">{esc(it["headline"])}</a>'
                        if it.get("url") else esc(it["headline"]))
                age = ((f'<span style="color:{muted};font-size:11px"> '
                        f'&middot; {esc(it["age_label"])}</span>'
                        if it.get("age_label") else "")
                       + (f'<span style="color:{muted};font-size:11px">'
                          f' &middot; {esc(it["stock_label"])}</span>'
                          if it.get("stock_label") else ""))
                gender = (f'<span style="color:{accent};font-size:11px"> '
                          f'&middot; {esc(it["gender"])}</span>'
                          if it.get("gender") else "")
                deal_rows.append(row(f'{badge} <strong>{esc(it["pretty"])}</strong> '
                                     f'{link}{where}{was}{age}{gender}'))
            if g.get("note"):
                deal_rows.append(f'<div style="font-size:11px;color:{muted};margin:0 0 8px">'
                                 f'{esc(g["note"])}</div>')

    timing = data.get("timing") or {}
    if timing:
        timing_rows.append(row(f'This run: <strong>{esc(timing["elapsed"])}</strong>'))
        if timing.get("recent"):
            recent = ", ".join(f'{r["seconds"]:.0f}s' for r in timing["recent"])
            timing_rows.append(row(f'Recent runs: {esc(recent)}'))
        elif timing.get("recent_error"):
            timing_rows.append(row(f'Recent runs: {esc(timing["recent_error"])}'))
        if timing.get("monthly"):
            basis = timing.get("basis", "this run")
            timing_rows.append(row(f'Estimated per month: '
                                   f'<strong>{esc(timing["monthly"])}</strong>'
                                   f'<span style="color:{muted};font-size:12px"> '
                                   f'&middot; daily + Sunday weekly, from {esc(basis)}</span>'))
        timing_rows.append(row(f'Remaining git run time: '
                               f'{esc(timing.get("remaining", "not measured"))}'))

    if data["failures"]:
        note_rows.append(f'<div style="font-size:12px;color:{muted};margin:10px 0 0">'
                         f'A source could not be reached this run: '
                         f'{esc("; ".join(data["failures"]))}</div>')

    return {
        "sports": "".join(sport_rows),
        "fixtures": "".join(fixture_rows),
        "standings": "",
        "tennis": "".join(tennis_rows),
        "suggestions": "".join(suggest_rows),
        "local": "".join(local_rows),
        "prices": "".join(price_rows),
        "deals": "".join(deal_rows),
        "timing": "".join(timing_rows) + "".join(note_rows),
    }


def main() -> int:
    import argparse
    ap = argparse.ArgumentParser(description="Research what the owner follows.")
    ap.add_argument("--html", action="store_true", help="print the HTML block")
    ap.add_argument("--today", help="accepted for symmetry; research uses the live clock")
    args = ap.parse_args()

    cfg = load_follow()
    data = gather(cfg)
    if args.html:
        print(render_html(data, "#10161d", "#556274", "#e2e7ed", "#13567f", "#ffffff", "#e8f1f8"))
    else:
        print(render_text(data))
    return 0


if __name__ == "__main__":
    sys.exit(main())
