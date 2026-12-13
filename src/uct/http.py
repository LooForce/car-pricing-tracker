"""A polite HTTP client: one request at a time per host, robots.txt respected, stop on a block."""
from __future__ import annotations

import logging
import random
import time
from urllib.parse import urlsplit
from urllib.robotparser import RobotFileParser

import httpx

log = logging.getLogger(__name__)

BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
}


class Blocked(RuntimeError):
    """The site refused us (403, 429 after backoff, or a challenge page). Stop that source."""


class Disallowed(RuntimeError):
    """robots.txt disallows the path. The source must not fetch it."""


class PoliteClient:
    def __init__(self, throttle_s: float = 4.0, headers: dict | None = None):
        self.throttle_s = throttle_s
        self.client = httpx.Client(
            http2=True, headers={**BROWSER_HEADERS, **(headers or {})},
            timeout=30, follow_redirects=True,
        )
        self._last: dict[str, float] = {}
        self._robots: dict[str, RobotFileParser] = {}

    def close(self) -> None:
        self.client.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def _wait(self, host: str) -> None:
        last = self._last.get(host, 0.0)
        gap = self.throttle_s + random.uniform(0, self.throttle_s / 2)
        delay = last + gap - time.monotonic()
        if delay > 0:
            time.sleep(delay)
        self._last[host] = time.monotonic()

    def allowed(self, url: str) -> bool:
        parts = urlsplit(url)
        base = f"{parts.scheme}://{parts.netloc}"
        rp = self._robots.get(base)
        if rp is None:
            rp = RobotFileParser()
            try:
                r = self.client.get(base + "/robots.txt")
                rp.parse(r.text.splitlines() if r.status_code == 200 else [])
            except httpx.HTTPError:
                rp.parse([])
            self._robots[base] = rp
        return rp.can_fetch("*", url)

    def request(self, method: str, url: str, check_robots: bool = True, **kw) -> httpx.Response:
        if check_robots and not self.allowed(url):
            raise Disallowed(url)
        host = urlsplit(url).netloc
        for attempt in range(3):
            self._wait(host)
            resp = self.client.request(method, url, **kw)
            if resp.status_code == 429:
                wait = float(resp.headers.get("Retry-After") or 30 * (attempt + 1))
                log.warning("429 from %s, backing off %.0fs", host, wait)
                time.sleep(min(wait, 120))
                continue
            if resp.status_code in (401, 403):
                raise Blocked(f"{resp.status_code} from {host}")
            if resp.status_code >= 500:
                time.sleep(5 * (attempt + 1))
                continue
            return resp
        raise Blocked(f"gave up on {host} after retries")

    def get(self, url: str, **kw) -> httpx.Response:
        return self.request("GET", url, **kw)

    def post(self, url: str, **kw) -> httpx.Response:
        return self.request("POST", url, **kw)
