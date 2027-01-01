# AGENTS.md — UoEOMScDataScience

Repository skill file. It exists so a future session does not relearn the hard
parts. Keep it about how this repo works, not about any one task.

## What this repo is

A static e-portfolio (plain HTML/CSS/JS, no bundler, no package manager) plus
three unlisted personal pages: `sports.html`, `good_hubby.html` and `Cute.html`.
None of them are private: the repository is public and Pages serves them.

Served by GitHub Pages from **`main`, root path**. There is no build step for the
portfolio pages. `sports.html` and `good_hubby.html` ARE build artefacts and must
never be hand-edited.

## Paths that matter

| Path | What it is |
| --- | --- |
| `scripts/build_personal.py` | Builds `sports.html`, `good_hubby.html`, `sports.ics`, `good_hubby.ics` |
| `scripts/follow_research.py` | The research layer: fixtures, standings, tennis, deals, coming up |
| `scripts/personal_digest.py` | Builds the daily email from ONE research gather |
| `scripts/send_digest_email.py` | SMTP send |
| `scripts/follow_edit.py` | CLI behind `MANAGE_SPORTS.bat` |
| `personal/data/sports.json` | The owner's own event list + `pruning.as_of` pin |
| `personal/data/follow.json` | Followed sports, competitions, local deals, price watch |
| `personal/data/research.json` | Snapshot of the last gather; the page renders THIS |
| `.github/workflows/personal-digest.yml` | Daily email + daily page publish |
| `Cute.html` | Chloe's page: 6 message banks + `relationshipImages`. Hand-written, not generated |
| `photos-in/` | Where the owner drops new photos. Gitignored, never committed |
| `images/cute/` | Published photos: resized, EXIF-stripped, random names |
| `personal/data/cute-log.json` | Every cute-page suggestion and verdict. Read it before suggesting |

## The Chloe page: "I want to add cute pics"

`Cute.html` is the owner's gift page for Chloe. It is a single hand-written file
that holds 6 message banks (`badDay`, `pumpedUp`, `missMe`, `loveYou`, `special`,
`badBody`, 202 lines total) and a `relationshipImages` array of 43 photos, all
served from the public repo. The owner knows this and accepts it. He chose
"hard to guess, not private" over moving it off the public host.

When he says any of: "add cute pics", "add photos to Chloe's page", "update the
cute page", "suggest new wording for the cute page" - this section is the whole
brief. Do not design a new pipeline, do not propose a private host, and do not
scaffold `scripts/build_cute.py` unless a step below actually needs it.

### Where photos go

