"""Shared HTTP session with retries for flaky home DNS / network.

- Connection failures (DNS lookup failed, connection refused/reset before sending) are retried for
  EVERY method, including order placement: the request never reached the server, so it can't duplicate.
- Read failures (request sent, no/garbled response) are retried only for idempotent methods (GET, DELETE…),
  never for POST, because a bid or sell order may already have been placed.
- HTTP error statuses are not retried; callers see them as usual.
Waits between attempts on the shared session: 5, 10, 20, 40 s (about 75 s total).
"""
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry


def new_session(connect: int = 4, read: int = 2, backoff: float = 5) -> requests.Session:
    s = requests.Session()
    adapter = HTTPAdapter(max_retries=Retry(total=None, connect=connect, read=read, status=0, other=0, redirect=5,
                                            backoff_factor=backoff, raise_on_status=False))
    s.mount("https://", adapter)
    s.mount("http://", adapter)
    return s


session = new_session()


def redact(text: str, *secrets: str) -> str:
    for s in secrets:
        if s:
            text = text.replace(s, "<redacted>")
    return text
