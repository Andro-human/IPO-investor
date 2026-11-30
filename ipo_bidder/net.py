"""Shared HTTP session with retries for flaky home DNS / network.

- Connection failures (DNS lookup failed, connection refused/reset before sending) are retried for
  EVERY method, including order placement: the request never reached the server, so it can't duplicate.
- Read failures (request sent, no/garbled response) are retried only for idempotent methods (GET, DELETE…),
  never for POST, because a bid or sell order may already have been placed.
- HTTP error statuses are not retried; callers see them as usual.
Waits between attempts: 5, 10, 20, 40 s (about 75 s total).
"""
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

_retry = Retry(total=None, connect=4, read=2, status=0, other=0, redirect=5, backoff_factor=5,
               raise_on_status=False)
session = requests.Session()
_adapter = HTTPAdapter(max_retries=_retry)
session.mount("https://", _adapter)
session.mount("http://", _adapter)


def redact(text: str, *secrets: str) -> str:
    for s in secrets:
        if s:
            text = text.replace(s, "<redacted>")
    return text
