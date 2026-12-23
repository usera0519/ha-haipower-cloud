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
    CONF_SERVER_URL,
    CONF_CUSTOM_SERVER_URL,
    CONF_DSN,
    CONF_CSN,
    CONF_DEVICE_NAME,
    CONF_SCAN_INTERVAL,
    DEFAULT_SCAN_INTERVAL,
    DEFAULT_SERVER_URL,
    SERVER_OPTION_CUSTOM,
    SERVER_REGION_CHOICES,
    CONF_ENTITY_MODE,
    PROFILE_AUTO,
    MODEL_PROFILE_CHOICES,
    resolve_server_url,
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
        self._server_url = DEFAULT_SERVER_URL
        self._devices = []
        self._target_entry: config_entries.ConfigEntry | None = None
        self._custom_next_step = "user"
        self._custom_abort_reason = "reauth_successful"

    @staticmethod
    def _build_auth_schema(
        default_server: str = DEFAULT_SERVER_URL,
        default_username: str = "",
        require_password: bool = True,
    ) -> vol.Schema:
        """Build login schema with Server dropdown and credentials (no custom box until chosen)."""
        server_choice = (
            default_server
            if default_server in SERVER_REGION_CHOICES and default_server != SERVER_OPTION_CUSTOM
            else SERVER_OPTION_CUSTOM
        )

        fields: dict[Any, Any] = {
            vol.Required(CONF_SERVER_URL, default=server_choice): vol.In(SERVER_REGION_CHOICES),
        }

        if default_username:
            fields[vol.Required(CONF_USERNAME, default=default_username)] = str
        else:
            fields[vol.Required(CONF_USERNAME)] = str

        if require_password:
            fields[vol.Required(CONF_PASSWORD)] = PASSWORD_SELECTOR
        else:
            fields[vol.Optional(CONF_PASSWORD)] = PASSWORD_SELECTOR

        return vol.Schema(fields)

    async def _async_authenticate(
        self,
        username: str,
        password: str,
        server_url: str = DEFAULT_SERVER_URL,
        fetch_devices: bool = False,
    ) -> tuple[bool, str | None]:
        """Authenticate with HaiPower Cloud and optionally fetch device list."""
        client = AohaiApiClient(username, password, base_url=server_url)
        try:
            await self.hass.async_add_executor_job(client.login)
            self._server_url = client.base_url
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

    async def _async_finish_entry_update(
        self,
        entry: config_entries.ConfigEntry,
        resolved_url: str,
        username: str,
        password: str,
        abort_reason: str,
    ) -> config_entries.ConfigFlowResult:
        """Persist updated server/credentials and reload entry after wrong-account check."""
        expected_dsn = entry.data.get(CONF_DSN)
        if expected_dsn and not any(d.get("dsn") == expected_dsn for d in self._devices):
            return self.async_abort(reason="wrong_account")

        updates = {
            CONF_SERVER_URL: self._server_url or resolved_url,
            CONF_USERNAME: username,
            CONF_PASSWORD: password,
        }
        if hasattr(self, "async_update_reload_and_abort"):
            return self.async_update_reload_and_abort(
                entry,
                data_updates=updates,
                reason=abort_reason,
            )
        self.hass.config_entries.async_update_entry(
            entry,
            data={**entry.data, **updates},
        )
        await self.hass.config_entries.async_reload(entry.entry_id)
        return self.async_abort(reason=abort_reason)

    async def async_step_user(self, user_input=None):
        """Handle the initial user login step."""
        errors = {}

        if user_input is not None:
            server_choice = user_input.get(CONF_SERVER_URL, DEFAULT_SERVER_URL)
            self._username = user_input[CONF_USERNAME].strip()
            self._password = user_input[CONF_PASSWORD]

            if server_choice == SERVER_OPTION_CUSTOM:
                self._target_entry = None
                self._custom_next_step = "user"
                return await self.async_step_custom_server()

            resolved_url, url_error = resolve_server_url(server_choice)
            if url_error:
                errors["base"] = url_error
            else:
                self._server_url = resolved_url
                _, error = await self._async_authenticate(
                    self._username, self._password, server_url=self._server_url, fetch_devices=True
                )
                if error:
                    errors["base"] = error
                elif not self._devices:
                    errors["base"] = "no_devices_found"
                else:
                    return await self.async_step_device()

        schema = self._build_auth_schema(
            default_server=user_input.get(CONF_SERVER_URL, DEFAULT_SERVER_URL) if user_input else DEFAULT_SERVER_URL,
            default_username=user_input.get(CONF_USERNAME, "") if user_input else "",
            require_password=True,
        )

        return self.async_show_form(step_id="user", data_schema=schema, errors=errors)

    async def async_step_custom_server(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Prompt for custom HTTPS server URL only when Custom Server URL was selected."""
        errors: dict[str, str] = {}
        existing_server = (
            self._target_entry.data.get(CONF_SERVER_URL, "")
            if self._target_entry is not None
            else ""
        )
        default_custom = (
            existing_server
            if existing_server and existing_server not in SERVER_REGION_CHOICES
            else ""
        )

        if user_input is not None:
            custom_raw = user_input.get(CONF_CUSTOM_SERVER_URL, "")
            default_custom = custom_raw
            resolved_url, url_error = resolve_server_url(SERVER_OPTION_CUSTOM, custom_raw)
            if url_error:
                errors[CONF_CUSTOM_SERVER_URL] = url_error
            else:
                self._server_url = resolved_url
                _, error = await self._async_authenticate(
                    self._username or "",
                    self._password or "",
                    server_url=resolved_url,
                    fetch_devices=True,
                )
                if error:
                    errors["base"] = error
                elif not self._devices:
                    errors["base"] = "no_devices_found"
                elif self._target_entry is not None:
                    return await self._async_finish_entry_update(
                        self._target_entry,
                        resolved_url,
                        self._username or "",
                        self._password or "",
                        self._custom_abort_reason,
                    )
                else:
                    return await self.async_step_device()

        field_key = (
            vol.Required(CONF_CUSTOM_SERVER_URL, default=default_custom)
            if default_custom
            else vol.Required(CONF_CUSTOM_SERVER_URL)
        )
        schema = vol.Schema({field_key: str})
        return self.async_show_form(step_id="custom_server", data_schema=schema, errors=errors)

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
                        CONF_SERVER_URL: self._server_url,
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

    async def _async_handle_entry_update(
        self,
        entry: config_entries.ConfigEntry,
        step_id: str,
        abort_reason: str,
        user_input: dict[str, Any] | None,
        require_password: bool,
    ) -> config_entries.ConfigFlowResult:
        """Shared handler for reauth confirmation and reconfiguration."""
        errors: dict[str, str] = {}
        current_username = entry.data.get(CONF_USERNAME, "")
        current_password = entry.data.get(CONF_PASSWORD, "")
        current_server = entry.data.get(CONF_SERVER_URL, DEFAULT_SERVER_URL)

        if user_input is not None:
            server_choice = user_input.get(CONF_SERVER_URL, current_server)
            new_username = user_input.get(CONF_USERNAME, current_username).strip()
            entered_password = user_input.get(CONF_PASSWORD)
            new_password = entered_password if entered_password else current_password

            if not new_password:
                errors["base"] = "invalid_auth"
            elif server_choice == SERVER_OPTION_CUSTOM:
                self._target_entry = entry
                self._username = new_username
                self._password = new_password
                self._custom_next_step = step_id
                self._custom_abort_reason = abort_reason
                return await self.async_step_custom_server()
            else:
                resolved_url, url_error = resolve_server_url(server_choice)
                if url_error:
                    errors["base"] = url_error
                else:
                    _, error = await self._async_authenticate(
                        new_username, new_password, server_url=resolved_url, fetch_devices=True
                    )
                    if error:
                        errors["base"] = error
                    else:
                        return await self._async_finish_entry_update(
                            entry, resolved_url, new_username, new_password, abort_reason
                        )

        schema = self._build_auth_schema(
            default_server=current_server,
            default_username=current_username,
            require_password=require_password,
        )
        return self.async_show_form(
            step_id=step_id,
            data_schema=schema,
            description_placeholders={"username": current_username},
            errors=errors,
        )

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> config_entries.ConfigFlowResult:
        """Handle initiation of a reauthentication flow."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Dialog that prompts the user for updated HaiPower Cloud credentials."""
        reauth_entry = (
            self._get_reauth_entry()
            if hasattr(self, "_get_reauth_entry")
            else self.hass.config_entries.async_get_entry(self.context["entry_id"])
        )
        return await self._async_handle_entry_update(
            reauth_entry,
            step_id="reauth_confirm",
            abort_reason="reauth_successful",
            user_input=user_input,
            require_password=True,
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Allow changing server region, custom URL, or credentials after setup."""
        reconfigure_entry = (
            self._get_reconfigure_entry()
            if hasattr(self, "_get_reconfigure_entry")
            else self.hass.config_entries.async_get_entry(self.context["entry_id"])
        )
        return await self._async_handle_entry_update(
            reconfigure_entry,
            step_id="reconfigure",
            abort_reason="reconfigure_successful",
            user_input=user_input,
            require_password=False,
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
