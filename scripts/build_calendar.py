#!/usr/bin/env python3
"""
Build an auto-updating iCalendar feed of Panathinaikos AKTOR Athens fixtures.

Sources (see scripts/sources/):
  * euroleague - official public feed. Authoritative for EuroLeague: real kickoff
    times for the full season, venues, scores. No key, no bot protection.
  * esake      - the Greek league's site, plain HTML. Authoritative for
    Stoiximan GBL: official times, venues and final scores.
  * paobc      - the club site, plain HTML. Supplies everything else: Super Cup,
    Greek Cup - and GBL as a fallback when esake has nothing.

esake and paobc are optional. If one fails, the build reuses its fixtures from
the last run where it worked (kept in the state file), logs a warning and exits
2 - so subscribers keep their games while the run still goes red.

Output is deterministic: an unchanged fixture list leaves the .ics untouched, so
the daily cron does not produce empty commits.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import pathlib
import sys
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from sources import esake, euroleague, paobc  # noqa: E402

TEAM_MARKER = "PANATHINAIKOS"
CALENDAR_NAME = "Panathinaikos AKTOR Athens"
CALENDAR_DESC = "All competitions: EuroLeague, Stoiximan GBL, Super Cup, Greek Cup"
UID_DOMAIN = "paobc-calendar"          # any stable string; never change it
GAME_DURATION = timedelta(hours=2)
ATHENS = ZoneInfo("Europe/Athens")
DTSTAMP_TOKEN = "@@DTSTAMP@@"

# A paobc fixture this close to a EuroLeague one against the same opponent is
# assumed to be the same game listed twice under a different competition label.
DUPLICATE_WINDOW = timedelta(hours=12)


# --------------------------------------------------------------------------- #
# Gathering
# --------------------------------------------------------------------------- #

def gather(
    season: str | None, use_domestic: bool, state: dict
) -> tuple[list[dict], list[str], list[str], dict, dict]:
    """
    Returns (fixtures, problems, notices, last_good, esake_map). Problems turn the
    run red; notices are only logged and recorded. The last two are what to store
    in the state file for the next run.
    """
    problems: list[str] = []
    notices: list[str] = []
    last_good = dict(state.get("last_good", {}))
    esake_map = state.get("esake_map", {"keys": {}, "teams": {}})

    fixtures = euroleague.fetch(season)          # fatal if this fails - see main()
    print(f"euroleague: {len(fixtures)} fixtures")

    if use_domestic:
        # paobc.gr blocks GitHub's runners (since 2026-11-30) and now only adds
        # the cups, so running on its saved fixtures is a notice, not a red run -
        # otherwise every run is red and a real failure (esake breaking) hides in
        # the noise. With nothing saved to fall back on it is still a problem.
        club = fetch_with_fallback(
            "paobc", "paobc.gr", paobc.fetch, last_good, problems, notices=notices
        )
        league = fetch_with_fallback("esake", "esake.gr", esake.fetch, last_good, problems)
        domestic, esake_map = merge_esake(league, club, esake_map)
        fixtures += deduplicate(fixtures, domestic)

    for problem in problems:
        print(f"WARNING: {problem}", file=sys.stderr)
    for notice in notices:
        print(f"NOTICE: {notice}", file=sys.stderr)
        if os.environ.get("GITHUB_ACTIONS") == "true":
            # Yellow annotation on the run summary, so a green run still says so.
            print(f"::warning title=Running on saved fixtures::{notice}")
    return fixtures, problems, notices, last_good, esake_map


def fetch_with_fallback(
    name, label, fetcher, last_good: dict, problems: list[str],
    notices: list[str] | None = None,
) -> list[dict]:
    """
    Run one optional source. On failure fall back to the fixtures from the last
    run where it worked, so a blocked site freezes its games instead of deleting
    them. A failure lands in `problems`, which turns the run red - unless
    `notices` is given and saved fixtures were reused, then it goes there.
    Updates `last_good` in place.
    """
    previous = last_good.get(name)
    try:
        fresh = fetcher()
    except Exception as error:                    # noqa: BLE001 - never fail the build on a scrape
        if previous and previous.get("fixtures"):
            restored = [_deserialise(item) for item in previous["fixtures"]]
            (problems if notices is None else notices).append(
                f"{label} fetch failed ({error}) - reusing {len(restored)} fixtures "
                f"from the last good fetch at {previous.get('fetched', '?')}"
            )
            return restored
        problems.append(f"{label} fetch failed ({error}) - no fixtures from it")
        return []

    print(f"{name}: {len(fresh)} fixtures")
    serialised = [_serialise(item) for item in fresh]
    # Only restamp when the fixtures differ, or the state file would change -
    # and get committed - on every single run.
    if not previous or previous.get("fixtures") != serialised:
        last_good[name] = {
            "fetched": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "fixtures": serialised,
        }
    return fresh


def merge_esake(
    league: list[dict], club: list[dict], esake_map: dict
) -> tuple[list[dict], dict]:
    """
    Combine esake.gr (authoritative for GBL) with paobc.gr (everything else).

    Each esake game is matched to the paobc fixture for the same game - same day,
    same home/away - and inherits from it:
      * its key, so UIDs that subscribers already hold keep updating in place;
      * its competition label - esake lists the Super Cup among GBL games with
        nothing to tell them apart;
      * the English team names, since esake prints Greek ones even on /en/.
    A match is recorded in `esake_map` and reused from then on, so it survives
    the tip-off time moving later (which would break a time-window match).

    Unmatched paobc fixtures are kept, except GBL ones while esake has data -
    the league's own list wins for its competition.
    """
    keys = dict(esake_map.get("keys", {}))
    teams = dict(esake_map.get("teams", {}))
    by_key = {item["key"]: item for item in club}
    used: set[str] = set()

    merged = []
    for game in league:
        match = by_key.get(keys.get(game["esake_game"], ""))
        if match is None:
            match = next(
                (
                    item for item in club
                    if item["key"] not in used
                    and _is_home(item) == (game["home_id"] == esake.TEAM_ID)
                    and abs(item["start"] - game["start"]) < DUPLICATE_WINDOW
                ),
                None,
            )
        game = dict(game)
        if match is not None:
            used.add(match["key"])
            keys[game["esake_game"]] = match["key"]
            _learn(teams, game["home_id"], match["home"])
            _learn(teams, game["away_id"], match["away"])
            if match["competition"] != game["competition"]:
                game["competition"], game["round"] = match["competition"], ""
            game["venue"] = match["venue"] or game["venue"]
        game["key"] = keys.setdefault(game["esake_game"], game["key"])
        game["home"] = teams.get(game["home_id"], game["home"])
        game["away"] = teams.get(game["away_id"], game["away"])
        merged.append(game)

    for item in club:
        if item["key"] in used:
            continue
        if league and item["competition"] == esake.COMPETITION:
            continue
        merged.append(item)

    return merged, {"keys": keys, "teams": teams}


def _serialise(fixture: dict) -> dict:
    return {**fixture, "start": fixture["start"].isoformat()}


def _deserialise(fixture: dict) -> dict:
    return {**fixture, "start": datetime.fromisoformat(fixture["start"])}


def _learn(teams: dict, team_id: str, name: str) -> None:
    """Remember a team's English name; prefer an all-Latin spelling if seen."""
    if not team_id or not name:
        return
    known = teams.get(team_id)
    if known is None or (not known.isascii() and name.isascii()):
        teams[team_id] = name


