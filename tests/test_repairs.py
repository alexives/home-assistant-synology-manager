"""Tests for the repair flow that binds an entry to a Synology DSM entry."""

from unittest.mock import patch

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.synology_manager.binding import create_bind_issue
from custom_components.synology_manager.const import CONF_DSM_ENTRY_ID, CONF_NAME_PREFIX, DOMAIN
from custom_components.synology_manager.repairs import async_create_fix_flow


def unbound_entry(hass: HomeAssistant) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Synology NAS (nas.lan)",
        version=2,
        unique_id="nas.lan_5001",
        data={CONF_DSM_ENTRY_ID: None, "host": "nas.lan", CONF_NAME_PREFIX: "Rio Grande"},
    )
    entry.add_to_hass(hass)
    create_bind_issue(hass, entry)
    return entry


async def test_fix_flow_binds_the_picked_dsm_entry_and_reloads(
    hass: HomeAssistant, dsm_entry
) -> None:
    entry = unbound_entry(hass)
    flow = await async_create_fix_flow(
        hass, f"bind_dsm_{entry.entry_id}", {"entry_id": entry.entry_id}
    )
    flow.hass = hass

    form = await flow.async_step_init()
    assert form["type"] == "form"
    assert form["description_placeholders"] == {"title": "Synology NAS (nas.lan)"}

    with patch.object(hass.config_entries, "async_schedule_reload") as reload:
        result = await flow.async_step_init({CONF_DSM_ENTRY_ID: dsm_entry.entry_id})

    assert result["type"] == "create_entry"
    assert entry.data == {CONF_DSM_ENTRY_ID: dsm_entry.entry_id, CONF_NAME_PREFIX: "Rio Grande"}
    assert entry.unique_id == dsm_entry.unique_id
    reload.assert_called_once_with(entry.entry_id)
    assert ir.async_get(hass).async_get_issue(DOMAIN, f"bind_dsm_{entry.entry_id}") is None


async def test_fix_flow_aborts_without_a_loaded_dsm_entry(hass: HomeAssistant, dsm_entry) -> None:
    dsm_entry.mock_state(hass, ConfigEntryState.SETUP_RETRY)
    entry = unbound_entry(hass)
    flow = await async_create_fix_flow(
        hass, f"bind_dsm_{entry.entry_id}", {"entry_id": entry.entry_id}
    )
    flow.hass = hass

    result = await flow.async_step_init()

    assert result["type"] == "abort"
    assert result["reason"] == "no_synology_dsm"


async def test_fix_flow_leaves_out_a_dsm_entry_another_entry_uses(
    hass: HomeAssistant, dsm_entry
) -> None:
    """Binding two Synology Manager entries to one NAS would duplicate its devices."""
    MockConfigEntry(
        domain=DOMAIN,
        version=2,
        unique_id=dsm_entry.unique_id,
        data={CONF_DSM_ENTRY_ID: dsm_entry.entry_id, CONF_NAME_PREFIX: "Synology"},
    ).add_to_hass(hass)
    entry = unbound_entry(hass)
    flow = await async_create_fix_flow(
        hass, f"bind_dsm_{entry.entry_id}", {"entry_id": entry.entry_id}
    )
    flow.hass = hass

    result = await flow.async_step_init()

    assert result["type"] == "abort"
    assert result["reason"] == "all_bound"
