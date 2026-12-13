"""Tests for the one transport: encoding, and the only reconnect-and-retry logic."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from synology_dsm.exceptions import (
    SynologyDSMAPIErrorException,
    SynologyDSMNotLoggedInException,
    SynologyDSMRequestException,
)

from custom_components.synology_manager.api import (
    SynologyApiError,
    SynologyConnectionError,
    SynologyPermissionError,
    SynologyTransport,
    encode_params,
)

OK = {"success": True, "data": {"ok": 1}}


def make_dsm(get=None, post=None, token=None):
    dsm = SimpleNamespace(
        get=AsyncMock(side_effect=get) if isinstance(get, list) else AsyncMock(return_value=get),
        post=AsyncMock(side_effect=post)
        if isinstance(post, list)
        else AsyncMock(return_value=post),
        apis={"SYNO.Docker.Container": {"maxVersion": 1}},
        _syno_token=token,
    )
    return dsm


def bind(hass: HomeAssistant, dsm, state=ConfigEntryState.LOADED):
    """Bind a transport to a stand-in synology_dsm entry whose runtime_data.api wraps ``dsm``.

    A stand-in rather than a MockConfigEntry: a real synology_dsm entry would
    make Home Assistant load the core integration at teardown.
    """
    syno_api = SimpleNamespace(dsm=dsm, async_login=AsyncMock())
    entry = SimpleNamespace(
        entry_id="dsm-entry",
        state=state,
        data={"host": "nas.local", "port": 5001, "ssl": True},
        runtime_data=SimpleNamespace(api=syno_api),
    )
    entries = {entry.entry_id: entry}
    hass.config_entries.async_get_entry = entries.get
    return SynologyTransport(hass, entry.entry_id), syno_api


class TestEncodeParams:
    def test_default_encoding(self):
        assert encode_params(
            {"a": True, "b": False, "c": None, "d": [1, "x"], "e": {"k": 1}, "f": 5, "g": "s"}
        ) == {"a": "true", "b": "false", "d": '[1, "x"]', "e": '{"k": 1}', "f": "5", "g": "s"}

    def test_json_values_encodes_everything(self):
        assert encode_params({"a": True, "s": "x", "n": None}, json_values=True) == {
            "a": "true",
            "s": '"x"',
            "n": "null",
        }


async def test_get_request_passes_version_and_encoded_params(hass: HomeAssistant):
    dsm = make_dsm(get=OK)
    transport, _ = bind(hass, dsm)
    assert await transport.write("SYNO.X", "list", {"on": True}, version=2) == OK
    dsm.get.assert_awaited_once_with("SYNO.X", "list", {"on": "true"}, max_version=2)
    dsm.post.assert_not_awaited()


async def test_post_request_sends_token_header_when_session_has_one(hass: HomeAssistant):
    dsm = make_dsm(post=OK, token="tok")
    transport, _ = bind(hass, dsm)
    await transport.write("SYNO.X", "start", {}, post=True)
    dsm.post.assert_awaited_once_with("SYNO.X", "start", {}, headers={"X-SYNO-TOKEN": "tok"})


@pytest.mark.parametrize(
    "first_error",
    [
        SynologyDSMNotLoggedInException(),
        SynologyDSMAPIErrorException("SYNO.X", 119, None),
        SynologyDSMAPIErrorException("SYNO.X", 106, None),
        SynologyDSMAPIErrorException("SYNO.X", 107, None),
    ],
    ids=["not-logged-in", "119", "106", "107"],
)
async def test_lost_session_logs_in_again_and_retries_once(hass: HomeAssistant, first_error):
    dsm = make_dsm(get=[first_error, OK])
    transport, syno_api = bind(hass, dsm)
    assert await transport.write("SYNO.X", "list") == OK
    syno_api.async_login.assert_awaited_once()
    assert dsm.get.await_count == 2


async def test_second_session_failure_is_raised(hass: HomeAssistant):
    dsm = make_dsm(get=[SynologyDSMNotLoggedInException(), SynologyDSMNotLoggedInException()])
    transport, syno_api = bind(hass, dsm)
    with pytest.raises(SynologyDSMNotLoggedInException):
        await transport.write("SYNO.X", "list")
    syno_api.async_login.assert_awaited_once()


async def test_failed_login_is_a_connection_error(hass: HomeAssistant):
    dsm = make_dsm(get=[SynologyDSMNotLoggedInException()])
    transport, syno_api = bind(hass, dsm)
    syno_api.async_login.side_effect = SynologyDSMRequestException(OSError("down"))
    with pytest.raises(SynologyConnectionError, match="Login to the NAS failed"):
        await transport.write("SYNO.X", "list")


async def test_other_errors_are_not_retried(hass: HomeAssistant):
    dsm = make_dsm(get=[SynologyDSMAPIErrorException("SYNO.X", 120, {"name": "id"})])
    transport, syno_api = bind(hass, dsm)
    with pytest.raises(SynologyApiError) as raised:
        await transport.write("SYNO.X", "list")
    assert raised.value.error_code == 120
    assert raised.value.details == {"name": "id"}
    syno_api.async_login.assert_not_awaited()
    assert dsm.get.await_count == 1


async def test_a_failed_read_is_sent_once_more(hass: HomeAssistant):
    """A timeout or reset on a GET: send it again, without logging in."""
    dsm = make_dsm(get=[SynologyDSMRequestException(OSError("reset")), OK])
    transport, syno_api = bind(hass, dsm)
    assert await transport.read("SYNO.X", "list") == OK
    assert dsm.get.await_count == 2
    syno_api.async_login.assert_not_awaited()


async def test_a_read_that_fails_twice_raises(hass: HomeAssistant):
    error = SynologyDSMRequestException(OSError("reset"))
    dsm = make_dsm(get=[error, error])
    transport, _ = bind(hass, dsm)
    with pytest.raises(SynologyDSMRequestException):
        await transport.read("SYNO.X", "list")
    assert dsm.get.await_count == 2


async def test_a_failed_get_write_is_not_sent_again(hass: HomeAssistant):
    """Task Run is a GET: a lost answer after DSM started the task must not run it twice."""
    dsm = make_dsm(get=[SynologyDSMRequestException(TimeoutError()), OK])
    transport, syno_api = bind(hass, dsm)
    with pytest.raises(SynologyDSMRequestException):
        await transport.write("SYNO.Core.TaskScheduler", "run", {"tasks": "[]"}, version=2)
    dsm.get.assert_awaited_once()
    syno_api.async_login.assert_not_awaited()


async def test_a_failed_write_is_not_sent_again(hass: HomeAssistant):
    """A write may have reached the NAS before the connection failed."""
    dsm = make_dsm(post=[SynologyDSMRequestException(OSError("reset")), OK])
    transport, syno_api = bind(hass, dsm)
    with pytest.raises(SynologyDSMRequestException):
        await transport.write("SYNO.X", "start", post=True)
    dsm.post.assert_awaited_once()
    syno_api.async_login.assert_not_awaited()


async def test_refresh_apis_reads_the_api_table_again(hass: HomeAssistant):
    table = {"SYNO.API.Auth": {"maxVersion": 7}, "SYNO.Docker.Container": {"maxVersion": 1}}
    dsm = make_dsm(get={"success": True, "data": table})
    dsm.apis = {"SYNO.API.Auth": {"maxVersion": 7}}
    dsm._apis = dsm.apis
    transport, _ = bind(hass, dsm)

    await transport.refresh_apis()

    assert dsm.get.await_args.args[:2] == ("SYNO.API.Info", "query")
    assert dsm._apis == table


async def test_refresh_apis_keeps_the_table_on_an_empty_answer(hass: HomeAssistant):
    dsm = make_dsm(get={"success": True, "data": {}})
    dsm._apis = {"SYNO.API.Auth": {}}
    transport, _ = bind(hass, dsm)

    await transport.refresh_apis()

    assert dsm._apis == {"SYNO.API.Auth": {}}


async def test_permission_denied_has_its_own_error(hass: HomeAssistant):
    dsm = make_dsm(get=[SynologyDSMAPIErrorException("SYNO.X", 105, None)])
    transport, _ = bind(hass, dsm)
    with pytest.raises(SynologyPermissionError):
        await transport.write("SYNO.X", "list")


async def test_raise_on_error_false_returns_dsm_error_body(hass: HomeAssistant):
    errors = {"uninstall_packages": {"Node.js_v22": ""}}
    dsm = make_dsm(post=[SynologyDSMAPIErrorException("SYNO.X", 4526, errors)])
    transport, _ = bind(hass, dsm)
    result = await transport.write("SYNO.X", "check", post=True, raise_on_error=False)
    assert result == {"success": False, "error": {"code": 4526, "errors": errors}}


async def test_session_error_retries_even_without_raising(hass: HomeAssistant):
    dsm = make_dsm(post=[SynologyDSMAPIErrorException("SYNO.X", 119, None), OK])
    transport, syno_api = bind(hass, dsm)
    assert await transport.write("SYNO.X", "check", post=True, raise_on_error=False) == OK
    syno_api.async_login.assert_awaited_once()


async def test_unloaded_synology_dsm_entry_is_a_connection_error(hass: HomeAssistant):
    transport, _ = bind(hass, make_dsm(get=OK), state=ConfigEntryState.SETUP_RETRY)
    with pytest.raises(SynologyConnectionError, match="not loaded"):
        await transport.write("SYNO.X", "list")
    assert transport.available_apis == {}


async def test_removed_synology_dsm_entry_is_a_connection_error(hass: HomeAssistant):
    hass.config_entries.async_get_entry = {}.get
    transport = SynologyTransport(hass, "gone")
    with pytest.raises(SynologyConnectionError, match="removed"):
        await transport.write("SYNO.X", "list")
    assert transport.configuration_url is None


async def test_follows_a_reloaded_synology_dsm_entry(hass: HomeAssistant):
    """After the core entry reloads, requests use its new SynoApi."""
    old = make_dsm(get=OK)
    transport, _ = bind(hass, old)
    entry = hass.config_entries.async_get_entry(transport.dsm_entry_id)
    new = make_dsm(get=OK)
    entry.runtime_data = SimpleNamespace(api=SimpleNamespace(dsm=new, async_login=AsyncMock()))
    await transport.write("SYNO.X", "list")
    old.get.assert_not_awaited()
    new.get.assert_awaited_once()


async def test_configuration_url_and_apis(hass: HomeAssistant):
    transport, _ = bind(hass, make_dsm(get=OK))
    assert transport.configuration_url == "https://nas.local:5001"
    assert "SYNO.Docker.Container" in transport.available_apis


async def test_unexpected_response_type_raises(hass: HomeAssistant):
    transport, _ = bind(hass, make_dsm(get="<html>"))
    with pytest.raises(SynologyApiError, match="unexpected response"):
        await transport.write("SYNO.X", "list")


async def test_each_transport_uses_its_own_dsm_entry(hass: HomeAssistant):
    """Two NASes: each entry's requests go to its own Synology DSM session."""
    rio, pecos = make_dsm(get=OK), make_dsm(get=OK)
    entries = {
        name: SimpleNamespace(
            entry_id=name,
            state=ConfigEntryState.LOADED,
            data={},
            runtime_data=SimpleNamespace(api=SimpleNamespace(dsm=dsm, async_login=AsyncMock())),
        )
        for name, dsm in (("rio", rio), ("pecos", pecos))
    }
    hass.config_entries.async_get_entry = entries.get

    await SynologyTransport(hass, "pecos").read("SYNO.X", "list")

    pecos.get.assert_awaited_once()
    rio.get.assert_not_awaited()


