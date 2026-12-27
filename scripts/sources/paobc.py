"""
paobc.gr source: the club's own schedule page, which is the only place that lists
Greek League (Stoiximan GBL), Super Cup and Greek Cup fixtures alongside EuroLeague.

Fetched with plain urllib under an honest, non-browser User-Agent. The site's
bot challenge ("Verifying your browser") is aimed at browser-like clients: since
late November 2026 it serves headless Chromium (and any request claiming to be
Chrome) a 403 page that needs a human click, while a plain client that names
itself gets the normal 200 page. Do not "fix" a block by spoofing a browser UA -
that is exactly what gets challenged. If the challenge page ever comes back,
fetch() raises so the build degrades loudly and keeps the last good fixtures.

Two quirks of the page, both handled below:
  * Fixtures that have been announced but not yet scheduled are rendered with the
    page's own publish timestamp and no team names or venue. Those are skipped -
    otherwise the calendar fills with phantom games at the same meaningless time.
  * Times are Athens local, so they are converted to UTC via zoneinfo. Do not
    hardcode an offset; Greece switches between UTC+2 and UTC+3.
"""

from __future__ import annotations

import html
import re
import sys
import unicodedata
import urllib.error

from collections import Counter, defaultdict
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from . import _net

ATHENS = ZoneInfo("Europe/Athens")
BASE = "https://www.paobc.gr/en/schedule/"
MAX_PAGES = 12          # safety stop; the season listing is ~4 pages
TIMEOUT_S = 30
USER_AGENT = "pao-calendar/1.0 (+https://github.com/sharkbait10/pao-calendar)"

CARD_RE = re.compile(
    r'<div class="game relative.*?(?=<div class="game relative|</section>)', re.S
)
LEAGUE_RE = re.compile(r'game__data__league">(.*?)</div>', re.S)
DATE_RE = re.compile(r'game__data__date.*?<span>(.*?)</span>\s*<span>(.*?)</span>', re.S)
STADIUM_RE = re.compile(r'game__data__stadium">(.*?)</div>', re.S)
NAMES_RE = re.compile(r'game__header__name__link">(.*?)</h3>', re.S)
SPAN_RE = re.compile(r"<span>(.*?)</span>", re.S)
SCORE_RE = re.compile(r'game__header__score[^>]*>(.*?)</div>', re.S)


