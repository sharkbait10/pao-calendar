"""
esake.gr source: the Greek league's own site (ΕΣΑΚΕ). Authoritative for Stoiximan
GBL - official tip-off times, venues and final scores, which paobc.gr never shows.

Plain HTML, standard library only, no bot protection. Unlike paobc.gr it is also
reachable from GitHub's runners (checked 2026-12-01; paobc.gr serves those a 403).

The team page lists the season of the championship the site has selected by
default - the current one - so there is no season code to roll over.

Quirks, all handled below:
  * Team names are Greek even on /en/. build_calendar.py swaps in the English
    names learned from matching paobc fixtures; see merge_esake() there.
  * Dates carry no year ("Sun 6 Dec - 14:00"); the year comes from the month
    heading above each block ("December 2026").
  * Games whose tip-off is not fixed yet have a date and no time. Those come back
    with all_day=True rather than a fake midnight.
  * The Super Cup is listed among the GBL games ("01 series" in September) with
    nothing marking it as a different competition. The build relabels it by
    matching it to the paobc Super Cup fixture.
"""

from __future__ import annotations

import html
import re
import urllib.error

from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from . import _net

ATHENS = ZoneInfo("Europe/Athens")
TEAM_ID = "00000001"     # Panathinaikos on esake.gr
URL = f"https://www.esake.gr/en/action/EsaketeamView?idteam={TEAM_ID}&mode=3"
GAME_URL = "https://www.esake.gr/en/action/EsakegameView?idgame={}&mode=3"
USER_AGENT = "pao-calendar/1.0 (+https://github.com/sharkbait10/pao-calendar)"
TIMEOUT_S = 30
COMPETITION = "STOIXIMAN GBL"

MONTHS = {name: number for number, name in enumerate(
    ["january", "february", "march", "april", "may", "june", "july",
     "august", "september", "october", "november", "december"], start=1)}

BLOCK_RE = re.compile(
    r'(<div class="esake-program-series-title">.*?</div>|<div class="esake-program-game">)', re.S
)
HEADING_RE = re.compile(r'<div class="esake-program-series-title">(.*?)</div>', re.S)
SERIES_RE = re.compile(r"<h5>(.*?)</h5>", re.S)
INFO_RE = re.compile(r'esake-program-game-info[^"]*">(.*?)</div>', re.S)
GAME_ID_RE = re.compile(r"idgame=([0-9A-F]+)")
SIDE_RE = re.compile(r'<div class="col-lg-5[^"]*">(.*?)</div>', re.S)
SCORE_RE = re.compile(r'<div class="col-lg-2[^"]*">(.*?)</div>', re.S)
TEAM_IMG_RE = re.compile(r"esaketeam/([0-9A-F]+)/")
DAY_RE = re.compile(r"(\d{1,2})\s+([A-Za-z]{3})")
CLOCK_RE = re.compile(r"(\d{1,2}):(\d{2})")


def _text(value: str) -> str:
    value = re.sub(r"<br\s*/?>", " ", value)
    value = re.sub(r"<[^>]+>", " ", value)
    return re.sub(r"\s+", " ", html.unescape(value).replace("\xa0", " ")).strip()


def fetch() -> list[dict]:
    """Every listed game of the current season. Raises on any fetch/parse failure."""
    try:
        page = _net.read_url(URL, USER_AGENT, timeout=TIMEOUT_S)
    except urllib.error.HTTPError as error:
        raise RuntimeError(f"esake.gr HTTP {error.code}") from None
    except (TimeoutError, urllib.error.URLError, OSError) as error:
        # Reached only after _net has already retried; a bare timeout used to
        # escape as a raw urllib error and read like a crash in the log.
        raise RuntimeError(f"esake.gr unreachable after retries ({error})") from None

    fixtures = parse(page)
    if not fixtures:
        raise RuntimeError("esake.gr returned no games - page layout changed?")
    return fixtures


def parse(page: str) -> list[dict]:
    fixtures, seen = [], set()
    year_month = None
    tokens = BLOCK_RE.split(page)
    for index, token in enumerate(tokens):
        heading = HEADING_RE.match(token)
        if heading:
            year_month = _year_month(_text(heading.group(1)))
            continue
        if token != '<div class="esake-program-game">' or year_month is None:
            continue
        fixture = _parse_game(tokens[index + 1], *year_month)
        # The page repeats the next/last game in its header; count each game once.
        if fixture and fixture["esake_game"] not in seen:
            seen.add(fixture["esake_game"])
            fixtures.append(fixture)
    return sorted(fixtures, key=lambda item: item["start"])


def _year_month(heading: str) -> tuple[int, int] | None:
    match = re.match(r"([A-Za-z]+)\s+(\d{4})", heading)
    if not match or match.group(1).lower() not in MONTHS:
        return None
    return int(match.group(2)), MONTHS[match.group(1).lower()]


def _parse_game(block: str, year: int, month: int) -> dict | None:
    game_id = GAME_ID_RE.search(block)
    sides = SIDE_RE.findall(block)
    infos = [_text(info) for info in INFO_RE.findall(block)]
    if not (game_id and len(sides) >= 2 and infos):
        return None

    day = DAY_RE.search(infos[0])
    if not day:
        return None
    clock = CLOCK_RE.search(infos[0])
    hour, minute = (int(clock.group(1)), int(clock.group(2))) if clock else (0, 0)
    start = datetime(year, month, int(day.group(1)), hour, minute, tzinfo=ATHENS)

    (home_id, home), (away_id, away) = (_side(side) for side in sides[:2])
    home_score = away_score = None
    score = SCORE_RE.search(block)
    if score:
        numbers = re.findall(r"\d{1,3}", _text(score.group(1)))
        if len(numbers) == 2:
            home_score, away_score = int(numbers[0]), int(numbers[1])

    series = SERIES_RE.search(block)
    round_number = re.match(r"\d+", _text(series.group(1))) if series else None

    return {
        "key": f"esake-{game_id.group(1)}",
        "source": "esake",
        "competition": COMPETITION,
        "round": f"Round {int(round_number.group(0))}" if round_number else "",
        "start": start.astimezone(timezone.utc),
        "all_day": clock is None,
        "home": home,
        "away": away,
        "venue": infos[1] if len(infos) > 1 else "",
        "home_score": home_score,
        "away_score": away_score,
        "status": "confirmed" if clock else "tentative",
        "url": GAME_URL.format(game_id.group(1)),
        "esake_game": game_id.group(1),
        "home_id": home_id,
        "away_id": away_id,
    }


def _side(column: str) -> tuple[str, str]:
    team = TEAM_IMG_RE.search(column)
    return (team.group(1) if team else ""), _text(column)
