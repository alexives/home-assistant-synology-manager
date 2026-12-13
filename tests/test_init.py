"""Tests for Synology Manager setup on a Synology DSM entry, and the version 1 migration."""

from unittest.mock import AsyncMock, MagicMock, patch

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.synology_manager.const import CONF_DSM_ENTRY_ID, CONF_NAME_PREFIX, DOMAIN
from custom_components.synology_manager.synology_client import DsmUpdateInfo, SynologyClient


def mock_client() -> MagicMock:
    client = MagicMock(spec=SynologyClient)
    client.get_dsm_update.return_value = DsmUpdateInfo(
        installed_version="7.2.1",
        latest_version=None,
        update_available=False,
        release_notes=None,
    )
    client.get_packages.return_value = []
    client.get_containers.return_value = []
    client.get_projects.return_value = []
    client.get_tasks.return_value = []
    client.group_container_updates = SynologyClient.group_container_updates
    client.configuration_url = "https://192.168.1.100:5001"
    client.has_docker = True
    return client


def manager_entry(hass: HomeAssistant, dsm_entry_id: str) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Synology Manager (Rio Grande)",
        version=2,
        data={CONF_DSM_ENTRY_ID: dsm_entry_id},
    )
    entry.add_to_hass(hass)
    return entry


def no_platforms():
    return patch(
        "homeassistant.config_entries.ConfigEntries.async_forward_entry_setups",
        new_callable=lambda: lambda *a, **kw: AsyncMock(return_value=True)(),
    )


async def test_setup_binds_transport_to_the_dsm_entry(hass: HomeAssistant, dsm_entry) -> None:
    entry = manager_entry(hass, dsm_entry.entry_id)
    with (
        patch(
            "custom_components.synology_manager.SynologyClient", return_value=mock_client()
        ) as client_cls,
        no_platforms(),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    transport = client_cls.call_args.args[0]
    assert transport.dsm_entry_id == dsm_entry.entry_id


async def test_setup_waits_for_the_dsm_entry(hass: HomeAssistant, dsm_entry) -> None:
    dsm_entry.mock_state(hass, ConfigEntryState.SETUP_RETRY)
    entry = manager_entry(hass, dsm_entry.entry_id)

    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.SETUP_RETRY


async def test_setup_retries_when_every_source_fails(hass: HomeAssistant, dsm_entry) -> None:
    entry = manager_entry(hass, dsm_entry.entry_id)
    client = mock_client()
    for method in ("get_dsm_update", "get_packages", "get_containers", "get_projects", "get_tasks"):
        getattr(client, method).side_effect = Exception("NAS unreachable")

    with patch("custom_components.synology_manager.SynologyClient", return_value=client):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.SETUP_RETRY


async def test_unload_entry(hass: HomeAssistant, dsm_entry) -> None:
    entry = manager_entry(hass, dsm_entry.entry_id)
    with (
        patch("custom_components.synology_manager.SynologyClient", return_value=mock_client()),
        no_platforms(),
        patch(
            "homeassistant.config_entries.ConfigEntries.async_unload_platforms",
            new_callable=lambda: lambda *a, **kw: AsyncMock(return_value=True)(),
        ),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        assert await hass.config_entries.async_unload(entry.entry_id)

    assert entry.state is ConfigEntryState.NOT_LOADED


V1_DATA = {
    "host": "192.168.1.100",
    "port": 5001,
    "username": "admin",
    "password": "secret",
    "ssl": True,
    "verify_ssl": False,
    CONF_NAME_PREFIX: "Rio Grande",
}


async def test_migrates_v1_entry_to_the_matching_dsm_entry(hass: HomeAssistant, dsm_entry) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN, title="Synology NAS", version=1, unique_id="192.168.1.100_5001", data=V1_DATA
    )
    entry.add_to_hass(hass)

    with (
        patch("custom_components.synology_manager.SynologyClient", return_value=mock_client()),
        no_platforms(),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    assert entry.version == 2
    # The NAS credentials are gone; only the binding and the name prefix stay.
    assert entry.data == {CONF_DSM_ENTRY_ID: dsm_entry.entry_id, CONF_NAME_PREFIX: "Rio Grande"}
    assert entry.unique_id == dsm_entry.unique_id


async def test_v1_entry_without_dsm_entry_gets_fixable_repair(
    hass: HomeAssistant, dsm_entry
) -> None:
    """No Synology DSM entry for the host: migrate anyway, then ask in Repairs."""
    entry = MockConfigEntry(
        domain=DOMAIN, title="Synology NAS", version=1, data={**V1_DATA, "host": "10.0.0.9"}
    )
    entry.add_to_hass(hass)

    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    # A setup error, not a migration error: Home Assistant can reload it after the fix.
    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert entry.version == 2
    assert "password" not in entry.data
    assert entry.data["host"] == "10.0.0.9"
    issue = ir.async_get(hass).async_get_issue(DOMAIN, f"bind_dsm_{entry.entry_id}")
    assert issue is not None
    assert issue.is_fixable
    assert issue.data == {"entry_id": entry.entry_id}


async def test_unbound_entry_binds_itself_once_a_matching_dsm_entry_exists(
    hass: HomeAssistant, dsm_entry
) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=2,
        data={CONF_DSM_ENTRY_ID: None, "host": "192.168.1.100", CONF_NAME_PREFIX: "Rio Grande"},
    )
    entry.add_to_hass(hass)

    with (
        patch("custom_components.synology_manager.SynologyClient", return_value=mock_client()),
        no_platforms(),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    assert entry.data == {CONF_DSM_ENTRY_ID: dsm_entry.entry_id, CONF_NAME_PREFIX: "Rio Grande"}


async def test_removed_dsm_entry_gets_fixable_repair(hass: HomeAssistant, dsm_entry) -> None:
    entry = manager_entry(hass, "removed-entry")

    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert ir.async_get(hass).async_get_issue(DOMAIN, f"bind_dsm_{entry.entry_id}").is_fixable


async def test_unbound_entry_does_not_take_a_dsm_entry_another_entry_uses(
    hass: HomeAssistant, dsm_entry
) -> None:
    MockConfigEntry(
        domain=DOMAIN,
        version=2,
        unique_id=dsm_entry.unique_id,
        data={CONF_DSM_ENTRY_ID: dsm_entry.entry_id, CONF_NAME_PREFIX: "Synology"},
    ).add_to_hass(hass)
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=2,
        data={CONF_DSM_ENTRY_ID: None, "host": "192.168.1.100", CONF_NAME_PREFIX: "Old"},
    )
    entry.add_to_hass(hass)

    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert entry.data[CONF_DSM_ENTRY_ID] is None
    assert ir.async_get(hass).async_get_issue(DOMAIN, f"bind_dsm_{entry.entry_id}")
