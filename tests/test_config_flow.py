"""Tests for the Synology Manager config flow (pick a Synology DSM entry, discovery)."""

from ipaddress import ip_address
from unittest.mock import patch

from homeassistant import config_entries
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import CoreState, HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers.service_info.zeroconf import ZeroconfServiceInfo
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.synology_manager.const import CONF_DSM_ENTRY_ID, CONF_NAME_PREFIX, DOMAIN


async def _start(hass: HomeAssistant):
    return await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )


async def test_form_creates_entry_bound_to_the_dsm_entry(hass: HomeAssistant, dsm_entry) -> None:
    result = await _start(hass)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_DSM_ENTRY_ID: dsm_entry.entry_id, CONF_NAME_PREFIX: "Rio Grande"},
    )

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Synology Manager (Rio Grande)"
    assert result["data"] == {CONF_DSM_ENTRY_ID: dsm_entry.entry_id, CONF_NAME_PREFIX: "Rio Grande"}
    assert result["result"].unique_id == dsm_entry.unique_id
    assert result["result"].version == 2


async def test_aborts_without_a_loaded_dsm_entry(hass: HomeAssistant, dsm_entry) -> None:
    dsm_entry.mock_state(hass, ConfigEntryState.SETUP_RETRY)

    result = await _start(hass)

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "no_synology_dsm"


async def test_already_configured(hass: HomeAssistant, dsm_entry) -> None:
    MockConfigEntry(
        domain=DOMAIN,
        version=2,
        unique_id=dsm_entry.unique_id,
        data={CONF_DSM_ENTRY_ID: dsm_entry.entry_id},
    ).add_to_hass(hass)

    result = await _start(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_DSM_ENTRY_ID: dsm_entry.entry_id, CONF_NAME_PREFIX: "Synology"},
    )

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


ZEROCONF_NAS = ZeroconfServiceInfo(
    ip_address=ip_address("192.168.1.100"),
    ip_addresses=[ip_address("192.168.1.100")],
    hostname="rio-grande.local.",
    name="rio-grande._http._tcp.local.",
    port=5000,
    type="_http._tcp.local.",
    properties={"vendor": "synology", "mac_address": "00:11:32:AA:BB:CC"},
)


async def test_zeroconf_offers_a_nas_with_a_dsm_entry(hass: HomeAssistant, dsm_entry) -> None:
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_ZEROCONF}, data=ZEROCONF_NAS
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "discovery_confirm"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_NAME_PREFIX: "Rio Grande"}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_DSM_ENTRY_ID] == dsm_entry.entry_id


async def test_zeroconf_matches_by_mac_when_the_host_differs(
    hass: HomeAssistant, dsm_entry
) -> None:
    hass.config_entries.async_update_entry(
        dsm_entry, data={**dsm_entry.data, "host": "nas.lan", "mac": ["00-11-32-aa-bb-cc"]}
    )
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_ZEROCONF}, data=ZEROCONF_NAS
    )
    assert result["step_id"] == "discovery_confirm"


async def test_zeroconf_ignores_a_nas_without_a_dsm_entry(hass: HomeAssistant, dsm_entry) -> None:
    other = ZeroconfServiceInfo(
        ip_address=ip_address("10.0.0.9"),
        ip_addresses=[ip_address("10.0.0.9")],
        hostname="other.local.",
        name="other._http._tcp.local.",
        port=5000,
        type="_http._tcp.local.",
        properties={"vendor": "synology", "mac_address": "00:11:32:00:00:01"},
    )
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_ZEROCONF}, data=other
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "no_synology_dsm"


async def test_integration_discovery_offers_unbound_dsm_entry(
    hass: HomeAssistant, dsm_entry
) -> None:
    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": config_entries.SOURCE_INTEGRATION_DISCOVERY},
        data={CONF_DSM_ENTRY_ID: dsm_entry.entry_id},
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "discovery_confirm"
    assert result["description_placeholders"] == {"name": "Rio Grande"}


async def test_discovery_defers_to_repairs_while_an_old_entry_is_unbound(
    hass: HomeAssistant, dsm_entry
) -> None:
    MockConfigEntry(
        domain=DOMAIN, version=2, unique_id="old", data={CONF_DSM_ENTRY_ID: None, "host": "x"}
    ).add_to_hass(hass)
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_ZEROCONF}, data=ZEROCONF_NAS
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "finish_repair"


async def test_startup_offers_each_unbound_dsm_entry(hass: HomeAssistant, dsm_entry) -> None:
    """Loading the integration starts a discovery flow per Synology DSM entry without one."""
    from custom_components.synology_manager import async_setup

    hass.set_state(CoreState.running)
    with patch(
        "custom_components.synology_manager.discovery_flow.async_create_flow"
    ) as create_flow:
        assert await async_setup(hass, {})

    create_flow.assert_called_once()
    assert create_flow.call_args.kwargs["data"] == {CONF_DSM_ENTRY_ID: dsm_entry.entry_id}


async def test_two_nases_each_get_their_own_entry(hass: HomeAssistant, dsm_entry) -> None:
    """Each Synology DSM entry can back one Synology Manager entry; they don't collide."""
    from tests.conftest import FAKE_DSM_DOMAIN

    second = MockConfigEntry(
        domain=FAKE_DSM_DOMAIN,
        title="Pecos",
        unique_id="2020XYZ999",
        data={"host": "192.168.1.101", "port": 5001, "ssl": True},
        state=ConfigEntryState.LOADED,
    )
    second.add_to_hass(hass)
    try:
        first = await _start(hass)
        first = await hass.config_entries.flow.async_configure(
            first["flow_id"], {CONF_DSM_ENTRY_ID: dsm_entry.entry_id, CONF_NAME_PREFIX: "Rio"}
        )
        assert first["type"] is FlowResultType.CREATE_ENTRY

        # The form now preselects the NAS that has no Synology Manager entry yet.
        form = await _start(hass)
        schema = form["data_schema"].schema
        default = next(k for k in schema if k == CONF_DSM_ENTRY_ID).default()
        assert default == second.entry_id
        result = await hass.config_entries.flow.async_configure(
            form["flow_id"], {CONF_DSM_ENTRY_ID: second.entry_id, CONF_NAME_PREFIX: "Pecos"}
        )
        assert result.get("reason") is None
        assert result["type"] is FlowResultType.CREATE_ENTRY
        assert result["data"][CONF_DSM_ENTRY_ID] == second.entry_id
        assert result["result"].unique_id == "2020XYZ999"

        # A zeroconf announcement for the second NAS now finds it configured.
        pecos = ZeroconfServiceInfo(
            ip_address=ip_address("192.168.1.101"),
            ip_addresses=[ip_address("192.168.1.101")],
            hostname="pecos.local.",
            name="pecos._http._tcp.local.",
            port=5000,
            type="_http._tcp.local.",
            properties={"vendor": "synology", "mac_address": "00:11:32:00:00:02"},
        )
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_ZEROCONF}, data=pecos
        )
        assert result["reason"] == "already_configured"
    finally:
        second.mock_state(hass, ConfigEntryState.NOT_LOADED)
