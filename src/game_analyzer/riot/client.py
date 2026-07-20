"""Riot API client.

Covers just the endpoints the pipeline needs: resolve a Riot ID to a puuid,
list recent match ids, and fetch a match + its timeline.

Rate limiting here is a deliberately simple token-bucket good enough for a solo
dev key (20 req/s, 100 req/2min). For anything heavier, respect the
`Retry-After` header on 429 and consider per-method limits.
"""
from __future__ import annotations

import threading
import time
from urllib.parse import quote

import httpx

# account-v1 and match-v5 are routed by continental region (americas/europe/asia),
# NOT by platform (na1/euw1/...). Getting this wrong is the classic first-day bug.
_REGION_HOST = "https://{region}.api.riotgames.com"


# Riot's app rate limits for this personal key. Slightly under the hard caps
# (20/1s, 100/120s) to avoid tripping 429s on window edges.
APP_RATE_LIMITS = [(18, 1.0), (95, 120.0)]


class RateLimiter:
    """Sliding-window limiter enforcing several (rate, per_seconds) limits at once.

    Riot applies multiple simultaneous limits; a call is only allowed when it
    fits under *every* window. We sleep until the most-constraining one frees up.
    """

    def __init__(self, limits: list[tuple[int, float]] = APP_RATE_LIMITS) -> None:
        self._limits = limits
        self._lock = threading.Lock()
        self._calls: list[float] = []  # monotonic timestamps of recent calls

    def acquire(self) -> None:
        with self._lock:
            while True:
                now = time.monotonic()
                longest = max(per for _, per in self._limits)
                self._calls = [t for t in self._calls if now - t < longest]
                wait = 0.0
                for rate, per in self._limits:
                    in_window = [t for t in self._calls if now - t < per]
                    if len(in_window) >= rate:
                        # sleep until the oldest call in this window ages out
                        wait = max(wait, per - (now - in_window[0]))
                if wait <= 0:
                    self._calls.append(now)
                    return
                time.sleep(wait)


class RiotClient:
    def __init__(self, api_key: str, region: str, *, timeout: float = 15.0) -> None:
        self._region = region
        self._http = httpx.Client(
            headers={"X-Riot-Token": api_key}, timeout=timeout
        )
        self._limiter = RateLimiter()

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> "RiotClient":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _get(self, path: str, **params: object) -> dict:
        url = _REGION_HOST.format(region=self._region) + path
        for attempt in range(5):
            self._limiter.acquire()
            resp = self._http.get(url, params=params)
            if resp.status_code == 429:
                retry_after = float(resp.headers.get("Retry-After", "2"))
                time.sleep(retry_after)
                continue
            resp.raise_for_status()
            return resp.json()
        raise RuntimeError(f"rate-limited after retries: {path}")

    # --- endpoints ---------------------------------------------------------

    def account_by_riot_id(self, game_name: str, tag_line: str) -> dict:
        """Riot ID (gameName#tagLine) -> account incl. puuid.

        Names can contain spaces / non-ASCII, so each path segment is URL-encoded.
        """
        g = quote(game_name, safe="")
        t = quote(tag_line, safe="")
        return self._get(f"/riot/account/v1/accounts/by-riot-id/{g}/{t}")

    def match_ids(self, puuid: str, *, start: int = 0, count: int = 20,
                  queue: int | None = None) -> list[str]:
        params: dict[str, object] = {"start": start, "count": count}
        if queue is not None:
            params["queue"] = queue
        return self._get(
            f"/lol/match/v5/matches/by-puuid/{puuid}/ids", **params
        )  # type: ignore[return-value]

    def match(self, match_id: str) -> dict:
        return self._get(f"/lol/match/v5/matches/{match_id}")

    def timeline(self, match_id: str) -> dict:
        return self._get(f"/lol/match/v5/matches/{match_id}/timeline")
