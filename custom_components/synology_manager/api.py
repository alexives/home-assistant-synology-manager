"""The one path from Synology Manager to the NAS.

Every NAS call goes through ``SynologyTransport.read()`` or ``write()`` (or
``compound()``, which sends a ``SYNO.Entry.Request``). Reads are also sent
again after a timeout; writes are not, since DSM may have done the work. It reuses the
connection of the core ``synology_dsm`` config entry this entry is bound to
(its ``SynoApi`` and the ``py-synologydsm-api`` ``SynologyDSM`` session), and
it holds the only reconnect logic: on a lost session it logs in again through
``SynoApi.async_login()`` (shared with the core integration, and run once for
concurrent callers) and retries the request once. No other module may send
NAS requests; ``tests/test_transport_boundary.py`` enforces that.
"""

from __future__ import annotations

import json
import logging
from typing import Any

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from synology_dsm.exceptions import (
    SynologyDSMAPIErrorException,
    SynologyDSMException,
    SynologyDSMNotLoggedInException,
    SynologyDSMRequestException,
)

_LOGGER = logging.getLogger(__name__)


# DSM session errors: 106 session timeout, 107 session interrupted by a
# duplicate login, 119 SID not found. All mean "log in again".
SESSION_ERROR_CODES = frozenset({106, 107, 119})
PERMISSION_DENIED_CODE = 105


class SynologyConnectionError(Exception):
    """The NAS, or the synology_dsm entry that connects to it, is not reachable."""


class SynologyApiError(Exception):
    """DSM answered a request with an error code.

    ``error_code`` and ``error_message`` keep the shape the rest of the
    integration (``_err_detail``) already reads; ``details`` is DSM's
    ``errors`` payload (e.g. which parameter it rejected).
    """

    def __init__(self, api: str, method: str, code: int | None, details: Any = None) -> None:
        self.api = api
        self.method = method
        self.error_code = code
        self.details = details
        self.error_message = f"{api} {method} failed" + (f": {details}" if details else "")
        super().__init__(self.error_message)


class SynologyPermissionError(SynologyApiError):
    """DSM error 105: the synology_dsm account is not an administrator."""


def _error_info(err: SynologyDSMException) -> tuple[int | None, Any]:
    """Code and DSM ``errors`` payload of a py-synologydsm-api exception."""
    info = err.args[0] if err.args and isinstance(err.args[0], dict) else {}
    return info.get("code"), info.get("details")


def _is_session_error(err: Exception) -> bool:
    if isinstance(err, SynologyDSMNotLoggedInException):
        return True
    if isinstance(err, SynologyDSMException):
        code, _ = _error_info(err)
        return code in SESSION_ERROR_CODES
    return False


def compound_params(requests: list[dict[str, Any]], *, sequential: bool = False) -> dict[str, str]:
    """Form fields of a ``SYNO.Entry.Request`` holding ``requests``.

    ``sequential`` runs them in order and stops at the first failure, as
    Package Center's wizard sends them.
    """
    params = {"compound": json.dumps(requests)}
    if sequential:
        params = {"mode": "sequential", "stop_when_error": "true", **params}
    return params


def _lost_session(results: list[dict[str, Any]]) -> bool:
    """True when the first failed inner result is a session error and none before it ran."""
    for result in results:
        if result.get("success"):
            return False
        return (result.get("error") or {}).get("code") in SESSION_ERROR_CODES
    return False


def encode_params(params: dict[str, Any], *, json_values: bool = False) -> dict[str, str]:
    """Encode request parameters the way DSM expects them.

    Default: drop ``None``, booleans as ``"true"``/``"false"`` (what DSM
    expects and what synology-api sent), lists and dicts as JSON, everything
    else as ``str``. With ``json_values`` every value is JSON-encoded, as
    DSM's own UI does for ``SYNO.Core.Package.Installation`` writes (bare
    strings fail there with error 120 reason "type").
    """
    encoded: dict[str, str] = {}
    for key, value in params.items():
        if json_values:
            encoded[key] = json.dumps(value)
        elif value is None:
            continue
        elif isinstance(value, bool):
            encoded[key] = "true" if value else "false"
        elif isinstance(value, (list, dict)):
            encoded[key] = json.dumps(value)
        else:
            encoded[key] = str(value)
    return encoded


