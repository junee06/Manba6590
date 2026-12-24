"""Bounded retries for read-only public requests."""
import http.client
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from urllib.error import HTTPError, URLError
from urllib.request import urlopen

RETRYABLE = {408, 425, 429, 500, 502, 503, 504, 520, 521, 522, 523, 524}
MAX_RETRY_WAIT = 60
TEMPORARY_FAILURE = 75
NETWORK_ERRORS = (URLError, TimeoutError, ConnectionError, http.client.IncompleteRead)


def stage_exit_code(error):
    if isinstance(error, HTTPError):
        return TEMPORARY_FAILURE if error.code in RETRYABLE and error.code != 429 else 1
    return TEMPORARY_FAILURE if isinstance(error, NETWORK_ERRORS) else 1


def retry_delay(error, attempt):
    retry_after = error.headers.get("Retry-After") if isinstance(error, HTTPError) and error.headers else None
    if retry_after:
        try:
            return max(0, float(retry_after))
        except ValueError:
            try:
                date = parsedate_to_datetime(retry_after)
                if date.tzinfo is None:
                    date = date.replace(tzinfo=timezone.utc)
                return max(0, (date - datetime.now(timezone.utc)).total_seconds())
            except (ValueError, TypeError, OverflowError):
                pass
    return 5 * 2 ** attempt


def download(request, timeout=25, attempts=3, before_attempt=None, on_retry=None):
    """Return bytes, headers and URL, retrying only transient read failures."""
    for attempt in range(attempts):
        if before_attempt:
            before_attempt()
        try:
            with urlopen(request, timeout=timeout) as response:
                if response.headers.get("Cf-Mitigated") == "challenge":
                    raise RuntimeError(f"Cloudflare challenge at {request.full_url}")
                return response.read(), response.headers, response.url
        except HTTPError as error:
            if error.code not in RETRYABLE or attempt + 1 >= attempts:
                raise
            delay = retry_delay(error, attempt)
            if delay > MAX_RETRY_WAIT:
                # Let the caller preserve its checkpoint and resume in a later run.
                raise
            reason = f"HTTP {error.code}"
            error.close()
        except NETWORK_ERRORS as error:
            if attempt + 1 >= attempts:
                raise
            delay = retry_delay(error, attempt)
            reason = type(error).__name__
        print(f"Retrying {request.full_url} after {reason} in {delay:.0f}s", flush=True)
        if on_retry:
            on_retry(delay)
        time.sleep(delay)
