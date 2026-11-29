"""Config flow for HaiPower Cloud / Sandisolar integration."""
import logging
from typing import Any
from collections.abc import Mapping
import voluptuous as vol

from homeassistant import config_entries
from homeassistant.core import callback
from homeassistant.helpers.selector import (
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .const import (
    DOMAIN,
    CONF_USERNAME,
    CONF_PASSWORD,
    CONF_DSN,
    CONF_CSN,
    CONF_DEVICE_NAME,
    CONF_SCAN_INTERVAL,
    DEFAULT_SCAN_INTERVAL,
    CONF_ENTITY_MODE,
    PROFILE_AUTO,
    MODEL_PROFILE_CHOICES,
)
from .api import AohaiApiClient, AohaiAuthError, AohaiApiError

_LOGGER = logging.getLogger(__name__)

PASSWORD_SELECTOR = TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD))


class AohaiConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle a config flow for HaiPower Cloud."""

    VERSION = 1

    def __init__(self):
        """Initialize the config flow."""
        self._username = None
        self._password = None
        self._devices = []

    async def _async_authenticate(
        self, username: str, password: str, fetch_devices: bool = False
    ) -> tuple[bool, str | None]:
        """Authenticate with HaiPower Cloud and optionally fetch device list."""
        client = AohaiApiClient(username, password)
        try:
            await self.hass.async_add_executor_job(client.login)
            if fetch_devices:
                devices = await self.hass.async_add_executor_job(client.get_devices)
                self._devices = [d for d in devices if isinstance(d, dict) and d.get("dsn")]
        except AohaiAuthError:
            return False, "invalid_auth"
        except AohaiApiError:
            return False, "cannot_connect"
        except Exception as ex:  # noqa: BLE001
            _LOGGER.exception("Unexpected error during login: %s", ex)
            return False, "unknown"
        finally:
            await self.hass.async_add_executor_job(client.close)
        return True, None

    async def async_step_user(self, user_input=None):
        """Handle the initial user login step."""
        errors = {}

        if user_input is not None:
            self._username = user_input[CONF_USERNAME].strip()
            self._password = user_input[CONF_PASSWORD]

            _, error = await self._async_authenticate(
                self._username, self._password, fetch_devices=True
            )
            if error:
                errors["base"] = error
            elif not self._devices:
                errors["base"] = "no_devices_found"
            else:
                return await self.async_step_device()

        schema = vol.Schema({
            vol.Required(CONF_USERNAME): str,
            vol.Required(CONF_PASSWORD): PASSWORD_SELECTOR,
        })

        return self.async_show_form(step_id="user", data_schema=schema, errors=errors)

    async def async_step_device(self, user_input=None):
        """Handle device selection, model profile, and custom naming."""
        errors = {}

        if user_input is not None:
            selected_dsn = user_input[CONF_DSN]
            custom_name = user_input.get(CONF_DEVICE_NAME) or f"Inverter {selected_dsn}"
            scan_interval = user_input.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)
            entity_mode = user_input.get(CONF_ENTITY_MODE, PROFILE_AUTO)

            selected_dev = next((d for d in self._devices if d.get("dsn") == selected_dsn), None)

            if selected_dev:
                csn = selected_dev.get("csn", "")
                addr = selected_dev.get("addr", 1)
                model_name = selected_dev.get("typeName") or selected_dev.get("deviceType2") or "Unknown"

                await self.async_set_unique_id(selected_dsn)
                self._abort_if_unique_id_configured()

                return self.async_create_entry(
                    title=custom_name,
                    data={
                        CONF_USERNAME: self._username,
                        CONF_PASSWORD: self._password,
                        CONF_DSN: selected_dsn,
                        CONF_CSN: csn,
                        CONF_DEVICE_NAME: custom_name,
                        "model_name": model_name,
                        "addr": addr,
                        CONF_SCAN_INTERVAL: scan_interval,
                        CONF_ENTITY_MODE: entity_mode,
                    },
                )

            else:
                errors["base"] = "unknown"

        device_options = {
            d.get("dsn"): f"{d.get('typeName', 'Inverter')} (DSN: {d.get('dsn')}, Wi-Fi: {d.get('csn', 'None')})"
            for d in self._devices
        }

        default_dsn = self._devices[0].get("dsn") if self._devices else ""
        default_model = (self._devices[0].get("typeName") or "Inverter") if self._devices else "Inverter"
        default_title = f"{default_model} ({default_dsn})" if default_dsn else "HaiPower Cloud Inverter"

        schema = vol.Schema({
            vol.Required(CONF_DSN, default=default_dsn): vol.In(device_options),
            vol.Required(CONF_DEVICE_NAME, default=default_title): str,
            vol.Required(CONF_ENTITY_MODE, default=PROFILE_AUTO): vol.In(MODEL_PROFILE_CHOICES),
            vol.Optional(CONF_SCAN_INTERVAL, default=DEFAULT_SCAN_INTERVAL): vol.All(
                vol.Coerce(int), vol.Clamp(min=10, max=300)
            ),
        })

        return self.async_show_form(step_id="device", data_schema=schema, errors=errors)

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> config_entries.ConfigFlowResult:
        """Handle initiation of a reauthentication flow."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Dialog that prompts the user for updated HaiPower Cloud credentials."""
        errors: dict[str, str] = {}
        reauth_entry = (
            self._get_reauth_entry()
            if hasattr(self, "_get_reauth_entry")
            else self.hass.config_entries.async_get_entry(self.context["entry_id"])
        )
        current_username = reauth_entry.data.get(CONF_USERNAME, "")

        if user_input is not None:
            new_username = user_input.get(CONF_USERNAME, current_username).strip()
            new_password = user_input[CONF_PASSWORD]

            _, error = await self._async_authenticate(
                new_username, new_password, fetch_devices=True
            )
            if error:
                errors["base"] = error
            else:
                expected_dsn = reauth_entry.data.get(CONF_DSN)
                if expected_dsn and not any(
                    d.get("dsn") == expected_dsn for d in self._devices
                ):
                    return self.async_abort(reason="wrong_account")

                updates = {
                    CONF_USERNAME: new_username,
                    CONF_PASSWORD: new_password,
                }
                if hasattr(self, "async_update_reload_and_abort"):
                    return self.async_update_reload_and_abort(
                        reauth_entry,
                        data_updates=updates,
                    )
                self.hass.config_entries.async_update_entry(
                    reauth_entry,
                    data={**reauth_entry.data, **updates},
                )
                await self.hass.config_entries.async_reload(reauth_entry.entry_id)
                return self.async_abort(reason="reauth_successful")

        schema = vol.Schema({
            vol.Required(CONF_USERNAME, default=current_username): str,
            vol.Required(CONF_PASSWORD): PASSWORD_SELECTOR,
        })

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=schema,
            description_placeholders={"username": current_username},
            errors=errors,
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry):
        """Get the options flow handler without arguments (fixes Home Assistant 500 error)."""
        return AohaiOptionsFlowHandler()


class AohaiOptionsFlowHandler(config_entries.OptionsFlow):
    """Handle options for HaiPower Cloud integration."""

    async def async_step_init(self, user_input=None):
        """Manage integration options (Model Profile / Entity Mode and Polling Interval)."""
        if user_input is not None:
            return self.async_create_entry(title="", data=user_input)

        current_interval = self.config_entry.options.get(
            CONF_SCAN_INTERVAL,
            self.config_entry.data.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL),
        )
        current_mode = self.config_entry.options.get(
            CONF_ENTITY_MODE,
            self.config_entry.data.get(CONF_ENTITY_MODE, PROFILE_AUTO),
        )

        schema = vol.Schema({
            vol.Required(CONF_ENTITY_MODE, default=current_mode): vol.In(MODEL_PROFILE_CHOICES),
            vol.Optional(CONF_SCAN_INTERVAL, default=current_interval): vol.All(
                vol.Coerce(int), vol.Clamp(min=10, max=300)
            ),
        })

        return self.async_show_form(
            step_id="init",
            data_schema=schema,
        )
