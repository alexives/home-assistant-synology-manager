"""Which Synology DSM (core synology_dsm) entry a Synology Manager entry uses.

Synology Manager reuses the connection of a Synology DSM entry. These
helpers find that entry (by id, host or MAC address), bind an entry to it,
and manage the fixable repair issue shown while an entry has no binding.
"""

from __future__ import annotations

import re

from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir

from . import const
from .const import CONF_DSM_ENTRY_ID, CONF_HOST, DOMAIN

ISSUE_BIND_DSM = "bind_dsm"


def normalize_mac(mac: str) -> str:
    """``00:11:32:AB:CD:EF``, ``001132abcdef`` and ``00-11-32-ab-cd-ef`` compare equal."""
    return re.sub(r"[^0-9a-f]", "", mac.lower())


def _host(value: object) -> str:
    return str(value or "").strip().lower()


@callback
def dsm_entries(hass: HomeAssistant, *, loaded_only: bool = False) -> list[ConfigEntry]:
    """Synology DSM entries, optionally only the loaded ones (whose connection is usable)."""
    return [
        entry
        for entry in hass.config_entries.async_entries(const.SYNOLOGY_DSM_DOMAIN)
        if not loaded_only or entry.state is ConfigEntryState.LOADED
    ]


@callback
def find_dsm_entry(
    hass: HomeAssistant,
    *,
    host: str | None = None,
    macs: list[str] | None = None,
    loaded_only: bool = False,
    exclude: set[str] | None = None,
) -> ConfigEntry | None:
    """The Synology DSM entry for a NAS, matched by host or by one of its MAC addresses.

    ``exclude`` skips Synology DSM entries by id (those another Synology
    Manager entry already uses).
    """
    wanted_macs = {normalize_mac(mac) for mac in macs or [] if mac}
    for entry in dsm_entries(hass, loaded_only=loaded_only):
        if exclude and entry.entry_id in exclude:
            continue
        if host and _host(entry.data.get(CONF_HOST)) == _host(host):
            return entry
        entry_macs = {normalize_mac(str(mac)) for mac in entry.data.get("mac") or []}
        if wanted_macs & entry_macs:
            return entry
    return None


@callback
def bound_dsm_entry_ids(hass: HomeAssistant, *, except_entry_id: str | None = None) -> set[str]:
    """Synology DSM entries that a Synology Manager entry already uses.

    ``except_entry_id`` leaves out that Synology Manager entry's own binding.
    """
    return {
        entry.data[CONF_DSM_ENTRY_ID]
        for entry in hass.config_entries.async_entries(DOMAIN)
        if entry.data.get(CONF_DSM_ENTRY_ID) and entry.entry_id != except_entry_id
    }


@callback
def bind_entry(hass: HomeAssistant, entry: ConfigEntry, dsm_entry: ConfigEntry) -> None:
    """Point a Synology Manager entry at a Synology DSM entry and clear its repair issue."""
    data = {key: value for key, value in entry.data.items() if key != CONF_HOST}
    data[CONF_DSM_ENTRY_ID] = dsm_entry.entry_id
    hass.config_entries.async_update_entry(
        entry, data=data, unique_id=dsm_entry.unique_id or dsm_entry.entry_id
    )
    ir.async_delete_issue(hass, DOMAIN, bind_issue_id(entry.entry_id))


def bind_issue_id(entry_id: str) -> str:
    return f"{ISSUE_BIND_DSM}_{entry_id}"


@callback
def create_bind_issue(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """A fixable repair issue: its fix flow picks the Synology DSM entry to use."""
    ir.async_create_issue(
        hass,
        DOMAIN,
        bind_issue_id(entry.entry_id),
        is_fixable=True,
        is_persistent=False,
        severity=ir.IssueSeverity.ERROR,
        translation_key=ISSUE_BIND_DSM,
        translation_placeholders={
            "title": entry.title,
            "host": str(entry.data.get(CONF_HOST) or "this NAS"),
        },
        data={"entry_id": entry.entry_id},
    )
