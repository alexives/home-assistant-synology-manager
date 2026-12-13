"""Repair flows for Synology Manager."""

from __future__ import annotations

from typing import Any

import voluptuous as vol
from homeassistant.components.repairs import RepairsFlow
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResult

from .binding import ISSUE_BIND_DSM, bind_entry, bound_dsm_entry_ids, dsm_entries
from .config_flow import dsm_entry_selector
from .const import CONF_DSM_ENTRY_ID


class BindDsmRepairFlow(RepairsFlow):
    """Pick the Synology DSM entry whose connection a Synology Manager entry uses."""

    def __init__(self, entry_id: str) -> None:
        self._entry_id = entry_id

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        entry = self.hass.config_entries.async_get_entry(self._entry_id)
        if entry is None:
            return self.async_abort(reason="entry_removed")
        loaded = dsm_entries(self.hass, loaded_only=True)
        if not loaded:
            return self.async_abort(reason="no_synology_dsm")
        # A Synology DSM entry another Synology Manager entry uses would give
        # both the same unique id, devices and entities.
        taken = bound_dsm_entry_ids(self.hass, except_entry_id=entry.entry_id)
        choices = {e.entry_id: e for e in loaded if e.entry_id not in taken}
        if not choices:
            return self.async_abort(reason="all_bound")

        if user_input is not None:
            bind_entry(self.hass, entry, choices[user_input[CONF_DSM_ENTRY_ID]])
            self.hass.config_entries.async_schedule_reload(entry.entry_id)
            return self.async_create_entry(data={})

        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(
                {vol.Required(CONF_DSM_ENTRY_ID): dsm_entry_selector(list(choices.values()))}
            ),
            description_placeholders={"title": entry.title},
        )


async def async_create_fix_flow(
    hass: HomeAssistant,
    issue_id: str,
    data: dict[str, str | int | float | None] | None,
) -> RepairsFlow:
    """Create the fix flow for a fixable Synology Manager issue."""
    if issue_id.startswith(f"{ISSUE_BIND_DSM}_") and data and data.get("entry_id"):
        return BindDsmRepairFlow(str(data["entry_id"]))
    raise ValueError(f"No fix flow for issue {issue_id}")
