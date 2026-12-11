"""Config flow for Palmetto: email -> emailed one-time code -> done."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import SOURCE_REAUTH, ConfigFlow, ConfigFlowResult
from homeassistant.const import CONF_EMAIL
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import PalmettoAuthError, PalmettoClient, PalmettoError
from .const import CONF_PROPERTY_ID, CONF_REFRESH_TOKEN, CONF_USER_ID, DOMAIN

_LOGGER = logging.getLogger(__name__)

CONF_CODE = "code"


class PalmettoConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Palmetto."""

    VERSION = 1

    def __init__(self) -> None:
        self._email: str | None = None
        self._client: PalmettoClient | None = None

    def _get_client(self) -> PalmettoClient:
        if self._client is None:
            self._client = PalmettoClient(async_get_clientsession(self.hass))
        return self._client

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for the account email and send the code."""
        errors: dict[str, str] = {}
        if user_input is not None:
            self._email = user_input[CONF_EMAIL].strip().lower()
            try:
                await self._get_client().send_code(self._email)
            except PalmettoAuthError:
                errors["base"] = "unknown_account"
            except PalmettoError:
                errors["base"] = "cannot_connect"
            else:
                return await self.async_step_code()

        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {vol.Required(CONF_EMAIL, default=self._email or ""): str}
            ),
            errors=errors,
        )

    async def async_step_code(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for the emailed one-time code."""
        errors: dict[str, str] = {}
        if user_input is not None:
            client = self._get_client()
            try:
                await client.login_with_code(self._email, user_input[CONF_CODE])
                user = await client.get_user()
            except PalmettoAuthError:
                errors["base"] = "invalid_code"
            except PalmettoError:
                errors["base"] = "cannot_connect"
            else:
                property_ids = user.get("propertyIds") or [
                    p.get("id") for p in user.get("properties") or []
                ]
                if not property_ids:
                    return self.async_abort(reason="no_property")
                data = {
                    CONF_EMAIL: self._email,
                    CONF_REFRESH_TOKEN: client.refresh_token,
                    CONF_PROPERTY_ID: property_ids[0],
                    CONF_USER_ID: user.get("_id"),
                }
                await self.async_set_unique_id(property_ids[0])
                if self.source == SOURCE_REAUTH:
                    self._abort_if_unique_id_mismatch(reason="wrong_account")
                    return self.async_update_reload_and_abort(
                        self._get_reauth_entry(), data=data
                    )
                self._abort_if_unique_id_configured()
                return self.async_create_entry(title=f"Palmetto ({self._email})", data=data)

        return self.async_show_form(
            step_id="code",
            data_schema=vol.Schema({vol.Required(CONF_CODE): str}),
            description_placeholders={"email": self._email or ""},
            errors=errors,
        )

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> ConfigFlowResult:
        """Refresh token stopped working: send a new code."""
        self._email = entry_data.get(CONF_EMAIL)
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if user_input is None:
            return self.async_show_form(
                step_id="reauth_confirm",
                description_placeholders={"email": self._email or ""},
            )
        return await self.async_step_user({CONF_EMAIL: self._email})
