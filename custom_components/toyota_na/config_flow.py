import logging

import aiohttp
import voluptuous as vol
from homeassistant import config_entries
from homeassistant.core import callback
from homeassistant.helpers.selector import TextSelector, TextSelectorConfig, TextSelectorType

from .auth import OtpSessionError, PasswordHistoryError, SsoAccountError
from .client import ToyotaOneClient
from .const import CONF_WINDOW_TELEMETRY, DOMAIN, REFRESH_STATUS_INTERVAL
from .exceptions import AuthError
from .wake_policy import (
    CONF_WAKE_INTERVAL,
    WAKE_INTERVAL_OPTIONS,
    automatic_wake_interval,
)

_LOGGER = logging.getLogger(__name__)


class ToyotaNAConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Config flow for Toyota (North America) connected services"""

    @staticmethod
    @callback
    def async_get_options_flow(config_entry):
        """Create the vehicle wake options flow."""
        return ToyotaNAOptionsFlow()

    async def async_step_user(self, user_input=None):
        return await self._async_user_step(user_input, {})

    async def _async_user_step(self, user_input, errors):
        if user_input is not None:
            try:
                self.client = ToyotaOneClient()
                self.user_info = user_input
                authorization = await self.client.auth.authorize(
                    user_input["username"], user_input["password"]
                )
                if isinstance(authorization, dict):
                    return await self.async_step_otp()
                data = await self.async_get_entry_data(self.client, authorization)
                return await self.async_create_or_update_entry(data)
            except PasswordHistoryError:
                errors["base"] = "password_history_failure"
                _LOGGER.error("Toyota password recovery is required")
            except SsoAccountError:
                errors["base"] = "sso_account"
                _LOGGER.error("Toyota account requires identity provider sign-in")
            except AuthError as err:
                errors["base"] = "not_logged_in"
                _LOGGER.error("Not logged in with username and password: %s", err)
            except (aiohttp.ClientError, TimeoutError) as err:
                errors["base"] = "cannot_connect"
                _LOGGER.error(
                    "Toyota sign-in service is unavailable: %s", str(err) or type(err).__name__
                )
            except Exception:
                errors["base"] = "unknown"
                _LOGGER.exception("Unknown error with username and password")
        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {
                    vol.Required("username"): str,
                    vol.Required("password"): TextSelector(
                        TextSelectorConfig(type=TextSelectorType.PASSWORD)
                    ),
                }
            ),
            errors=errors,
        )

    async def async_step_otp(self, user_input=None):
        errors = {}
        if user_input is not None and user_input.get("start_over"):
            return await self.async_step_user()
        code = user_input.get("code", "").strip() if user_input is not None else ""
        if code:
            try:
                authorization = await self.client.auth.authorize(
                    self.user_info["username"],
                    self.user_info["password"],
                    code,
                )
                data = await self.async_get_entry_data(self.client, authorization)
                return await self.async_create_or_update_entry(data)
            except PasswordHistoryError:
                _LOGGER.error("Toyota password recovery is required")
                return await self._async_user_step(None, {"base": "password_history_failure"})
            except SsoAccountError:
                _LOGGER.error("Toyota account requires identity provider sign-in")
                return await self._async_user_step(None, {"base": "sso_account"})
            except OtpSessionError as err:
                _LOGGER.error(
                    "Toyota one-time password session expired or cannot be retried: %s", err
                )
                return await self._async_user_step(None, {"base": "otp_expired"})
            except AuthError as err:
                if self.client.auth.otp_callbacks is None:
                    # The code's challenge is gone, so the code cannot be sent again.
                    _LOGGER.error("Not logged in after the verification code was sent: %s", err)
                    return await self._async_user_step(None, {"base": "not_logged_in"})
                errors["base"] = "otp_not_logged_in"
                _LOGGER.error("Not logged in with one time password: %s", err)
            except (aiohttp.ClientError, TimeoutError) as err:
                _LOGGER.error(
                    "Toyota sign-in service is unavailable: %s", str(err) or type(err).__name__
                )
                if self.client.auth.otp_callbacks is None:
                    return await self._async_user_step(None, {"base": "cannot_connect"})
                errors["base"] = "cannot_connect"
            except Exception:
                if self.client.auth.otp_callbacks is None:
                    _LOGGER.exception("Unknown error after the verification code was sent")
                    return await self._async_user_step(None, {"base": "unknown"})
                errors["base"] = "unknown"
                _LOGGER.exception("Unknown error with one time password")
        elif user_input is not None:
            errors["code"] = "code_required"
        return self.async_show_form(
            step_id="otp",
            data_schema=vol.Schema(
                {vol.Optional("code"): str, vol.Optional("start_over", default=False): bool}
            ),
            errors=errors,
        )

    async def async_get_entry_data(self, client, authorization_code):
        await client.auth.request_tokens(authorization_code)
        id_info = await client.auth.get_id_info()
        return {
            "tokens": client.auth.get_tokens(),
            "email": id_info["email"],
            "username": self.user_info["username"],
        }

    async def async_create_or_update_entry(self, data):
        entry: config_entries.ConfigEntry | None
        guid = data["tokens"].get("guid")
        if self.source == config_entries.SOURCE_REAUTH:
            entry = self._get_reauth_entry()
            saved_guid = entry.data.get("tokens", {}).get("guid")
            same_account = (
                guid == saved_guid
                if saved_guid
                else entry.data["email"].casefold() == data["email"].casefold()
            )
            if not same_account:
                return await self._async_user_step(None, {"base": "reauth_wrong_account"})
        else:
            entries = self._async_current_entries()
            entry = next(
                (
                    item
                    for item in entries
                    if guid and item.data.get("tokens", {}).get("guid") == guid
                ),
                None,
            )
            if entry is None:
                # Entries saved before the GUID was available can still match by email.
                entry = next(
                    (
                        item
                        for item in entries
                        if not item.data.get("tokens", {}).get("guid")
                        and item.data.get("email", "").casefold() == data["email"].casefold()
                    ),
                    None,
                )
            if entry is None:
                entry = await self.async_set_unique_id(f"{DOMAIN}:{guid or data['email']}")
            if entry is None:
                return self.async_create_entry(title=data["email"], data=data)
        entry_data = {**entry.data, **data}
        entry_data.pop("password", None)
        return self.async_update_reload_and_abort(
            entry, data=entry_data, reason="reauth_successful"
        )

    async def async_step_reauth(self, data):
        return await self.async_step_user()


class ToyotaNAOptionsFlow(config_entries.OptionsFlowWithReload):
    """Configure vehicle status updates."""

    async def async_step_init(self, user_input=None):
        """Manage vehicle status options."""
        if user_input is not None:
            return self.async_create_entry(
                title="",
                data={
                    **user_input,
                    CONF_WAKE_INTERVAL: int(user_input[CONF_WAKE_INTERVAL]),
                },
            )

        current_interval = automatic_wake_interval(
            self.config_entry.options, REFRESH_STATUS_INTERVAL
        )
        interval_options = {
            str(interval): label for interval, label in WAKE_INTERVAL_OPTIONS.items()
        }
        interval_options.setdefault(str(current_interval), "Current default")

        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_WAKE_INTERVAL, default=str(current_interval)): vol.In(
                        interval_options
                    ),
                    vol.Required(
                        CONF_WINDOW_TELEMETRY,
                        default=self.config_entry.options.get(CONF_WINDOW_TELEMETRY) is True,
                    ): bool,
                }
            ),
        )
