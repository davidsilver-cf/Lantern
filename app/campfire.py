"""Thin Campfire API client: bearer auth from the token store, one retry on 401, backoff on 429."""

from __future__ import annotations

import time
from typing import Any, Callable

import httpx

from .config import CAMPFIRE_API_BASE

MAX_429_RETRIES = 5


class CampfireClient:
    def __init__(
        self,
        http: httpx.Client,
        token_provider: Callable[[bool], str],
        *,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        # token_provider(force_refresh) -> access token
        self._http = http
        self._token = token_provider
        self._sleep = sleep

    def request(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        url = f"{CAMPFIRE_API_BASE}{path}"
        extra_headers = kwargs.pop("headers", None) or {}
        force = False
        for attempt in range(MAX_429_RETRIES + 1):
            headers = {**extra_headers, "Authorization": f"Bearer {self._token(force)}"}
            resp = self._http.request(method, url, headers=headers, **kwargs)
            if resp.status_code == 401 and not force:
                force = True  # token may have been revoked or rotated elsewhere; refresh once
                continue
            if resp.status_code == 429 and attempt < MAX_429_RETRIES:
                self._sleep(float(resp.headers.get("Retry-After", "1")))
                continue
            return resp
        return resp

    def get(self, path: str, **kwargs: Any) -> httpx.Response:
        return self.request("GET", path, **kwargs)

    def post(self, path: str, **kwargs: Any) -> httpx.Response:
        return self.request("POST", path, **kwargs)

    def patch(self, path: str, **kwargs: Any) -> httpx.Response:
        return self.request("PATCH", path, **kwargs)