def deduplicate(existing: list[dict], candidates: list[dict]) -> list[dict]:
    """Drop scraped fixtures that duplicate one already covered by the feed."""
    kept = []
    for candidate in candidates:
        clash = any(
            abs(candidate["start"] - known["start"]) < DUPLICATE_WINDOW
            and _opponent(candidate).upper()[:8] == _opponent(known).upper()[:8]
            for known in existing
        )
        if not clash:
            kept.append(candidate)
    dropped = len(candidates) - len(kept)
    if dropped:
        print(f"  dropped {dropped} duplicate(s) already in the EuroLeague feed")
    return kept


def _opponent(fixture: dict) -> str:
    return fixture["away"] if _is_home(fixture) else fixture["home"]


def _is_home(fixture: dict) -> bool:
    return TEAM_MARKER in fixture["home"].upper()


# Club acronyms that must stay capitalised. Tokens without vowels (BC, FC, KK)
# are detected automatically; these are the ones that would otherwise be
# mangled into "Paok". Add to the set if an opponent shows up looking wrong.
ACRONYMS = {"PAOK", "AEK", "PAO", "ASK", "ASVEL", "LDLC", "IBI", "EA7", "CSKA", "UCAM", "KK"}
VOWELS = set("AEIOU")


def tidy_name(name: str) -> str:
    """paobc.gr shouts every name in caps; the EuroLeague feed does not."""
    if not name.isupper():
        return name
    words = []
    for word in name.split():
        core = word.strip(".,-")
        if core in ACRONYMS or not (set(core) & VOWELS):
            words.append(word)
        else:
            words.append(word.capitalize())
    return " ".join(words)


# --------------------------------------------------------------------------- #
# Formatting
# --------------------------------------------------------------------------- #

