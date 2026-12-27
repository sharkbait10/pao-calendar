"""
Shared HTTP fetch with retries for the fixture sources.

Why this exists: on 2026-12-25 a single read timeout on esake.gr turned the run
red and published a degraded calendar, even though the site was healthy before
and after. A timeout is not a broken source - it is a blip on the runner or in
transit - so one should not be reported the same way as a site that has changed
its markup or started refusing us.

What is retried, and what is not:
  * Retried: connection and read timeouts, DNS and reset errors, and the HTTP
    statuses that mean "ask again later" (408, 425, 429, 500, 502, 503, 504).
  * Not retried: every other HTTP status. A 403 bot challenge and a 404 are
    deterministic - repeating them just wastes a minute and still fails. The
    HTTPError is re-raised untouched so the caller can read its body, which is
    how paobc.py recognises the challenge page.

Retrying is deliberately cheap and bounded: 3 attempts, ~7 seconds of waiting in
the worst case, well inside the job's 20-minute cap.
"""

from __future__ import annotations

import time
import urllib.error
import urllib.request

# Statuses worth asking again about; everything else is a decision, not a blip.
RETRY_STATUSES = frozenset({408, 425, 429, 500, 502, 503, 504})
BACKOFF_SECONDS = (2.0, 5.0)
ATTEMPTS = 3
TIMEOUT_S = 30.0


def read_url(
    url: str,
    user_agent: str,
    timeout: float = TIMEOUT_S,
    attempts: int = ATTEMPTS,
) -> str:
    """
    Fetch `url` and return the decoded body, retrying transient failures.

    Raises the last urllib error if every attempt fails, so callers keep the
    exact exception types they already handle.
    """
    last_error: BaseException | None = None

    for attempt in range(attempts):
        request = urllib.request.Request(url, headers={"User-Agent": user_agent})
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return response.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as error:
            if error.code not in RETRY_STATUSES:
                raise          # deterministic: let the caller inspect it
            last_error = error
        except (TimeoutError, urllib.error.URLError, OSError) as error:
            # URLError and TimeoutError are both OSError subclasses; this covers
            # connect/read timeouts, DNS failures and connection resets alike.
            last_error = error

        if attempt < attempts - 1:
            time.sleep(BACKOFF_SECONDS[min(attempt, len(BACKOFF_SECONDS) - 1)])

    assert last_error is not None
    raise last_error
