# Panathinaikos AKTOR Athens — auto-updating calendar

Publishes an iCalendar (`.ics`) feed of Panathinaikos fixtures **across all competitions** to
GitHub Pages, rebuilt twice a day by GitHub Actions. Subscribe once in Google / Apple / Outlook
Calendar and reschedules, venue changes and final scores arrive on their own.

**Feed:** `https://sharkbait10.github.io/pao-calendar/panathinaikos.ics`

## Setup

1. Create a repo and drop these files in at the root.
2. **Settings → Pages** → Source: *Deploy from a branch* → branch `main`, folder `/docs`.
3. **Settings → Actions → General** → Workflow permissions: *Read and write permissions*.
   Without this the workflow cannot push its commit.
4. Placeholders are already filled in for `sharkbait10/pao-calendar`.
5. **Actions → Update calendar → Run workflow** to build it immediately.

Locally:

```bash
python3 scripts/build_calendar.py              # all competitions
python3 scripts/build_calendar.py --no-paobc   # EuroLeague only

# Standard library only - nothing to install.
```

## Three sources, on purpose

| Source | Covers | How |
| --- | --- | --- |
| `sources/euroleague.py` | EuroLeague | Official public JSON feed, no API key, standard library only |
| `sources/esake.py` | Stoiximan GBL (authoritative), with results | Plain HTML from esake.gr, the league's own site |
| `sources/paobc.py` | Super Cup, Greek Cup; GBL only as a fallback | Plain HTML from paobc.gr, the club site |

EuroLeague games come from the official feed: all 38 rounds carry real kickoff times, venues and
live scores. GBL games come from esake.gr, the league's own site, which has official tip-off times
and **final scores** - paobc.gr never shows scores. paobc.gr is still needed for the Super Cup and
Greek Cup, which esake.gr does not cover.

esake.gr lists the Super Cup among its GBL games with nothing telling it apart, and prints team
names in Greek even on `/en/`. So each esake game is matched to the paobc fixture for the same game
(same day, same home/away) and takes its UID, its competition label and the English team names
from it. Matches are remembered in `esake_map` in the state file, so a later time change can't break
them.

Games whose tip-off isn't fixed yet (esake shows only a date, paobc prints `00:00`) are published as
**all-day events** marked tentative, not as games at midnight. They turn into timed events, with a
SEQUENCE bump, once the league sets the time.

### No browser, and no pretending to be one

paobc.gr has a "Verifying your browser…" bot challenge aimed at browser-like clients. Until late
November 2026 headless Chromium could pass it; since then it gets a `403` page that needs a human
click. A plain request that identifies itself honestly (`pao-calendar/1.0 (+repo URL)`) gets the
normal page, so that is what the source uses. Spoofing a Chrome User-Agent is exactly what gets
challenged - don't.

If the fetch fails (challenge page, HTTP error, no cards), the build **reuses the paobc fixtures from
the last good fetch**, stored under `last_good` in `docs/.calendar-state.json`, and exits 2 so the
run goes red. Subscribers keep their domestic games; you get a failed run to look at. The warning is
recorded in the state file too.

### Known: paobc.gr blocks GitHub, so the cups run on saved fixtures

Since 2026-11-30 paobc.gr serves GitHub's runners a `403` challenge whatever the User-Agent, while
the same request from a home connection works. esake.gr is reachable from the runners, so GBL stays
live. The Super Cup and Greek Cup are frozen at the last good paobc fetch.

That case alone keeps the run **green**, with a yellow "Running on saved fixtures" warning on the run
and the message in `warnings` in the state file. Otherwise every run would be red and a real failure
would hide in the noise. The run still goes **red** if esake.gr or the EuroLeague feed fails, or if
paobc.gr fails with no saved fixtures to fall back on.

## How updates reach subscribers

Calendar clients only revise an event they have already synced if the `UID` stays the same **and**
the `SEQUENCE` number goes up. Both are handled:

- EuroLeague events use the feed's stable game identifier (`E2026_7@paobc-calendar`).
- Scraped events use a key built from competition + teams, deliberately *not* the date, so a
  rescheduled game updates in place instead of appearing twice. A counter distinguishes repeat
  meetings of the same pairing, such as a playoff series.
- `docs/.calendar-state.json` stores a fingerprint per event; when a fixture's time, venue, status
  or score changes, only that event's `SEQUENCE` increments.

The build is deterministic: if nothing changed, the `.ics` is left untouched and no commit is made.
If a source is unreachable the script exits non-zero without writing, so a bad fetch can never blank
out a working calendar.

### Duplicate protection

A game listed by both sources is dropped from the scraped set. The primary filter is the competition
label, backed up by a time-and-opponent check (same opponent within 12 hours). Verified by running
the scraper with its EuroLeague filter disabled: all 15 overlapping fixtures were caught.

## Adding another competition

Write a module in `scripts/sources/` with a `fetch()` returning the dict shape documented in
`scripts/sources/__init__.py`, then register it in `gather()` in `build_calendar.py`. Nothing else
changes.

Greek Cup results would need another source: basket.gr (the federation, EOK).

## Files

```
scripts/build_calendar.py    merge, format, render, commit-avoidance
scripts/sources/euroleague.py  official feed (stdlib only)
scripts/sources/esake.py       league site, GBL (stdlib only)
scripts/sources/paobc.py       club site (stdlib only)
.github/workflows/           twice-daily cron + auto-commit
docs/index.html              subscribe page served by Pages
docs/panathinaikos.ics       generated feed
docs/.calendar-state.json    generated; tracks SEQUENCE — don't delete
```
