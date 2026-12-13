"""The Synology Manager integration."""

from __future__ import annotations

import logging
from dataclasses import dataclass

from homeassistant.config_entries import (
    SOURCE_INTEGRATION_DISCOVERY,
    ConfigEntry,
    ConfigEntryState,
)
from homeassistant.const import EVENT_HOMEASSISTANT_STARTED, Platform
from homeassistant.core import CoreState, Event, HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryError, ConfigEntryNotReady
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import discovery_flow
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.typing import ConfigType

from .api import SynologyTransport
from .binding import (
    bind_entry,
    bind_issue_id,
    bound_dsm_entry_ids,
    create_bind_issue,
    dsm_entries,
    find_dsm_entry,
)
from .const import (
    CONF_DSM_ENTRY_ID,
    CONF_HOST,
    CONF_NAME_PREFIX,
    DEFAULT_NAME_PREFIX,
    DOMAIN,
)
from .coordinator import SynologyManagerCoordinator
from .entity import (
    child_device_is_stale,
    register_nas_device,
    remove_stale_child_devices,
    update_nas_sw_version,
)
from .synology_client import SynologyClient

_LOGGER = logging.getLogger(__name__)

PLATFORMS = (Platform.BUTTON, Platform.SENSOR, Platform.SWITCH, Platform.UPDATE)
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


@dataclass(slots=True)
class SynologyManagerData:
    """Runtime data for the Synology Manager integration."""

    client: SynologyClient
    coordinator: SynologyManagerCoordinator


SynologyManagerConfigEntry = ConfigEntry[SynologyManagerData]


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Offer Synology Manager for each Synology DSM entry that has none yet.

    Runs when this integration loads (it has an entry). A NAS whose Synology
    DSM entry has no Synology Manager entry shows up under Discovered. The
    zeroconf/ssdp matchers in the manifest do the same when no entry exists.
    """

    @callback
    def _offer_unbound(_event: Event | None = None) -> None:
        bound = bound_dsm_entry_ids(hass)
        for dsm_entry in dsm_entries(hass):
            if dsm_entry.entry_id not in bound:
                discovery_flow.async_create_flow(
                    hass,
                    DOMAIN,
                    context={"source": SOURCE_INTEGRATION_DISCOVERY},
                    data={CONF_DSM_ENTRY_ID: dsm_entry.entry_id},
                )

    if hass.state is CoreState.running:
        _offer_unbound()
    else:
        hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STARTED, _offer_unbound)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: SynologyManagerConfigEntry) -> bool:
    """Set up Synology Manager on the connection of its Synology DSM entry.

    An entry without a usable binding (migrated from 0.7 before Synology DSM
    was set up, or whose Synology DSM entry was removed) binds itself to the
    Synology DSM entry with the same host when one exists; otherwise it gets
    a fixable repair issue whose fix flow picks the Synology DSM entry.
    """
    dsm_entry = hass.config_entries.async_get_entry(entry.data.get(CONF_DSM_ENTRY_ID) or "")
    host = entry.data.get(CONF_HOST)
    if (
        dsm_entry is None
        and host
        and (
            dsm_entry := find_dsm_entry(
                hass, host=host, exclude=bound_dsm_entry_ids(hass, except_entry_id=entry.entry_id)
            )
        )
    ):
        bind_entry(hass, entry, dsm_entry)
    if dsm_entry is None:
        create_bind_issue(hass, entry)
        raise ConfigEntryError("Pick the Synology DSM integration entry to use: Settings > Repairs")
    ir.async_delete_issue(hass, DOMAIN, bind_issue_id(entry.entry_id))
    if dsm_entry.state is not ConfigEntryState.LOADED:
        raise ConfigEntryNotReady(
            f"Waiting for the Synology DSM integration ({dsm_entry.title}) to load"
        )
    client = SynologyClient(SynologyTransport(hass, dsm_entry.entry_id))

    server_name = entry.options.get(
        CONF_NAME_PREFIX, entry.data.get(CONF_NAME_PREFIX, DEFAULT_NAME_PREFIX)
    )
    coordinator = SynologyManagerCoordinator(hass, client, server_name)
    await coordinator.async_config_entry_first_refresh()

    entry.runtime_data = SynologyManagerData(client=client, coordinator=coordinator)

    # The NAS device must exist before platforms add entities: child devices
    # (compose projects, tasks) reference it by device id.
    coordinator.nas_device_id = register_nas_device(hass, entry, coordinator)
    # Cleanup runs before any entity loads, so removed devices take their
    # registry entries with them and nothing live needs re-adding.
    remove_stale_child_devices(hass, coordinator)
    entry.async_on_unload(
        coordinator.async_add_listener(lambda: update_nas_sw_version(hass, coordinator))
    )
    entry.async_on_unload(coordinator.async_cancel_task_watch)

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(_async_update_listener))
    return True


async def _async_update_listener(hass: HomeAssistant, entry: SynologyManagerConfigEntry) -> None:
    """Reload the integration when options change."""
    await hass.config_entries.async_reload(entry.entry_id)


async def async_remove_config_entry_device(
    hass: HomeAssistant, entry: SynologyManagerConfigEntry, device_entry: dr.DeviceEntry
) -> bool:
    """Allow deleting a child device in the UI once its item is gone from the NAS."""
    return child_device_is_stale(entry.runtime_data.coordinator, device_entry)


async def async_unload_entry(hass: HomeAssistant, entry: SynologyManagerConfigEntry) -> bool:
    """Unload Synology Manager."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Version 1 entries held their own NAS credentials; version 2 uses a Synology DSM entry.

    The credentials are dropped. The entry binds to the Synology DSM entry
    with the same host when one exists; otherwise it keeps the host, and
    setup asks for the binding through a fixable repair issue. Entity unique
    ids and devices key on this entry's id, so they stay the same.
    """
    if entry.version > 2:
        return False
    if entry.version == 1:
        host = entry.data.get(CONF_HOST)
        data: dict = {CONF_DSM_ENTRY_ID: None, CONF_HOST: host}
        if CONF_NAME_PREFIX in entry.data:
            data[CONF_NAME_PREFIX] = entry.data[CONF_NAME_PREFIX]
        hass.config_entries.async_update_entry(entry, data=data, version=2)
        if dsm_entry := find_dsm_entry(
            hass, host=host, exclude=bound_dsm_entry_ids(hass, except_entry_id=entry.entry_id)
        ):
            bind_entry(hass, entry, dsm_entry)
            _LOGGER.info("Migrated %s to the Synology DSM entry %s", entry.title, dsm_entry.title)
        else:
            _LOGGER.warning(
                "Synology Manager now uses the Synology DSM integration's connection; "
                "no Synology DSM entry exists for %s yet, see Settings > Repairs",
                host,
            )
    return True
