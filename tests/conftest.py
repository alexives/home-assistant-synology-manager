"""Shared test fixtures for Synology Manager integration tests."""

import pathlib
import sys
import types
from unittest.mock import AsyncMock, patch

import pytest


def _install_synology_dsm_stub() -> None:
    """Stand in for py-synologydsm-api's exceptions when the library is absent.

    In Home Assistant the core synology_dsm integration ships the library;
    the unit tests only need its exception classes, with the same shape
    (``args[0]`` is the ``{"api", "code", "reason", "details"}`` dict).
    """
    try:
        import synology_dsm.exceptions  # noqa: F401
    except ImportError:
        pass
    else:
        return

    class SynologyDSMException(Exception):
        def __init__(self, api, code, details=None):
            super().__init__({"api": api, "code": code, "reason": "Unknown", "details": details})

    class SynologyDSMNotLoggedInException(SynologyDSMException):
        def __init__(self):
            super().__init__(None, -1, "Not logged in. You have to do login() first.")

    class SynologyDSMRequestException(SynologyDSMException):
        def __init__(self, exception):
            super().__init__(None, -1, f"{exception.__class__.__name__} = {exception}")

    class SynologyDSMAPIErrorException(SynologyDSMException):
        pass

    package = types.ModuleType("synology_dsm")
    exceptions = types.ModuleType("synology_dsm.exceptions")
    for cls in (
        SynologyDSMException,
        SynologyDSMNotLoggedInException,
        SynologyDSMRequestException,
        SynologyDSMAPIErrorException,
    ):
        setattr(exceptions, cls.__name__, cls)
    package.exceptions = exceptions
    sys.modules["synology_dsm"] = package
    sys.modules["synology_dsm.exceptions"] = exceptions


_install_synology_dsm_stub()


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    """Enable custom integrations in all tests."""
    yield


@pytest.fixture(autouse=True)
def fix_custom_components_path():
    """Remove non-existent placeholder paths from custom_components.__path__."""
    import custom_components

    original_path = list(custom_components.__path__)
    real_paths = list(dict.fromkeys(p for p in original_path if pathlib.Path(p).is_dir()))
    custom_components.__path__ = real_paths
    yield
    custom_components.__path__ = original_path


@pytest.fixture(autouse=True)
def mock_process_deps_reqs():
    """Bypass integration dependency loading in tests."""
    with patch(
        "homeassistant.config_entries.async_process_deps_reqs",
        new_callable=AsyncMock,
    ):
        yield


# A test-only domain stands in for the core synology_dsm integration: a
# MockConfigEntry with the real domain makes Home Assistant import the core
# integration (and the real library) at teardown.
FAKE_DSM_DOMAIN = "fake_synology_dsm"
DSM_HOST = "192.168.1.100"


@pytest.fixture
def dsm_entry(hass):
    """A loaded Synology DSM entry that Synology Manager entries bind to."""
    from types import SimpleNamespace

    from homeassistant.config_entries import ConfigEntryState
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    entry = MockConfigEntry(
        domain=FAKE_DSM_DOMAIN,
        title="Rio Grande",
        unique_id="2010ABC123",
        data={"host": DSM_HOST, "port": 5001, "ssl": True},
        state=ConfigEntryState.LOADED,
    )
    entry.add_to_hass(hass)
    entry.runtime_data = SimpleNamespace(api=SimpleNamespace(dsm=None, async_login=AsyncMock()))
    # The manifest depends on synology_dsm; count it as set up so Home
    # Assistant doesn't import the core integration.
    hass.config.components.add("synology_dsm")
    with patch("custom_components.synology_manager.const.SYNOLOGY_DSM_DOMAIN", FAKE_DSM_DOMAIN):
        yield entry
    # The hass fixture unloads loaded entries at teardown, which would look up
    # the test-only domain as an integration.
    entry.mock_state(hass, ConfigEntryState.NOT_LOADED)
