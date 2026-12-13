"""Config flow for Synology Manager integration.

Synology Manager holds no NAS credentials: it reuses the connection of a
configured Synology DSM (core ``synology_dsm``) entry. The user step picks
that entry; discovery (zeroconf/ssdp of the NAS, or a Synology DSM entry
found at startup) offers it for confirmation.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import urlparse

import voluptuous as vol
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.core import callback
from homeassistant.helpers.selector import (
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
)
from homeassistant.helpers.service_info.ssdp import SsdpServiceInfo
from homeassistant.helpers.service_info.zeroconf import ZeroconfServiceInfo

from .binding import bound_dsm_entry_ids, dsm_entries, find_dsm_entry
from .const import (
    CONF_DSM_ENTRY_ID,
    CONF_NAME_PREFIX,
    DEFAULT_NAME_PREFIX,
    DOMAIN,
)


def dsm_entry_selector(entries: list[ConfigEntry]) -> SelectSelector:
    """A dropdown of Synology DSM entries, by title."""
    return SelectSelector(
        SelectSelectorConfig(
            options=[SelectOptionDict(value=e.entry_id, label=e.title) for e in entries],
            mode=SelectSelectorMode.DROPDOWN,
        )
    )


class SynologyManagerConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Synology Manager."""

    VERSION = 2

    _dsm_entry: ConfigEntry | None = None

    @staticmethod
    @callback
    def async_get_options_flow(config_entry):
        """Get the options flow handler."""
        return SynologyManagerOptionsFlow(config_entry)

    def _create(self, dsm_entry: ConfigEntry, name_prefix: str) -> ConfigFlowResult:
        return self.async_create_entry(
            title=f"Synology Manager ({dsm_entry.title})",
            data={CONF_DSM_ENTRY_ID: dsm_entry.entry_id, CONF_NAME_PREFIX: name_prefix},
        )

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Pick the Synology DSM entry (NAS) to manage."""
        choices = {e.entry_id: e for e in dsm_entries(self.hass, loaded_only=True)}
        if not choices:
            return self.async_abort(reason="no_synology_dsm")

        if user_input is not None:
            dsm_entry = choices[user_input[CONF_DSM_ENTRY_ID]]
            # A discovery offer for this NAS may be open; picking it here wins,
            # and Home Assistant closes that offer when this entry is created.
            await self.async_set_unique_id(
                dsm_entry.unique_id or dsm_entry.entry_id, raise_on_progress=False
            )
            self._abort_if_unique_id_configured()
            return self._create(dsm_entry, user_input[CONF_NAME_PREFIX])

        unbound = [e for e in choices if e not in bound_dsm_entry_ids(self.hass)]
        default = unbound[0] if unbound else next(iter(choices))
        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_DSM_ENTRY_ID, default=default): dsm_entry_selector(
                        list(choices.values())
                    ),
                    vol.Required(CONF_NAME_PREFIX, default=DEFAULT_NAME_PREFIX): str,
                }
            ),
        )

    async def async_step_zeroconf(self, discovery_info: ZeroconfServiceInfo) -> ConfigFlowResult:
        """The NAS announced itself; offer it if a Synology DSM entry manages it."""
        macs = str(discovery_info.properties.get("mac_address", "")).split("|")
        return await self._async_from_dsm_entry(
            find_dsm_entry(self.hass, host=discovery_info.host, macs=macs)
        )

    async def async_step_ssdp(self, discovery_info: SsdpServiceInfo) -> ConfigFlowResult:
        """The NAS announced itself; offer it if a Synology DSM entry manages it."""
        host = urlparse(discovery_info.ssdp_location or "").hostname
        serial = discovery_info.upnp.get("serialNumber")
        return await self._async_from_dsm_entry(
            find_dsm_entry(self.hass, host=host, macs=[serial] if serial else None)
        )

    async def async_step_integration_discovery(
        self, discovery_info: dict[str, Any]
    ) -> ConfigFlowResult:
        """A Synology DSM entry without a Synology Manager entry, found at startup."""
        return await self._async_from_dsm_entry(
            self.hass.config_entries.async_get_entry(discovery_info[CONF_DSM_ENTRY_ID])
        )

    async def _async_from_dsm_entry(self, dsm_entry: ConfigEntry | None) -> ConfigFlowResult:
        """Offer a discovered NAS only when a Synology DSM entry provides its connection."""
        if dsm_entry is None:
            return self.async_abort(reason="no_synology_dsm")
        await self.async_set_unique_id(dsm_entry.unique_id or dsm_entry.entry_id)
        self._abort_if_unique_id_configured()
        if dsm_entry.entry_id in bound_dsm_entry_ids(self.hass):
            return self.async_abort(reason="already_configured")
        if any(
            self.hass.config_entries.async_get_entry(e.data.get(CONF_DSM_ENTRY_ID) or "") is None
            for e in self._async_current_entries(include_ignore=False)
        ):
            # An entry from 0.7 still waits for its binding; Repairs offers it.
            return self.async_abort(reason="finish_repair")
        self._dsm_entry = dsm_entry
        self.context["title_placeholders"] = {"name": dsm_entry.title}
        return await self.async_step_discovery_confirm()

    async def async_step_discovery_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Confirm a discovered NAS."""
        assert self._dsm_entry is not None
        if user_input is not None:
            return self._create(self._dsm_entry, user_input[CONF_NAME_PREFIX])
        return self.async_show_form(
            step_id="discovery_confirm",
            data_schema=vol.Schema(
                {vol.Required(CONF_NAME_PREFIX, default=DEFAULT_NAME_PREFIX): str}
            ),
            description_placeholders={"name": self._dsm_entry.title},
        )


class SynologyManagerOptionsFlow(OptionsFlow):
    """Handle options for Synology Manager."""

    def __init__(self, config_entry) -> None:
        """Initialize options flow."""
        self._config_entry = config_entry

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Manage the options."""
        if user_input is not None:
            return self.async_create_entry(title="", data=user_input)

        current_prefix = self._config_entry.options.get(
            CONF_NAME_PREFIX,
            self._config_entry.data.get(CONF_NAME_PREFIX, DEFAULT_NAME_PREFIX),
        )

        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_NAME_PREFIX, default=current_prefix): str,
                }
            ),
        )