def compound_answer(*results):
    """DSM's SYNO.Entry.Request answer: success outside, one result per request inside."""
    return {"success": True, "data": {"result": list(results)}}


LOST = {"api": "SYNO.Core.Package", "success": False, "error": {"code": 119}}
DONE = {"api": "SYNO.Core.Package", "success": True, "data": {"packages": []}}
REQUESTS = [{"api": "SYNO.Core.Package", "method": "list", "version": 2}]


async def test_compound_logs_in_again_on_an_inner_session_error(hass: HomeAssistant):
    """DSM reports a lost session only inside the compound result; log in and resend."""
    dsm = make_dsm(post=[compound_answer(LOST), compound_answer(DONE)])
    transport, syno_api = bind(hass, dsm)

    assert await transport.compound(REQUESTS) == [DONE]

    syno_api.async_login.assert_awaited_once()
    assert dsm.post.await_count == 2
    api, method, params = dsm.post.await_args.args
    assert (api, method) == ("SYNO.Entry.Request", "request")
    assert json.loads(params["compound"]) == REQUESTS
    assert dsm.post.await_args.kwargs["max_version"] == 1


async def test_compound_sequential_sends_stop_when_error(hass: HomeAssistant):
    dsm = make_dsm(post=compound_answer(DONE))
    transport, _ = bind(hass, dsm)

    await transport.compound(REQUESTS, sequential=True)

    params = dsm.post.await_args.args[2]
    assert params["mode"] == "sequential"
    assert params["stop_when_error"] == "true"