def to_event(fixture: dict) -> dict:
    home, away = fixture["home"], fixture["away"]
    played = fixture["home_score"] is not None and fixture["away_score"] is not None
    at_home = _is_home(fixture)

    # Titles lead with the opponent. Our own name is the one thing you already
    # know, and in a month view the summary is usually truncated - so spending
    # the first 25 characters on "Panathinaikos AKTOR Athens" hides the only
    # detail worth seeing at a glance.
    opponent = tidy_name(_opponent(fixture))
    summary = f"{'🏠 vs' if at_home else '✈️ @'} {opponent}"

    if played:
        ours = fixture["home_score"] if at_home else fixture["away_score"]
        theirs = fixture["away_score"] if at_home else fixture["home_score"]
        result = "W" if ours > theirs else ("L" if ours < theirs else "D")
        summary = f"{summary} {result} {ours}-{theirs}"   # our score first

    tag = " / ".join(part for part in (fixture["competition"], fixture["round"]) if part)
    if tag:
        summary = f"{summary} ({tag})"

    # The description still names both sides, so the full matchup is one tap away.
    description = [f"{tidy_name(home)} vs {tidy_name(away)}"]
    if tag:
        description.append(tag)
    if fixture["venue"]:
        description.append(f"Venue: {fixture['venue']}")
    if played:
        description.append(
            f"Final: {tidy_name(home)} {fixture['home_score']} - "
            f"{fixture['away_score']} {tidy_name(away)}"
        )
    description.append(f"Source: {fixture['source']}")

    return {
        "uid": f"{fixture['key']}@{UID_DOMAIN}",
        "start": fixture["start"],
        "end": fixture["start"] + GAME_DURATION,
        "summary": summary,
        "location": fixture["venue"],
        "description": "\n".join(description),
        "status": "CONFIRMED" if (played or fixture["status"] == "confirmed") else "TENTATIVE",
        "url": fixture["url"],
        # Tip-off not fixed yet: an all-day entry, not a game at a fake midnight.
        "all_day": bool(fixture.get("all_day")) and not played,
    }


# --------------------------------------------------------------------------- #
# iCalendar serialisation
# --------------------------------------------------------------------------- #

def escape(value: str) -> str:
    """Escape per RFC 5545 section 3.3.11."""
    return (
        value.replace("\\", "\\\\")
        .replace(";", "\\;")
        .replace(",", "\\,")
        .replace("\r\n", "\\n")
        .replace("\n", "\\n")
    )


def fold(line: str) -> str:
    """Fold content lines at 75 octets, continuing with a leading space."""
    if len(line.encode("utf-8")) <= 75:
        return line
    chunks, current = [], b""
    for char in line:
        encoded = char.encode("utf-8")
        limit = 75 if not chunks else 74      # continuation lines spend a byte on the space
        if len(current) + len(encoded) > limit:
            chunks.append(current)
            current = b""
        current += encoded
    chunks.append(current)
    return "\r\n ".join(chunk.decode("utf-8") for chunk in chunks)


def stamp(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def fingerprint(event: dict) -> str:
    """Hash of the fields a subscriber would notice changing."""
    payload = "|".join([
        stamp(event["start"]), stamp(event["end"]), event["summary"],
        event["location"], event["description"], event["status"],
    ] + (["all-day"] if event["all_day"] else []))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def render(events: list[dict], sequences: dict[str, int]) -> str:
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        f"PRODID:-//{UID_DOMAIN}//Panathinaikos fixtures//EN",
        "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
        f"X-WR-CALNAME:{escape(CALENDAR_NAME)}",
        f"X-WR-CALDESC:{escape(CALENDAR_DESC)}",
        "X-WR-TIMEZONE:Europe/Athens",
        "REFRESH-INTERVAL;VALUE=DURATION:PT6H",
        "X-PUBLISHED-TTL:PT6H",
    ]
    for event in sorted(events, key=lambda item: item["start"]):
        lines += [
            "BEGIN:VEVENT",
            f"UID:{event['uid']}",
            f"DTSTAMP:{DTSTAMP_TOKEN}",
            *_event_times(event),
            f"SEQUENCE:{sequences.get(event['uid'], 0)}",
            f"SUMMARY:{escape(event['summary'])}",
            f"STATUS:{event['status']}",
            "TRANSP:TRANSPARENT",
        ]
        if event["location"]:
            lines.append(f"LOCATION:{escape(event['location'])}")
        if event["description"]:
            lines.append(f"DESCRIPTION:{escape(event['description'])}")
        if event["url"]:
            lines.append(f"URL:{event['url']}")
        lines.append("END:VEVENT")
    lines.append("END:VCALENDAR")
    return "\r\n".join(fold(line) for line in lines) + "\r\n"


