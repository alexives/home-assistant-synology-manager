"""Tests for the Synology Manager coordinator."""

from unittest.mock import MagicMock

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.update_coordinator import UpdateFailed
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.synology_manager.api import SynologyPermissionError
from custom_components.synology_manager.const import DOMAIN
from custom_components.synology_manager.coordinator import SynologyManagerCoordinator
from custom_components.synology_manager.synology_client import (
    ContainerInfo,
    DsmUpdateInfo,
    PackageInfo,
    ProjectInfo,
    SynologyClient,
)


@pytest.fixture
def mock_client():
    """Create a mock SynologyClient."""
    client = MagicMock(spec=SynologyClient)
    client.has_docker = True
    client.get_dsm_update.return_value = DsmUpdateInfo(
        installed_version="7.2.1-69057",
        latest_version="7.2.2-72806",
        update_available=True,
        release_notes="Bug fixes",
    )
    client.get_packages.return_value = [
        PackageInfo(
            package_id="HyperBackup",
            display_name="Hyper Backup",
            installed_version="4.1.0-3735",
            latest_version="4.1.1-3740",
            update_available=True,
            changelog="<h4>Bug fixes</h4>",
            is_running=True,
        ),
    ]
    client.get_containers.return_value = [
        ContainerInfo(
            name="homeassistant",
            display_name="Homeassistant",
            image="ghcr.io/home-assistant/home-assistant:2024.1",
            installed_version="2024.1",
            latest_version="2024.1",
            update_available=False,
            status="running",
            project_name="ha",
        ),
    ]
    client.get_projects.return_value = [
        ProjectInfo(
            project_id="1",
            name="ha",
            display_name="Ha",
            status="running",
        ),
    ]
    client.get_tasks.return_value = []
    client.group_container_updates = SynologyClient.group_container_updates
    return client


async def test_coordinator_fetches_all_sources(hass: HomeAssistant, mock_client) -> None:
    """Test that coordinator fetches DSM, packages, and containers."""
    coordinator = SynologyManagerCoordinator(hass, mock_client, "Test Nas")
    await coordinator.async_refresh()

    assert coordinator.data["dsm"].installed_version == "7.2.1-69057"
    assert coordinator.data["dsm"].update_available is True
    assert len(coordinator.data["packages"]) == 1
    assert coordinator.data["packages"][0].package_id == "HyperBackup"
    assert len(coordinator.data["project_updates"]) == 1
    assert coordinator.data["project_updates"][0].project_name == "ha"
    assert len(coordinator.data["standalone_containers"]) == 0


async def test_coordinator_dsm_failure_preserves_other_data(
    hass: HomeAssistant, mock_client
) -> None:
    """Test that DSM failure doesn't block packages and containers."""
    mock_client.get_dsm_update.side_effect = Exception("DSM API down")

    coordinator = SynologyManagerCoordinator(hass, mock_client, "Test Nas")
    await coordinator.async_refresh()

    assert coordinator.data["dsm"] is None
    assert len(coordinator.data["packages"]) == 1
    assert len(coordinator.data["project_updates"]) == 1


async def test_coordinator_packages_failure_preserves_other_data(
    hass: HomeAssistant, mock_client
) -> None:
    """Test that package failure doesn't block DSM and containers."""
    mock_client.get_packages.side_effect = Exception("Package API down")

    coordinator = SynologyManagerCoordinator(hass, mock_client, "Test Nas")
    await coordinator.async_refresh()

    assert coordinator.data["dsm"] is not None
    assert coordinator.data["packages"] == []
    assert len(coordinator.data["project_updates"]) == 1


async def test_coordinator_does_not_retry_itself(hass: HomeAssistant, mock_client) -> None:
    """Reconnect and retry live in the transport only; a failure here is final."""
    mock_client.get_dsm_update.side_effect = [Exception("down"), None]

    coordinator = SynologyManagerCoordinator(hass, mock_client, "Test Nas")
    await coordinator.async_refresh()

    assert coordinator.data["dsm"] is None
    assert mock_client.get_dsm_update.await_count == 1
    assert "dsm" in coordinator.data["failed_sources"]


async def test_permission_denied_raises_and_clears_repair_issue(
    hass: HomeAssistant, mock_client
) -> None:
    """DSM error 105 means the synology_dsm account is not an admin: say so in Repairs."""
    entry = MockConfigEntry(domain=DOMAIN, title="Synology Manager (NAS)")
    entry.add_to_hass(hass)
    mock_client.get_packages.side_effect = SynologyPermissionError("SYNO.Core.Package", "list", 105)
    coordinator = SynologyManagerCoordinator(hass, mock_client, "Test Nas")
    coordinator.config_entry = entry
    issue_id = f"not_admin_{entry.entry_id}"

    await coordinator.async_refresh()
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is not None

    mock_client.get_packages.side_effect = None
    await coordinator.async_refresh()
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None


async def test_coordinator_all_fail_raises(hass: HomeAssistant, mock_client) -> None:
    """Test that coordinator raises UpdateFailed when all sources fail."""
    mock_client.get_dsm_update.side_effect = Exception("DSM down")
    mock_client.get_packages.side_effect = Exception("Packages down")
    mock_client.get_containers.side_effect = Exception("Docker down")
    mock_client.get_projects.side_effect = Exception("Projects down")
    mock_client.get_tasks.side_effect = Exception("Tasks down")

    coordinator = SynologyManagerCoordinator(hass, mock_client, "Test Nas")
    await coordinator.async_refresh()
    assert isinstance(coordinator.last_exception, UpdateFailed)


async def test_all_fail_raises_without_container_manager(hass: HomeAssistant, mock_client) -> None:
    """Synology DSM entry unloaded: the Docker sources look empty, but that is no data."""
    mock_client.has_docker = False
    mock_client.get_dsm_update.side_effect = Exception("not loaded")
    mock_client.get_packages.side_effect = Exception("not loaded")
    mock_client.get_containers.return_value = []
    mock_client.get_projects.return_value = []
    mock_client.get_tasks.side_effect = Exception("not loaded")

    coordinator = SynologyManagerCoordinator(hass, mock_client, "Test Nas")
    await coordinator.async_refresh()

    assert isinstance(coordinator.last_exception, UpdateFailed)


async def test_api_table_refreshed_while_container_manager_is_missing(
    hass: HomeAssistant, mock_client
) -> None:
    """Container Manager installed while HA runs: the next poll finds it."""
    mock_client.has_docker = False
    mock_client.refresh_available_apis.side_effect = Exception("busy")

    coordinator = SynologyManagerCoordinator(hass, mock_client, "Test Nas")
    await coordinator.async_refresh()

    mock_client.refresh_available_apis.assert_awaited_once()
    assert coordinator.last_update_success


async def test_api_table_not_refreshed_when_container_manager_is_known(
    hass: HomeAssistant, mock_client
) -> None:
    coordinator = SynologyManagerCoordinator(hass, mock_client, "Test Nas")
    await coordinator.async_refresh()

    mock_client.refresh_available_apis.assert_not_awaited()
