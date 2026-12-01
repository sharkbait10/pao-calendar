#!/usr/bin/env python3
"""
Build an auto-updating iCalendar feed of Panathinaikos AKTOR Athens fixtures.

Sources (see scripts/sources/):
  * euroleague - official public feed. Authoritative for EuroLeague: real kickoff
    times for the full season, venues, scores. No key, no bot protection.
  * paobc      - the club site, fetched as plain HTML. Supplies every other
    competition: Stoiximan GBL, Super Cup, Greek Cup.

The paobc source is optional. If the fetch fails, the build reuses the fixtures
from the last run where it worked (kept in the state file), logs a warning and
exits 2 - so subscribers keep their domestic games while the run still goes red.

Output is deterministic: an unchanged fixture list leaves the .ics untouched, so
the daily cron does not produce empty commits.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import pathlib
import sys
from datetime import datetime, timedelta, timezone

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from sources import euroleague, paobc  # noqa: E402

TEAM_MARKER = "PANATHINAIKOS"
CALENDAR_NAME = "Panathinaikos AKTOR Athens"
CALENDAR_DESC = "All competitions: EuroLeague, Stoiximan GBL, Super Cup, Greek Cup"
UID_DOMAIN = "paobc-calendar"          # any stable string; never change it
GAME_DURATION = timedelta(hours=2)
DTSTAMP_TOKEN = "@@DTSTAMP@@"

# A paobc fixture this close to a EuroLeague one against the same opponent is
# assumed to be the same game listed twice under a different competition label.
DUPLICATE_WINDOW = timedelta(hours=12)


# --------------------------------------------------------------------------- #
# Gathering
# --------------------------------------------------------------------------- #

def gather(
    season: str | None, use_paobc: bool, last_good: dict | None
) -> tuple[list[dict], list[str], dict | None]:
    """
    Returns (fixtures, problems, paobc_snapshot). The snapshot is what to store as
    the new last-good paobc data: fresh fixtures on success, else the old one.
    """
    problems: list[str] = []

    fixtures = euroleague.fetch(season)          # fatal if this fails - see main()
    print(f"euroleague: {len(fixtures)} fixtures")

    snapshot = last_good
    if use_paobc:
        try:
            extra = paobc.fetch()
            print(f"paobc: {len(extra)} non-EuroLeague fixtures")
            serialised = [_serialise(item) for item in extra]
            # Only restamp when the fixtures differ, or the state file would
            # change - and get committed - on every single run.
            if not last_good or last_good.get("fixtures") != serialised:
                snapshot = {
                    "fetched": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                    "fixtures": serialised,
                }
        except Exception as error:                # noqa: BLE001 - never fail the build on a scrape
            if last_good and last_good.get("fixtures"):
                extra = [_deserialise(item) for item in last_good["fixtures"]]
                problems.append(
                    f"paobc.gr fetch failed ({error}) - reusing {len(extra)} fixtures "
                    f"from the last good fetch at {last_good.get('fetched', '?')}"
                )
            else:
                extra = []
                problems.append(f"paobc.gr fetch failed ({error}) - EuroLeague only")
        fixtures += deduplicate(fixtures, extra)

    for problem in problems:
        print(f"WARNING: {problem}", file=sys.stderr)
    return fixtures, problems, snapshot


def _serialise(fixture: dict) -> dict:
    return {**fixture, "start": fixture["start"].isoformat()}


def _deserialise(fixture: dict) -> dict:
    return {**fixture, "start": datetime.fromisoformat(fixture["start"])}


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
ACRONYMS = {"PAOK", "AEK", "PAO", "ASVEL", "LDLC", "IBI", "EA7", "CSKA", "UCAM", "KK"}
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
    ])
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
            f"DTSTART:{stamp(event['start'])}",
            f"DTEND:{stamp(event['end'])}",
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
                        help="EuroLeague only; skip the club-site fetch")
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
    last_good = state.get("last_good", {}).get("paobc")

    try:
        fixtures, problems, paobc_snapshot = gather(
            args.season, use_paobc=not args.no_paobc, last_good=last_good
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
        or last_good != paobc_snapshot
        or state.get("warnings", []) != problems
        or not state_path.exists()
    )

    # Exit 2 means "calendar written, but a source was skipped". The workflow
    # turns that into a failed run so a silently degraded feed gets noticed
    # instead of sitting there missing a whole competition.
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
                    "warnings": problems,
                    "events": new_state,
                    "last_good": {"paobc": paobc_snapshot} if paobc_snapshot else {},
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
