"""Shared HTTP utilities with retries, backoff, and explicit timeouts."""

from __future__ import annotations

import logging
import time
from typing import Any

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

logger = logging.getLogger(__name__)

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
}


def build_session(total_retries: int = 3, backoff_factor: float = 0.6) -> requests.Session:
    """Create a requests Session configured with retry policy for transient errors."""
    session = requests.Session()
    session.headers.update(DEFAULT_HEADERS)
    retry = Retry(
        total=total_retries,
        read=total_retries,
        connect=total_retries,
        backoff_factor=backoff_factor,
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=frozenset(["GET"]),
        raise_on_status=False,
    )
    adapter = HTTPAdapter(max_retries=retry)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    return session


def get_json(
    session: requests.Session,
    url: str,
    params: dict[str, Any] | None = None,
    timeout: float = 12.0,
    pause_on_429: float = 1.5,
) -> Any:
    """Fetch JSON from URL with clean error context."""
    resp = session.get(url, params=params, timeout=timeout)
    if resp.status_code == 429:
        time.sleep(pause_on_429)
        resp = session.get(url, params=params, timeout=timeout)
    resp.raise_for_status()
    return resp.json()
