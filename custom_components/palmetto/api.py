"""Small async client for the Palmetto Home API (home.palmetto.com).

The API is the one used by Palmetto's own web/mobile app. It is not
documented and may change without notice.

Login flow:
  1. POST /v1/login/otp      {identifier, destination: "email"}  -> code is emailed
  2. POST /v1/login          {otpIdentifier, otp, otpSource}     -> {token, refreshToken}
  3. POST /v1/login/refresh  {refreshToken}                      -> {token}
The access token is a JWT valid for ~7 days; the refresh token is long-lived,
so the emailed code is only needed once.

To stay well clear of rate limits, the client:
  * makes one request at a time, with a short pause between them,
  * only refreshes the access token when it has less than a day left,
  * surfaces HTTP 429 / 5xx as PalmettoRateLimitError so the coordinator
    can back off (honouring Retry-After).
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import time
from datetime import UTC, date, datetime
from typing import Any

import aiohttp

from .const import BASE_URL, REQUEST_SPACING_SECONDS

_LOGGER = logging.getLogger(__name__)

USER_AGENT = "HomeAssistant-Palmetto/0.3 (+https://github.com/migueltmt/palmetto-ha)"
TOKEN_MIN_LIFETIME = 24 * 3600  # refresh when less than a day is left


class PalmettoError(Exception):
    """Generic API error."""


class PalmettoAuthError(PalmettoError):
    """Authentication failed (bad code or refresh token no longer valid)."""


class PalmettoRateLimitError(PalmettoError):
    """Palmetto asked us to slow down (429) or is having trouble (5xx)."""

    def __init__(self, message: str, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


def _jwt_exp(token: str) -> float:
    """Return the exp claim of a JWT (0 if it can't be read)."""
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        return float(json.loads(base64.urlsafe_b64decode(payload))["exp"])
    except (IndexError, KeyError, ValueError):
        return 0.0


def _retry_after(value: str | None) -> float | None:
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        return None


class PalmettoClient:
    """Client for the Palmetto Home API."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        refresh_token: str | None = None,
        spacing: float = REQUEST_SPACING_SECONDS,
    ) -> None:
        self._session = session
        self.refresh_token = refresh_token
        self._token: str | None = None
        self._token_exp = 0.0
        self._lock = asyncio.Lock()
        self._spacing = spacing
        self._last_request = 0.0
        self.request_count = 0

    # ---------- low level ----------

    async def _request(
        self,
        method: str,
        path: str,
        *,
        json_body: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
        auth: bool = True,
        timeout: float = 30,
        _retry: bool = True,
    ) -> Any:
        if auth:
            await self._ensure_token()
        async with self._lock:
            wait = self._spacing - (time.monotonic() - self._last_request)
            if wait > 0:
                await asyncio.sleep(wait)
            headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
            if auth:
                headers["Authorization"] = f"Bearer {self._token}"
            try:
                async with self._session.request(
                    method,
                    f"{BASE_URL}{path}",
                    json=json_body,
                    params=params,
                    headers=headers,
                    timeout=aiohttp.ClientTimeout(total=timeout),
                ) as resp:
                    self._last_request = time.monotonic()
                    self.request_count += 1
                    status = resp.status
                    if status == 429 or status >= 500:
                        raise PalmettoRateLimitError(
                            f"{path}: HTTP {status}",
                            _retry_after(resp.headers.get("Retry-After")),
                        )
                    if status == 401 and auth and _retry:
                        needs_retry = True
                    else:
                        needs_retry = False
                        if status in (401, 403):
                            raise PalmettoAuthError(f"{path}: HTTP {status}")
                        if status >= 400:
                            text = await resp.text()
                            if not auth and status in (400, 404, 422):
                                raise PalmettoAuthError(f"{path}: HTTP {status} {text[:200]}")
                            raise PalmettoError(f"{path}: HTTP {status} {text[:200]}")
                        if resp.content_type == "application/json":
                            return await resp.json()
                        return await resp.text()
            except (aiohttp.ClientError, TimeoutError) as err:
                self._last_request = time.monotonic()
                raise PalmettoError(f"{path}: {err}") from err
        if needs_retry:
            # Token rejected early: refresh once and try again.
            self._token = None
            return await self._request(
                method, path, json_body=json_body, params=params, timeout=timeout, _retry=False
            )
        return None  # pragma: no cover

    async def _ensure_token(self) -> None:
        if self._token and self._token_exp - time.time() > TOKEN_MIN_LIFETIME:
            return
        if not self.refresh_token:
            raise PalmettoAuthError("No refresh token")
        data = await self._request(
            "POST",
            "/v1/login/refresh",
            json_body={"refreshToken": self.refresh_token},
            auth=False,
        )
        token = (data or {}).get("token")
        if not token:
            raise PalmettoAuthError("Refresh returned no token")
        self._token = token
        self._token_exp = _jwt_exp(token)
        # The app keeps the same refresh token, but accept a new one if sent.
        if new_rt := data.get("refreshToken"):
            self.refresh_token = new_rt

    # ---------- login ----------

    async def send_code(self, email: str) -> None:
        """Ask Palmetto to email a one-time login code."""
        await self._request(
            "POST",
            "/v1/login/otp",
            json_body={"identifier": email, "destination": "email"},
            auth=False,
        )

    async def login_with_code(self, email: str, code: str) -> None:
        """Exchange the emailed code for tokens."""
        data = await self._request(
            "POST",
            "/v1/login",
            json_body={"otpIdentifier": email, "otp": code.strip(), "otpSource": "email"},
            auth=False,
        )
        token = (data or {}).get("token")
        refresh = (data or {}).get("refreshToken")
        if not token or not refresh:
            raise PalmettoAuthError("Login returned no tokens")
        self._token = token
        self._token_exp = _jwt_exp(token)
        self.refresh_token = refresh

    # ---------- data ----------

    async def get_user(self) -> dict[str, Any]:
        return await self._request("GET", "/v3/users")

    async def get_projects(self) -> list[dict[str, Any]]:
        return await self._request("GET", "/v2/projects") or []

    async def get_live_power(self, property_id: str) -> dict[str, Any]:
        return await self._request(
            "GET", f"/v1/properties/{property_id}/current-system-energy"
        )

    async def get_energy_totals(
        self, start: date, end: date, latest: bool = False, timeout: float = 30
    ) -> dict[str, float]:
        """Energy totals (kWh) between two local dates, inclusive."""
        params = {
            "startDate": f"{start.isoformat()}T00:00",
            "endDate": f"{end.isoformat()}T23:59:59.999999999",
        }
        if latest:
            params["fetchLatestData"] = "true"
        data = await self._request("GET", "/v1/energy/total", params=params, timeout=timeout)
        return {
            item["type"]: float(item.get("total") or 0)
            for item in (data or [])
            if isinstance(item, dict) and "type" in item
        }

    async def get_energy_series(
        self, period: str, day: date, resolution: str = "hour", timeout: float = 45
    ) -> list[dict[str, Any]]:
        """Energy series used by the portal's charts.

        GET /v1/energy/{day|week|month}/{YYYY-MM-DD}?resolution=hour returns
        {"energy": [{"type": "production", "interval": "hour",
                     "values": [{"date": "...", "value": 0.12}, ...]}, ...]}
        """
        data = await self._request(
            "GET",
            f"/v1/energy/{period}/{day.isoformat()}",
            params={
                "resolution": resolution,
                # Without an explicit list Palmetto leaves gridExport out.
                "types": "production,consumption,gridConsumption,gridExport",
            },
            timeout=timeout,
        )
        if isinstance(data, dict):
            data = data.get("energy")
        return [item for item in (data or []) if isinstance(item, dict) and "type" in item]

    async def get_alerts(self, property_id: str) -> dict[str, Any]:
        return await self._request("GET", f"/v2/properties/{property_id}/alerts")

    async def get_weekly_budget(self, property_id: str) -> dict[str, Any] | None:
        try:
            return await self._request(
                "GET",
                f"/v2/properties/{property_id}/weekly-energy-budgets/current-week",
                params={"today": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.000Z")},
            )
        except (PalmettoAuthError, PalmettoRateLimitError):
            raise
        except PalmettoError as err:
            _LOGGER.debug("Weekly budget unavailable: %s", err)
            return None