`photos-in\` in the repo root. It is gitignored. He drops files there and says in
chat what each one is - for example "the first two are from Whitby, the third is
her new haircut, drop the old gym line".

If `photos-in\` does not exist, create it and add `photos-in/` to `.gitignore`
before asking him for anything else.

### What to do with a new batch, in order

1. Read every file in `photos-in/`. Ignore anything already in `images/`.
2. Re-save each one, which strips EXIF (location, camera, date). Never skip this:
   phone photos carry GPS and the repo is public.
3. Resize to 900px wide, save as WebP, quality 75. The page displays photos at
   most 500px (`.photo` max-width), so 900 is retina enough. Target 100-150 KB
   each. A 1.6 MB phone photo must not go in as-is.
4. Name it randomly, 12 hex characters plus `.webp`, under `images/cute/`.
   Random, not sequential: `RelationshipImage1.jpg` is guessable and that is the
   one thing his chosen privacy level depends on.
5. Append the new paths to the `relationshipImages` array in `Cute.html`.
6. Move the originals to `photos-in/archive/` so a second run cannot double-add
   them.
7. Fix the two known bugs while you are in there:
   - `images/June20261.jpeg` is referenced with a capital J but the file on disk
     is `june20261.jpeg`, so it 404s. Renaming it during ingest fixes it.
   - `Cute.html` has no `noindex` meta tag. Add
     `<meta name="robots" content="noindex, nofollow" />` like `sports.html` has,
     and add `Disallow: /Cute.html` and `Disallow: /images/cute/` to
     `robots.txt`.

### Wording changes

He will describe what he wants in chat, in plain English. Treat it as an edit to
`Cute.html`'s `messages` object, nothing more:

- Removing a line means deleting that string from its bank.
- Adding a line means adding a string to the bank he named.
- If he does not name a bank, ask which one. Do not guess.
- Keep his voice. These are his words to Chloe, not copy to improve.
- Never repeat a line that is already in the file.

### Non-repetition across runs

Every suggestion you make, and every change you apply, gets appended to
`personal/data/cute-log.json` with the date and whether he accepted or rejected
it. Read that file first on every run and never suggest anything already in it.
Without the log each run regresses to the same safe advice, which is the thing he
specifically asked to avoid. If the file does not exist, create it.

Do not rely on prompt edits alone for this. He edits those freely; the log is
what actually enforces it.

### Verify before reporting

```
python3 - <<'EOF'
import os,re
h=open('Cute.html',encoding='utf-8').read()
refs=re.findall(r"'images/([^']+)'",h)
disk=set(os.listdir('images'))
print("missing:",[r for r in refs if r not in disk])
EOF
```

Every referenced file must exist, including the two whose case is wrong today.
Then confirm no photo in `images/cute/` is over 250 KB and none still has EXIF.

### Publishing

He asked for one keypress. Commit on a branch, tell him the branch name and the
count of photos added, and push only when he says to publish. Then squash-merge
to `main` so Pages picks it up. Never push straight to `main`.

His Windows path for this repo is in the environment section below. Give him that
path, never a sandbox path and never a `localhost` URL.

## The rule that caused the most wasted work

**The email and the page are separate deliveries.** Editing the research layer
changes the email immediately, and changes the page only when
`build_personal.py` runs and the result is committed. Before the `publish` job
existed, `sports.html` was only ever rebuilt by hand, so owner-visible fixes
reached the inbox and never reached
<https://matthewmbowyer.github.io/UoEOMScDataScience/sports.html>. That is the
"I keep asking for fixes and I don't see them reflect" complaint.

Consequences when touching anything under `research`:

1. `python3 scripts/build_personal.py --today <YYYY-MM-DD> --research`, then
   commit `sports.html` **and** `personal/data/research.json`.
2. Never trust `pruning.as_of` for a live build. It is a pin that makes offline
   rebuilds reproducible and `--check` stable. Building a daily page against it
   is how October fixtures sat on the page in December.
3. `write_research_snapshot` decides what the page can render. A section added to
   the gather but not added there is invisible on the page while working in the
   email.

## Content rules (owner's, non-negotiable)

- **No news.** No headline sections, no per-sport brief, no Google News feed as a
  sports source. Fixtures in the last 7 days plus coming up, with the
  competition table underneath, and dated coming-up events, is the entire brief.
- **Nothing is invented.** A sport, team, date or price that no source published
  is never printed. A gap is stated, not filled.
- **Removed stays removed.** Cycling and Gymnastics are muted; NASCAR, WRC, FIA
  WEC and IMSA are removed at series level; FIFA World Cup and UEFA Euro are
  removed as competitions (their ESPN endpoints only serve 2026/2024, so they can
  never produce a fixture in the window). Muted sports must not appear in output
  or in suggestions. The muted-sports line is only printed when there is nothing
  else to print, because it read as a denial of a suggestion.
- **Rugby is Springbok internationals only.** South Africa against a national
  side, nothing else. Ulster vs Ospreys, URC, Champions Cup and Super Rugby are
  club rugby and are not shown; `_is_bok_international` is the gate (AC-R18).
- **Motorsport is F1, F1 esports and Trackmania.** No MotoGP, NASCAR, WRC, FIA
  WEC or IMSA in fixtures, coming up, standings or suggestions (AC-R19).
- **Eating out means buffets.** Buffet, all-you-can-eat, carvery, smorgasbord.
  Burgers, ribs, pizza and restaurant news are dropped (AC-R20).
- **A deal is only a deal if the page states a discount.** Normal prices are shown
  as normal. Cap 10 per section. No headline-only rows unless every priced source
  failed, and then the row says so.
- **GTA 6 and monitors are removed** from the price watch. Shoes must not return
  bags, socks, insoles or shoe racks.
- **Suggestions are opt-in.** `suggest_more` proposes sports not followed, each
  with its next real date and the command to add it. It never adds anything.

## Deals sources, measured 2026-12-02

Daddy's Deals is the Gauteng source, and its store feed beats scraping the page:

```
https://daddysdeals.co.za/wp-json/wc/store/products?per_page=100&page=N&on_sale=true
```

1,200 on-sale listings over 12 pages, 540 under `/deals/johannesburg/`, each with
`prices.sale_price` + `prices.regular_price`, its own categories, and a
`valid until <date>` line in the description. 1,002 are already expired, so the
expiry check is not optional. The Johannesburg grid page carries 30 cards of
which 14 are unique, so scraping it caps the section at eight priced rows however
the regex is tuned - that is why "it still expects me to parse the websites
myself". `_dd_store` reads the feed; `_daddysdeals` remains the fallback.

Categories are chosen by the site's own category names (`feed_categories` in
`follow.json`), not by words in a title. Title matching once put a burger combo
in "Buffets" and a hotel stay in "Great events".

`exclude` drops a word outright; `exclude_unless` drops it only when the title
names no footwear - the netball-shoe search returned a netball ball.

## Verification

```
python3 tests/verify_research.py             # research layer + workflow
python3 tests/verify_personal.py             # page/calendar generation
python3 tests/verify_gen13.py                # run-time + workflow grants
python3 scripts/build_personal.py --check    # pages/calendars current
```

All four must pass before reporting. They are the contract, not a formality.

## Traps found the hard way

- `build_sports` uses `_prune_as_of` when `--today` is absent. Pass `--today` for
  anything live.
- `write_research_snapshot` must list every section the page renders; a missing
  key renders as empty rather than failing.
- ESPN soccer accepts `?dates=YYYY` (a year) but **400s** on a start-end range.
  Its undated scoreboard only carries "on now and next", so last-7-days results
  need the year board merged in, deduped by `_event_key`.
- ESPN returns placeholder fixtures for some cricket leagues (`TBC v TBC`). Those
  are excluded from suggestions rather than printed dateless.
- WikiDeals lists are Cape Town venues; they will never match Gauteng place
  terms. Daddy's Deals is the Gauteng source.
- The workflow's `digest` and `weekly` jobs deliberately hold no write scope. The
  `publish` job is the single exception and widens `contents` only, for itself.
  It runs only on the daily schedule. A workflow edited on an unpushed branch
  publishes nothing: check `gh run view <id> --json jobs` for a `publish` job.
- `ics()` used to `max()` over events unconditionally. An empty calendar is
  legitimate - pruning can empty `sports.ics` entirely - and must not crash the
  build.

## Owner's environment

Windows. Host path for this repo:
`C:\Users\matthewbo\Matthew B Python Projects\Masters\openhands-projects\UoEOMScDataScience`.
A server started in the agent sandbox is not reachable from his browser; hand over
file paths and `.bat` launchers, never `localhost` URLs.

## 2027 goals tracker (`2027.html` + `scripts/tracker_{targets,report}.py`)

- Weeks run Monday-Sunday. `WEEK_OVERRIDES` in `scripts/tracker_targets.py`
  overrides the weekly target set for one week, keyed by that week's Monday ISO
  date. Week 1 (Mon 2026-12-28, only 3 days: Fri 1 - Sun 3 Jan) is `other: 2`
  ONLY — no CrossFit, weightlifting, technical practice or sleep target.
- Once a week is shorter than 7 days, weekly nutrition totals are prorated
  (`scaled_weekly_total` in Python, `scaledWeeklyTotal` in the page) by the
  days of that week that fall in the tracker year. Week 1 calories = 9600 not
  22400.
- The email (twice daily, 06:00 and 21:00 SAST) contains ONLY: still to do
  this week, all nutrition (green/red + ahead/behind weekly average vs the
  daily target), and the annual roll-up at the bottom. No body composition.
- The page shows a single daily protein alert (other nutrition is in the table
  only), three separate body-composition SVG line graphs with goal lines over
  the year, and a "How the year is going" overview of every goal's weekly and
  monthly hit rate.
- Run `python3 tests/verify_tracker.py` (offline) after any tracker edit; it
  also asserts the embedded `TRACKER` config equals `tracker_targets.config_dict()`.
