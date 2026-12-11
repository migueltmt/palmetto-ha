"""Small async client for the Palmetto Home API (home.palmetto.com).

The API is the one used by Palmetto's own web/mobile app. It is not
documented and may change without notice.

Login flow:
  1. POST /v1/login/otp      {identifier, destination: "email"}  -> code is emailed
  2. POST /v1/login          {otpIdentifier, otp, otpSource}     -> {token, refreshToken}
  3. POST /v1/login/refresh  {refreshToken}                      -> {token}
The access token is a JWT valid for ~7 days; the refresh token is long-lived,
so the emailed code is only needed once.
"""

from __future__ import annotations

import base64
import json
import logging
import time
from datetime import date, datetime
from typing import Any

import aiohttp

from .const import BASE_URL

_LOGGER = logging.getLogger(__name__)

USER_AGENT = "HomeAssistant-Palmetto/0.1"


class PalmettoError(Exception):
    """Generic API error."""


class PalmettoAuthError(PalmettoError):
    """Authentication failed (bad code or refresh token no longer valid)."""


def _jwt_exp(token: str) -> float:
    """Return the exp claim of a JWT (0 if it can't be read)."""
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        return float(json.loads(base64.urlsafe_b64decode(payload))["exp"])
    except (IndexError, KeyError, ValueError):
        return 0.0


class PalmettoClient:
    """Client for the Palmetto Home API."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        refresh_token: str | None = None,
    ) -> None:
        self._session = session
        self.refresh_token = refresh_token
        self._token: str | None = None
        self._token_exp = 0.0

    # ---------- low level ----------

    async def _request(
        self,
        method: str,
        path: str,
        *,
        json_body: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
        auth: bool = True,
        _retry: bool = True,
    ) -> Any:
        headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
        if auth:
            await self._ensure_token()
            headers["Authorization"] = f"Bearer {self._token}"
        try:
            async with self._session.request(
                method,
                f"{BASE_URL}{path}",
                json=json_body,
                params=params,
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=30),
            ) as resp:
                if resp.status == 401 and auth and _retry:
                    # Token rejected early: force a refresh and try once more.
                    self._token = None
                    return await self._request(
                        method, path, json_body=json_body, params=params, _retry=False
                    )
                if resp.status in (401, 403):
                    raise PalmettoAuthError(f"{path}: HTTP {resp.status}")
                if resp.status >= 400:
                    text = await resp.text()
                    if not auth and resp.status in (400, 404, 422):
                        raise PalmettoAuthError(f"{path}: HTTP {resp.status} {text[:200]}")
                    raise PalmettoError(f"{path}: HTTP {resp.status} {text[:200]}")
                if resp.content_type == "application/json":
                    return await resp.json()
                return await resp.text()
        except (aiohttp.ClientError, TimeoutError) as err:
            raise PalmettoError(f"{path}: {err}") from err

    async def _ensure_token(self) -> None:
        # Refresh when missing or within 1 hour of expiring.
        if self._token and self._token_exp - time.time() > 3600:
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

    async def get_live_power(self, property_id: str) -> dict[str, Any]:
        return await self._request(
            "GET", f"/v1/properties/{property_id}/current-system-energy"
        )

    async def get_energy_totals(
        self, start: date, end: date, latest: bool = False
    ) -> dict[str, float]:
        """Energy totals (kWh) between two local dates, inclusive."""
        params = {
            "startDate": f"{start.isoformat()}T00:00",
            "endDate": f"{end.isoformat()}T23:59:59.999999999",
        }
        if latest:
            params["fetchLatestData"] = "true"
        data = await self._request("GET", "/v1/energy/total", params=params)
        return {
            item["type"]: float(item.get("total") or 0)
            for item in (data or [])
            if isinstance(item, dict) and "type" in item
        }

    async def get_alerts(self, property_id: str) -> dict[str, Any]:
        return await self._request("GET", f"/v2/properties/{property_id}/alerts")

    async def get_weekly_budget(self, property_id: str) -> dict[str, Any] | None:
        try:
            return await self._request(
                "GET",
                f"/v2/properties/{property_id}/weekly-energy-budgets/current-week",
                params={"today": datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%S.000Z")},
            )
        except PalmettoAuthError:
            raise
        except PalmettoError as err:
            _LOGGER.debug("Weekly budget unavailable: %s", err)
            return None