async def test_compound_does_not_resend_after_an_inner_request_ran(hass: HomeAssistant):
    """A session error after a request that succeeded: resending would repeat that request."""
    answer = compound_answer(DONE, LOST)
    dsm = make_dsm(post=answer)
    transport, syno_api = bind(hass, dsm)

    assert await transport.compound(REQUESTS * 2, sequential=True) == [DONE, LOST]

    syno_api.async_login.assert_not_awaited()
    dsm.post.assert_awaited_once()


async def test_compound_returns_other_inner_errors_unchanged(hass: HomeAssistant):
    failed = {"api": "SYNO.Docker.Project", "success": False, "error": {"code": 2001}}
    dsm = make_dsm(post=compound_answer(failed))
    transport, syno_api = bind(hass, dsm)

    assert await transport.compound(REQUESTS) == [failed]
    syno_api.async_login.assert_not_awaited()


async def test_compound_session_error_after_login_is_returned(hass: HomeAssistant):
    """Only one login and resend; a second lost session goes back to the caller."""
    dsm = make_dsm(post=[compound_answer(LOST), compound_answer(LOST)])
    transport, syno_api = bind(hass, dsm)

    assert await transport.compound(REQUESTS) == [LOST]
    syno_api.async_login.assert_awaited_once()
    assert dsm.post.await_count == 2


async def test_a_read_logs_in_again_after_a_lost_session(hass: HomeAssistant):
    dsm = make_dsm(get=[SynologyDSMAPIErrorException("SYNO.X", 119, None), OK])
    transport, syno_api = bind(hass, dsm)
    assert await transport.read("SYNO.X", "list") == OK
    syno_api.async_login.assert_awaited_once()


async def test_a_write_logs_in_again_after_a_lost_session(hass: HomeAssistant):
    """DSM refused the request before doing anything, so sending it again is safe."""
    dsm = make_dsm(get=[SynologyDSMAPIErrorException("SYNO.X", 119, None), OK])
    transport, syno_api = bind(hass, dsm)
    assert await transport.write("SYNO.Core.TaskScheduler", "run") == OK
    syno_api.async_login.assert_awaited_once()
    assert dsm.get.await_count == 2
