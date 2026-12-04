# Repo rules for this project (ready to install)

`AGENTS.md` is owner-controlled, so the agent cannot create it. Rename this file
to `AGENTS.md` in the repository root (or run `INSTALL_AGENTS_MD.bat`) and every
future agent session in this folder inherits it.

---

# AGENTS.md — UoEOMScDataScience

Repository skill file. It exists so a future session does not relearn the hard
parts. Keep it about how this repo works, not about any one task.

## What this repo is

A static e-portfolio (plain HTML/CSS/JS, no bundler, no package manager) plus two
unlisted personal pages, `sports.html` and `good_hubby.html`. Those two are not
private: the repository is public and Pages serves them.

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