class SynologyTransport:
    """Sends every NAS request through the bound synology_dsm entry's session."""

    def __init__(self, hass: HomeAssistant, dsm_entry_id: str) -> None:
        self._hass = hass
        self._dsm_entry_id = dsm_entry_id

    @property
    def dsm_entry_id(self) -> str:
        return self._dsm_entry_id

    def _syno_api(self) -> Any:
        """The synology_dsm entry's SynoApi, looked up per request.

        Looked up every time, not cached: when the core entry reloads it gets
        a new SynoApi (and session), and this entry follows it without its
        own reload. While the core entry is not loaded, requests fail with
        SynologyConnectionError and the coordinator marks entities
        unavailable until it is back.
        """
        entry = self._hass.config_entries.async_get_entry(self._dsm_entry_id)
        if entry is None:
            raise SynologyConnectionError("The Synology DSM integration entry was removed")
        if entry.state is not ConfigEntryState.LOADED:
            raise SynologyConnectionError(
                f"The Synology DSM integration entry is not loaded ({entry.state.value})"
            )
        return entry.runtime_data.api

    @property
    def available_apis(self) -> dict[str, Any]:
        """The API table the NAS reported to the synology_dsm session."""
        try:
            return self._syno_api().dsm.apis
        except SynologyConnectionError:
            return {}

    @property
    def configuration_url(self) -> str | None:
        """URL of the DSM web UI, from the synology_dsm entry's settings."""
        entry = self._hass.config_entries.async_get_entry(self._dsm_entry_id)
        if entry is None:
            return None
        scheme = "https" if entry.data.get("ssl") else "http"
        return f"{scheme}://{entry.data.get('host')}:{entry.data.get('port')}"

    async def read(
        self,
        api: str,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        version: int | None = None,
    ) -> dict[str, Any]:
        """Send a request that changes nothing on the NAS.

        On a lost session it logs in again and sends once more; after a
        timeout or a dropped connection it also sends once more.
        """
        return await self._request(api, method, params, version=version, resend_on_failure=True)

    async def write(
        self,
        api: str,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        version: int | None = None,
        post: bool = False,
        json_values: bool = False,
        raise_on_error: bool = True,
    ) -> dict[str, Any]:
        """Send a request that may change something on the NAS.

        On a lost session it logs in again and sends once more: DSM refused
        the request before doing anything. A timeout or a dropped connection
        goes to the caller, since DSM may already have done the work. Many
        DSM writes are GETs (task run, package start, container create), so
        this is about what the request does, not its HTTP method.

        ``post`` sends a form POST, which some DSM write methods need. With
        ``raise_on_error=False`` a DSM error comes back as DSM's own
        ``{"success": false, "error": {"code", "errors"}}`` body, for callers
        that read the error payload (the pre-upgrade check's 4526).
        """
        return await self._request(
            api,
            method,
            params,
            version=version,
            post=post,
            json_values=json_values,
            raise_on_error=raise_on_error,
        )

    async def _request(
        self,
        api: str,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        version: int | None = None,
        post: bool = False,
        json_values: bool = False,
        raise_on_error: bool = True,
        resend_on_failure: bool = False,
    ) -> dict[str, Any]:
        """``version`` pins the API version (default: the highest the NAS offers)."""
        encoded = encode_params(params or {}, json_values=json_values)
        try:
            return await self._send_logged_in(api, method, encoded, version, post, raise_on_error)
        except SynologyDSMRequestException as err:
            # A timeout or dropped connection. A read is safe to send again; a
            # write may have reached the NAS, so its caller decides.
            if not resend_on_failure:
                raise
            _LOGGER.debug("%s %s: request failed (%s), sending it again", api, method, err)
        return await self._send_logged_in(api, method, encoded, version, post, raise_on_error)

    async def _send_logged_in(
        self,
        api: str,
        method: str,
        encoded: dict[str, str],
        version: int | None,
        post: bool,
        raise_on_error: bool,
    ) -> dict[str, Any]:
        """Send; on a lost session, log in again and send once more."""
        try:
            return await self._send(api, method, encoded, version, post, raise_on_error)
        except Exception as err:
            if not _is_session_error(err):
                raise
            _LOGGER.debug("%s %s: session lost (%s), logging in again", api, method, err)
        await self._login()
        return await self._send(api, method, encoded, version, post, raise_on_error)

    async def refresh_apis(self) -> None:
        """Read the NAS's API table again.

        py-synologydsm-api reads it once per connection and keeps it, also
        across logins, so an API added later (Container Manager installed
        while Home Assistant runs) would stay unknown until a reload.
        """
        answer = await self.read("SYNO.API.Info", "query", {"query": "all"})
        apis = answer.get("data")
        if isinstance(apis, dict) and apis:
            self._syno_api().dsm._apis = apis

    async def compound(
        self, requests: list[dict[str, Any]], *, sequential: bool = False
    ) -> list[dict[str, Any]]:
        """Send requests in one ``SYNO.Entry.Request`` call; return one result each.

        DSM answers the outer request with success even when the session is
        gone: the session error (119) is only inside each inner result, so
        ``read()``/``write()`` can't see it (verified live: Container Manager's status
        check failed with 119 until something else logged in). When the first
        failed inner request has a session error and none before it
        succeeded, nothing ran on the NAS, so this logs in again and sends the
        whole compound once more. Other inner failures are the caller's.
        """
        params = compound_params(requests, sequential=sequential)
        results = await self._compound_once(params)
        if not _lost_session(results):
            return results
        _LOGGER.debug("compound request: session lost, logging in again")
        await self._login()
        return await self._compound_once(params)

    async def _compound_once(self, params: dict[str, str]) -> list[dict[str, Any]]:
        outer = await self._request("SYNO.Entry.Request", "request", params, version=1, post=True)
        return list((outer.get("data") or {}).get("result") or [])

    async def _login(self) -> None:
        try:
            await self._syno_api().async_login()
        except SynologyConnectionError:
            raise
        except Exception as err:
            raise SynologyConnectionError(f"Login to the NAS failed: {err}") from err

    async def _send(
        self,
        api: str,
        method: str,
        params: dict[str, str],
        version: int | None,
        post: bool,
        raise_on_error: bool,
    ) -> dict[str, Any]:
        dsm = self._syno_api().dsm
        kwargs: dict[str, Any] = {}
        if version is not None:
            kwargs["max_version"] = version
        # DSM checks the CSRF token of a session that asked for one; the
        # header is what DSM's own UI sends.
        token = getattr(dsm, "_syno_token", None)
        if token:
            kwargs["headers"] = {"X-SYNO-TOKEN": token}
        send = dsm.post if post else dsm.get
        try:
            response = await send(api, method, dict(params), **kwargs)
        except SynologyDSMAPIErrorException as err:
            code, details = _error_info(err)
            if code in SESSION_ERROR_CODES:
                raise
            if not raise_on_error:
                return {"success": False, "error": {"code": code, "errors": details}}
            error_cls = (
                SynologyPermissionError if code == PERMISSION_DENIED_CODE else SynologyApiError
            )
            raise error_cls(api, method, code, details) from err
        if not isinstance(response, dict):
            raise SynologyApiError(api, method, None, f"unexpected response: {response!r}"[:200])
        return response