def _event_times(event: dict) -> list[str]:
    if not event["all_day"]:
        return [f"DTSTART:{stamp(event['start'])}", f"DTEND:{stamp(event['end'])}"]
    day = event["start"].astimezone(ATHENS).date()
    return [
        f"DTSTART;VALUE=DATE:{day:%Y%m%d}",
        f"DTEND;VALUE=DATE:{day + timedelta(days=1):%Y%m%d}",
    ]


def strip_dtstamp(text: str) -> str:
    return "\n".join(
        line for line in text.replace("\r\n", "\n").split("\n")
        if not line.startswith("DTSTAMP:")
    )


# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #

def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", default="docs/panathinaikos.ics")
    parser.add_argument("--state", default="docs/.calendar-state.json")
    parser.add_argument("--season", default=None, help="e.g. E2026 (default: current)")
    parser.add_argument("--no-paobc", action="store_true",
                        help="EuroLeague only; skip esake.gr and paobc.gr")
    args = parser.parse_args()

    output_path = pathlib.Path(args.output)
    state_path = pathlib.Path(args.state)
    output_path.parent.mkdir(parents=True, exist_ok=True)

    state = {}
    if state_path.exists():
        try:
            state = json.loads(state_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            state = {}
    previous = state.get("events", {})

    try:
        fixtures, problems, notices, last_good, esake_map = gather(
            args.season, use_domestic=not args.no_paobc, state=state
        )
    except Exception as error:                    # noqa: BLE001
        # Never overwrite a good calendar with a broken one.
        print(f"ERROR: could not build fixture list: {error}", file=sys.stderr)
        return 1

    events = [to_event(fixture) for fixture in fixtures]
    if not events:
        print("ERROR: no events, refusing to write", file=sys.stderr)
        return 1

    # SEQUENCE only moves for events that genuinely changed - that is what makes
    # a calendar client revise an already-synced entry instead of ignoring it.
    sequences, changed = {}, []
    # Keep history for events missing from this run. If a source drops out and
    # later comes back, its events must resume their old SEQUENCE - restarting
    # at 0 would go backwards, and clients may then ignore their updates.
    current_uids = {event["uid"] for event in events}
    new_state = {uid: entry for uid, entry in previous.items() if uid not in current_uids}
    for event in events:
        uid = event["uid"]
        current = fingerprint(event)
        old = previous.get(uid)
        if old is None:
            sequence = 0
        elif old.get("fingerprint") == current:
            sequence = old.get("sequence", 0)
        else:
            sequence = old.get("sequence", 0) + 1
            changed.append(event["summary"])
        sequences[uid] = sequence
        new_state[uid] = {"fingerprint": current, "sequence": sequence}

    body = render(events, sequences)

    calendar_changed = True
    if output_path.exists():
        calendar_changed = strip_dtstamp(output_path.read_bytes().decode("utf-8")) != strip_dtstamp(body)

    # The state file must be written even when the calendar itself is unchanged,
    # otherwise the SEQUENCE baseline is never recorded and the first real
    # reschedule would go out at SEQUENCE:0 - the same value subscribers already
    # hold, which some clients take as "nothing to see here". Comparing the event
    # map (not the timestamp) keeps this from producing a commit every day.
    # Warnings are compared too, so a failure (or recovery) is always recorded.
    state_changed = (
        previous != new_state
        or state.get("last_good", {}) != last_good
        or state.get("esake_map", {"keys": {}, "teams": {}}) != esake_map
        or state.get("warnings", []) != problems + notices
        or not state_path.exists()
    )

    # Exit 2 means "calendar written, but a source was skipped". The workflow
    # turns that into a failed run so a silently degraded feed gets noticed
    # instead of sitting there missing a whole competition. Notices (paobc.gr
    # running on its saved fixtures) do not count; see gather().
    exit_code = 2 if problems else 0

    if not calendar_changed and not state_changed:
        print("no changes - calendar left untouched")
        return exit_code

    if calendar_changed:
        output_path.write_text(
            body.replace(DTSTAMP_TOKEN, stamp(datetime.now(timezone.utc))),
            encoding="utf-8", newline="",
        )

    if state_changed:
        state_path.write_text(
            json.dumps(
                {
                    "updated": datetime.now(timezone.utc).isoformat(),
                    "warnings": problems + notices,
                    "events": new_state,
                    "last_good": last_good,
                    "esake_map": esake_map,
                },
                indent=2,
            ),
            encoding="utf-8",
        )

    if not calendar_changed:
        print("calendar unchanged; recorded sequence baseline")
        return exit_code

    by_competition: dict[str, int] = {}
    for fixture in fixtures:
        by_competition[fixture["competition"]] = by_competition.get(fixture["competition"], 0) + 1
    print(f"wrote {output_path}: {len(events)} events " + str(by_competition))
    for summary in changed:
        print(f"  changed: {summary}")
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