def _text(value: str) -> str:
    # Raw HTML keeps entities (&quot;, &amp;) that a browser's DOM had decoded.
    return html.unescape(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", value))).strip()


def fetch(skip_competitions: tuple[str, ...] = ("EUROLEAGUE",)) -> list[dict]:
    """
    Fetch every page of the schedule and return fixtures.

    `skip_competitions` drops leagues already covered by a better source - by
    default EuroLeague, which comes from the official feed with full-season dates.
    Raises RuntimeError on a challenge page or HTTP error, so the caller can degrade.
    """
    pages: list[str] = []
    for number in range(1, MAX_PAGES + 1):
        url = BASE if number == 1 else f"{BASE}page/{number}/"
        page = _get(url)
        if page is None:          # 404 past the last page
            break
        if "Verifying your browser" in page:
            raise RuntimeError(f"paobc.gr served its bot challenge for {url}")
        if not CARD_RE.search(page):
            break
        pages.append(page)

    if not pages:
        raise RuntimeError("paobc.gr returned no schedule cards")
    return _parse_pages(pages, skip_competitions)


def _get(url: str) -> str | None:
    """Page text, or None for the 404 that marks the end of the listing."""
    try:
        return _net.read_url(url, USER_AGENT, timeout=TIMEOUT_S)
    except urllib.error.HTTPError as error:
        if error.code == 404 and url != BASE:
            return None
        body = error.read().decode("utf-8", errors="replace")
        if "Verifying your browser" in body:
            raise RuntimeError(f"paobc.gr served its bot challenge (HTTP {error.code})") from None
        raise RuntimeError(f"paobc.gr HTTP {error.code} for {url}") from None
    except (TimeoutError, urllib.error.URLError, OSError) as error:
        # Reached only after _net has exhausted its retries. Reported as
        # unreachable so a blip never reads like a parser or markup failure.
        raise RuntimeError(f"paobc.gr unreachable after retries ({error})") from None


def _parse_pages(pages: list[str], skip_competitions: tuple[str, ...]) -> list[dict]:
    raw = []
    for page in pages:
        for card in CARD_RE.findall(page):
            parsed = _parse_card(card)
            if parsed:
                raw.append(parsed)

    # Unscheduled fixtures all inherit the page's publish timestamp. If the same
    # minute shows up repeatedly it is that placeholder, not a real tip-off.
    repeated = {
        moment for moment, count in Counter(item["start"] for item in raw).items() if count >= 3
    }

    skip = tuple(name.upper() for name in skip_competitions)
    fixtures, seen = [], defaultdict(int)
    for item in raw:
        if item["start"] in repeated:
            continue
        if any(name in item["competition"].upper() for name in skip):
            continue

        # Stable key that survives a reschedule, so the event updates in place.
        # The counter separates repeat meetings of the same pairing (playoff series).
        signature = f"{item['competition']}|{item['home']}|{item['away']}"
        seen[signature] += 1
        slug = re.sub(r"[^a-z0-9]+", "-", signature.lower()).strip("-")
        item["key"] = f"paobc-{slug}-{seen[signature]}"
        fixtures.append(item)
    return fixtures


def _parse_card(card: str) -> dict | None:
    league = LEAGUE_RE.search(card)
    date_match = DATE_RE.search(card)
    names_match = NAMES_RE.search(card)
    if not (league and date_match and names_match):
        return None

    names = [_text(span) for span in SPAN_RE.findall(names_match.group(1))]
    names = [name for name in names if name]
    if len(names) < 2:
        return None  # placeholder row: announced but not yet scheduled

    start = _parse_datetime(_text(date_match.group(1)), _text(date_match.group(2)))
    if not start:
        # A card with real team names but an unreadable date is a fixture we are
        # losing. Never swallow this quietly - that is how the Super Cup game
        # against PAOK went missing.
        print(
            f"WARNING: paobc.gr fixture skipped, unparseable date "
            f"{_text(date_match.group(1))!r} {_text(date_match.group(2))!r} "
            f"({names[0]} vs {names[1]})",
            file=sys.stderr,
        )
        return None

    stadium = STADIUM_RE.search(card)
    home_score, away_score = _parse_scores(card)
    # The site prints "00:00" for games whose tip-off is not fixed yet.
    time_known = bool(re.match(r"\d{1,2}[:.]\d{2}", _text(date_match.group(2)))) and not re.match(
        r"0?0[:.]00$", _text(date_match.group(2))
    )

    return {
        "source": "paobc",
        "competition": _text(league.group(1)),
        "round": "",
        "start": start,
        "home": names[0],
        "away": names[1],
        "venue": _text(stadium.group(1)) if stadium else "",
        "home_score": home_score,
        "away_score": away_score,
        "status": "confirmed" if time_known else "tentative",
        "all_day": not time_known,
        "url": "https://www.paobc.gr/en/schedule/",
    }


def _strip_accents(value: str) -> str:
    return "".join(
        char for char in unicodedata.normalize("NFD", value)
        if not unicodedata.combining(char)
    )


# The English site renders domestic fixtures with Greek month names
# ("Σαββατο, 26 Σεπ 2026"), so both languages have to be understood.
# Longest keys are matched first: ΙΟΥΝ/ΙΟΥΛ need four characters to separate,
# and ΜΑΡ (March) must not swallow ΜΑΙ (May).
GREEK_MONTHS = {
    "ΙΑΝ": 1, "ΦΕΒ": 2, "ΜΑΡ": 3, "ΑΠΡ": 4, "ΜΑΙ": 5, "ΜΑΗ": 5,
    "ΙΟΥΝ": 6, "ΙΟΥΛ": 7, "ΑΥΓ": 8, "ΣΕΠ": 9, "ΟΚΤ": 10, "ΝΟΕ": 11, "ΔΕΚ": 12,
}


def _month_number(token: str) -> int | None:
    for fmt in ("%b", "%B"):
        try:
            return datetime.strptime(token, fmt).month
        except ValueError:
            pass
    normalised = _strip_accents(token).upper()
    for name in sorted(GREEK_MONTHS, key=len, reverse=True):
        if normalised.startswith(name):
            return GREEK_MONTHS[name]
    return None


def _parse_datetime(date_text: str, time_text: str) -> datetime | None:
    """'Thursday, 24 Sep 2026' or 'Σαββατο, 26 Σεπ 2026' + '21:00' -> aware UTC."""
    cleaned = date_text.split(",", 1)[-1].strip()
    parts = re.match(r"(\d{1,2})\s+(\S+)\s+(\d{4})", cleaned)
    if not parts:
        return None

    month = _month_number(parts.group(2))
    if month is None:
        return None

    hour, minute = 0, 0
    clock = re.match(r"(\d{1,2})[:.](\d{2})", time_text)
    if clock:
        hour, minute = int(clock.group(1)), int(clock.group(2))

    local = datetime(
        int(parts.group(3)), month, int(parts.group(1)),
        hour, minute, tzinfo=ATHENS,
    )
    return local.astimezone(timezone.utc)


def _parse_scores(card: str) -> tuple[int | None, int | None]:
    """Finished games show a score block. Absent for fixtures, so this is best-effort."""
    block = SCORE_RE.search(card)
    if not block:
        return None, None
    numbers = re.findall(r"\d{1,3}", _text(block.group(1)))
    if len(numbers) < 2:
        return None, None
    return int(numbers[0]), int(numbers[1])
