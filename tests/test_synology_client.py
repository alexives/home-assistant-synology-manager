"""Tests for the Synology Manager client (NAS operations over the transport)."""

import contextlib
import json
from datetime import UTC, datetime, timedelta, timezone
from functools import partial
from typing import Any, ClassVar
from unittest.mock import AsyncMock, patch

import pytest
from synology_dsm.exceptions import SynologyDSMException, SynologyDSMRequestException

from custom_components.synology_manager.api import (
    SynologyApiError,
    SynologyPermissionError,
    compound_params,
)
from custom_components.synology_manager.synology_client import (
    DsmUpdateInfo,
    SynologyClient,
    TaskInfo,
    UnmetDependency,
    _err_detail,
    _outdated_dependencies,
    _split_image,
)


class FakeTransport:
    """Stands in for SynologyTransport: answers by (api, method), records each call.

    A route value is a response dict, an exception to raise, a callable
    ``(params, kwargs) -> response``, or a list consumed one item per call.
    """

    def __init__(self, routes: dict | None = None, apis: dict | None = None) -> None:
        self.routes: dict[tuple[str, str], Any] = dict(routes or {})
        self.calls: list[tuple[str, str, dict, dict]] = []
        self.available_apis = apis if apis is not None else {"SYNO.Docker.Container": {}}
        self.configuration_url = "https://nas.local:5001"
        self.kinds: list[tuple[str, str, str]] = []
        self.read = AsyncMock(side_effect=partial(self._sent_as, "read"))
        self.write = AsyncMock(side_effect=partial(self._sent_as, "write"))
        self.compound = AsyncMock(side_effect=self._compound)
        self.refresh_apis = AsyncMock()

    async def _compound(self, requests, *, sequential=False):
        """Like SynologyTransport.compound(), minus the session retry (tested there)."""
        outer = await self._route(
            "SYNO.Entry.Request",
            "request",
            compound_params(requests, sequential=sequential),
            version=1,
            post=True,
        )
        return list((outer.get("data") or {}).get("result") or [])

    async def _sent_as(self, kind, api, method, params=None, **kwargs):
        self.kinds.append((api, method, kind))
        return await self._route(api, method, params, **kwargs)

    def kind(self, api: str, method: str) -> set[str]:
        """How api/method went out: {"read"}, {"write"}, or both."""
        return {k for a, m, k in self.kinds if (a, m) == (api, method)}

    async def _route(self, api, method, params=None, **kwargs):
        self.calls.append((api, method, dict(params or {}), kwargs))
        if (api, method) not in self.routes:
            raise AssertionError(f"unexpected request {api} {method} {params}")
        value = self.routes[(api, method)]
        if isinstance(value, list):
            value = value.pop(0) if len(value) > 1 else value[0]
        if isinstance(value, BaseException):
            raise value
        if callable(value):
            value = value(params or {}, kwargs)
            if isinstance(value, BaseException):
                raise value
        return value

    def sent(self, api: str, method: str) -> list[tuple[dict, dict]]:
        """Params and kwargs of every call to api/method, in order."""
        return [(p, k) for a, m, p, k in self.calls if (a, m) == (api, method)]


def request_error(cause: BaseException) -> SynologyDSMRequestException:
    """A transport failure as py-synologydsm-api raises it (``from`` its cause)."""
    err = SynologyDSMRequestException(cause)
    err.__cause__ = cause
    return err


def ok(data: Any = None) -> dict:
    return {"success": True, "data": {} if data is None else data}


def compound(*results: dict) -> dict:
    """A SYNO.Entry.Request answer holding one result per inner request."""
    return ok({"result": list(results)})


@pytest.fixture(autouse=True)
def no_sleep():
    """Polls sleep between tries; tests don't wait."""
    with patch(
        "custom_components.synology_manager.synology_client.asyncio.sleep", new=AsyncMock()
    ) as sleep:
        yield sleep


def make_client(routes: dict | None = None, **kwargs) -> tuple[SynologyClient, FakeTransport]:
    transport = FakeTransport(routes, **kwargs)
    return SynologyClient(transport), transport


CM_RUNNING = compound(
    {
        "success": True,
        "data": {
            "packages": [
                {"id": "ContainerManager", "additional": {"status": "running", "startable": True}}
            ]
        },
    }
)


def cm_status(status: str) -> dict:
    return compound(
        {
            "success": True,
            "data": {
                "packages": [
                    {"id": "ContainerManager", "additional": {"status": status, "startable": True}}
                ]
            },
        }
    )


class TestErrDetail:
    """Tests for the shared exception-detail extractor."""

    def test_prefers_error_message_when_str_is_empty(self):
        err = Exception("")
        err.error_message = "Preserve for other purpose"
        assert _err_detail(err) == "Preserve for other purpose"

    def test_includes_numeric_dsm_error_code(self):
        err = Exception("")
        err.error_message = "Preserve for other purpose"
        err.error_code = 120
        assert _err_detail(err) == "DSM error 120: Preserve for other purpose"

    def test_falls_back_to_type_name(self):
        assert _err_detail(ValueError()) == "ValueError"

    def test_transport_error_shows_code_and_details(self):
        err = SynologyApiError("SYNO.Core.Package.Control", "stop", 120, {"name": "id"})
        assert _err_detail(err) == (
            "DSM error 120: SYNO.Core.Package.Control stop failed: {'name': 'id'}"
        )

    def test_library_error_shows_code_and_details(self):
        err = SynologyDSMException("SYNO.Core.Package", 120, "bad param")
        assert _err_detail(err) == "DSM error 120: bad param"

    def test_translates_system_not_ready_499_from_library_error(self):
        """A login during DSM boot fails with 499; the popup must say the NAS is not ready."""
        assert "not ready" in _err_detail(SynologyDSMException("SYNO.API.Auth", 499))

    def test_translates_system_upgrading_498_from_error_code(self):
        err = Exception("")
        err.error_code = 498
        assert "not ready" in _err_detail(err)


class TestClientBasics:
    def test_has_docker_follows_the_api_table(self):
        client, transport = make_client()
        assert client.has_docker is True
        transport.available_apis = {}
        assert client.has_docker is False

    def test_configuration_url_comes_from_transport(self):
        client, _ = make_client()
        assert client.configuration_url == "https://nas.local:5001"


class TestDsmUpdate:
    async def test_get_dsm_update_available(self):
        client, transport = make_client(
            {
                ("SYNO.Core.Upgrade.Server", "check"): ok(
                    {
                        "update": {
                            "available": True,
                            "version": "DSM 7.3.2-86009 Update 4",
                            "release_note": "notes",
                        }
                    }
                ),
                ("SYNO.DSM.Info", "getinfo"): ok(
                    {"version_string": "DSM 7.3.2-86009 Update 3", "model": "DS920+", "serial": "X"}
                ),
            }
        )
        info = await client.get_dsm_update()
        assert info == DsmUpdateInfo(
            installed_version="DSM 7.3.2-86009 Update 3",
            latest_version="DSM 7.3.2-86009 Update 4",
            update_available=True,
            release_notes="notes",
            model="DS920+",
            serial="X",
        )
        assert transport.sent("SYNO.DSM.Info", "getinfo")[0][1] == {
            "version": 2,
        }

    async def test_get_dsm_update_not_available(self):
        client, _ = make_client(
            {
                ("SYNO.Core.Upgrade.Server", "check"): ok({"update": {"available": False}}),
                ("SYNO.DSM.Info", "getinfo"): ok({"version_string": "DSM 7.4.1"}),
            }
        )
        info = await client.get_dsm_update()
        assert info.update_available is False
        assert info.latest_version is None
        assert info.installed_version == "DSM 7.4.1"


class TestUpgradeDsm:
    def _routes(self, start):
        return {
            ("SYNO.Core.Upgrade.Server.Download", "start"): ok(),
            ("SYNO.Core.Upgrade.Server.Download", "progress"): [
                ok({"status": "downloading"}),
                ok({"status": "finished"}),
            ],
            ("SYNO.Core.Upgrade", "start"): start,
            ("SYNO.Core.Upgrade.Server", "check"): ok({"update": {"available": True}}),
            ("SYNO.DSM.Info", "getinfo"): ok({"version_string": "DSM 7.3.2"}),
        }

    async def test_downloads_then_installs_with_post(self):
        client, transport = make_client(self._routes(ok()))
        await client.upgrade_dsm()
        params, kwargs = transport.sent("SYNO.Core.Upgrade.Server.Download", "start")[0]
        assert params == {"target": "update", "need_auto_smallupdate": True}
        assert kwargs == {"version": 2, "post": True}
        assert len(transport.sent("SYNO.Core.Upgrade.Server.Download", "progress")) == 2
        params, kwargs = transport.sent("SYNO.Core.Upgrade", "start")[0]
        assert params == {"force": True, "type": "server"}
        assert kwargs == {"version": 1, "post": True}

    async def test_download_failure_raises(self):
        routes = self._routes(ok())
        routes[("SYNO.Core.Upgrade.Server.Download", "progress")] = ok({"status": "failed"})
        client, transport = make_client(routes)
        with pytest.raises(RuntimeError, match="download failed"):
            await client.upgrade_dsm()
        assert not transport.sent("SYNO.Core.Upgrade", "start")

    async def test_connection_loss_on_final_start_with_dark_nas_is_success(self):
        routes = self._routes(request_error(ConnectionResetError("reset")))
        # The probe after the drop finds the NAS gone.
        routes[("SYNO.Core.Upgrade.Server", "check")] = SynologyDSMRequestException(
            OSError("unreachable")
        )
        client, _ = make_client(routes)
        await client.upgrade_dsm()

    async def test_connection_blip_with_healthy_nas_reraises(self):
        routes = self._routes(request_error(ConnectionResetError("reset")))
        client, _ = make_client(routes)
        with pytest.raises(SynologyDSMRequestException):
            await client.upgrade_dsm()

    async def test_drop_with_update_no_longer_pending_is_success(self):
        routes = self._routes(request_error(TimeoutError()))
        routes[("SYNO.Core.Upgrade.Server", "check")] = ok({"update": {"available": False}})
        client, _ = make_client(routes)
        await client.upgrade_dsm()

    async def test_system_not_ready_on_final_start_is_success(self):
        client, _ = make_client(self._routes(SynologyApiError("SYNO.Core.Upgrade", "start", 499)))
        await client.upgrade_dsm()

    async def test_unrelated_error_on_final_start_raises(self):
        client, _ = make_client(self._routes(SynologyApiError("SYNO.Core.Upgrade", "start", 120)))
        with pytest.raises(SynologyApiError):
            await client.upgrade_dsm()


class TestContainerManagerWait:
    BUILD_OK = compound({"success": True, "data": {}})

    def _routes(self, statuses):
        return {
            ("SYNO.Entry.Request", "request"): self._compound_router(statuses),
            ("SYNO.Docker.Container", "list"): ok(
                {
                    "containers": [
                        {
                            "name": "web",
                            "Labels": {"com.docker.compose.project": "site"},
                        }
                    ]
                }
            ),
            ("SYNO.Docker.Project", "list"): ok({"pid-1": {"name": "site"}}),
        }

    def _compound_router(self, statuses):
        queue = list(statuses)

        def route(params, _kwargs):
            inner = json.loads(params["compound"])[0]
            if inner["api"] == "SYNO.Core.Package":
                return queue.pop(0) if len(queue) > 1 else queue[0]
            return self.BUILD_OK

        return route

    async def test_waits_while_container_manager_starts(self, no_sleep):
        client, transport = make_client(self._routes([cm_status("starting"), CM_RUNNING]))
        await client.update_container("web", "ghcr.io/org/site:latest")
        builds = [
            json.loads(p["compound"])[0]
            for p, _ in transport.sent("SYNO.Entry.Request", "request")
            if json.loads(p["compound"])[0]["api"] == "SYNO.Docker.Project"
        ]
        assert [b["method"] for b in builds] == ["build", "build"]
        no_sleep.assert_awaited()

    async def test_stopped_container_manager_raises(self):
        client, _ = make_client(self._routes([cm_status("stop")]))
        with pytest.raises(RuntimeError, match="Container Manager is stop"):
            await client.update_container("web", "ghcr.io/org/site:latest")

    async def test_times_out_when_stuck_starting(self):
        client, _ = make_client(self._routes([cm_status("starting")]))
        with pytest.raises(RuntimeError, match="last status: starting"):
            await client._wait_for_container_manager(attempts=3)

    async def test_status_failure_keeps_polling_then_fails(self):
        client, transport = make_client(self._routes([CM_RUNNING]))
        transport.routes[("SYNO.Entry.Request", "request")] = SynologyApiError(
            "SYNO.Entry.Request", "request", 117
        )
        with pytest.raises(RuntimeError, match="last status: unknown"):
            await client._wait_for_container_manager(attempts=2)

    async def test_proceeds_without_container_manager_package(self):
        no_cm = compound(
            {
                "success": True,
                "data": {"packages": [{"id": "Plex", "additional": {"status": "running"}}]},
            }
        )
        client, _ = make_client(self._routes([no_cm]))
        await client._wait_for_container_manager()


class TestPackages:
    INSTALLED: ClassVar[dict] = ok(
        {
            "packages": [
                {"id": "HybridShare", "name": "Hybrid Share", "version": "1.5.2-1831"},
                {"id": "Plex", "name": "Plex Media Server", "version": "1.40.0-100"},
                {"id": "Node.js_v22", "name": "Node.js v22", "version": "22.1-1"},
            ]
        }
    )
    STATUS = compound(
        {
            "success": True,
            "data": {
                "packages": [
                    {"id": "HybridShare", "additional": {"status": "running", "startable": True}},
                    {"id": "Plex", "additional": {"status": "stop", "startable": True}},
                    {"id": "Node.js_v22", "additional": {"status": "running", "startable": False}},
                ]
            },
        }
    )

    def _routes(self, official, third_party=None):
        def catalog(params, _kwargs):
            if params["blloadothers"]:
                return third_party if third_party is not None else ok({"packages": []})
            return ok({"packages": official})

        return {
            ("SYNO.Core.Package", "list"): self.INSTALLED,
            ("SYNO.Core.Package.Server", "list"): catalog,
            ("SYNO.Entry.Request", "request"): self.STATUS,
        }

    async def test_build_only_update_and_running_state(self):
        client, _ = make_client(
            self._routes(
                [{"id": "HybridShare", "version": "1.5.2-1832", "changelog": "fixes"}],
            )
        )
        packages = {p.package_id: p for p in await client.get_packages()}
        hybrid = packages["HybridShare"]
        assert hybrid.update_available is True
        assert hybrid.latest_version == "1.5.2-1832"
        assert hybrid.changelog == "fixes"
        assert hybrid.is_running is True
        assert packages["Plex"].update_available is False
        assert packages["Plex"].latest_version == "1.40.0-100"
        assert packages["Plex"].is_running is False
        # Not startable: no switch.
        assert packages["Node.js_v22"].is_running is None

    async def test_status_failure_leaves_running_state_unknown(self):
        routes = self._routes([])
        routes[("SYNO.Entry.Request", "request")] = SynologyApiError(
            "SYNO.Entry.Request", "request", 117
        )
        client, _ = make_client(routes)
        packages = await client.get_packages()
        assert all(p.is_running is None for p in packages)

    async def test_outdated_dependency_blocks_update(self):
        client, _ = make_client(
            self._routes(
                [
                    {
                        "id": "Plex",
                        "version": "1.41.0-1",
                        "deppkgs": {"Node.js_v22": {">=": "22.5"}},
                    }
                ]
            )
        )
        plex = next(p for p in await client.get_packages() if p.package_id == "Plex")
        assert plex.unmet_dependencies == [
            UnmetDependency("Node.js_v22", "Node.js v22", ">= 22.5", "22.1-1")
        ]

    async def test_merges_third_party_catalog_synology_first(self):
        client, _ = make_client(
            self._routes(
                [{"id": "Plex", "version": "1.40.0-100", "source": "syno"}],
                ok(
                    {
                        "packages": [
                            {"id": "Plex", "version": "9.9.9-9", "source": "others"},
                            {"id": "HybridShare", "version": "2.0-1", "source": "others"},
                        ]
                    }
                ),
            )
        )
        packages = {p.package_id: p for p in await client.get_packages()}
        assert packages["Plex"].update_available is False
        assert packages["HybridShare"].third_party is True
        assert packages["HybridShare"].latest_version == "2.0-1"

    async def test_third_party_catalog_failure_keeps_synology_catalog(self):
        client, _ = make_client(
            self._routes(
                [{"id": "HybridShare", "version": "1.5.2-1832"}],
                SynologyApiError("SYNO.Core.Package.Server", "list", 4501),
            )
        )
        packages = {p.package_id: p for p in await client.get_packages()}
        assert packages["HybridShare"].update_available is True

    async def test_start_and_stop_package(self):
        client, transport = make_client(
            {
                ("SYNO.Core.Package.Control", "start"): ok(),
                ("SYNO.Core.Package.Control", "stop"): ok(),
            }
        )
        await client.start_package("Plex")
        await client.stop_package("Plex")
        assert transport.sent("SYNO.Core.Package.Control", "start") == [
            ({"id": "Plex"}, {"version": 1})
        ]
        assert transport.sent("SYNO.Core.Package.Control", "stop") == [
            ({"id": "Plex"}, {"version": 1})
        ]


@pytest.mark.parametrize(
    ("image", "expected"),
    [
        ("nginx", ("nginx", "latest")),
        ("nginx:1.27", ("nginx", "1.27")),
        ("ghcr.io/org/app:v2", ("ghcr.io/org/app", "v2")),
        ("host:5000/org/app", ("host:5000/org/app", "latest")),
        ("host:5000/org/app:1", ("host:5000/org/app", "1")),
        ("nginx@sha256:abc", ("nginx", "sha256:abc")),
    ],
)
def test_split_image(image, expected):
    assert _split_image(image) == expected


class TestContainers:
    IMAGES: ClassVar[dict] = ok(
        {
            "images": [
                {
                    "repository": "nginx",
                    "tags": ["latest"],
                    "id": "sha256:new",
                    "upgradable": False,
                },
                {"repository": "redis", "tags": ["7"], "id": "sha256:redis", "upgradable": True},
            ]
        }
    )

    def _client(self, containers, images=None, apis=None):
        return make_client(
            {
                ("SYNO.Docker.Container", "list"): ok({"containers": containers}),
                ("SYNO.Docker.Image", "list"): images if images is not None else self.IMAGES,
                ("SYNO.Docker.Project", "list"): ok(
                    {"pid-1": {"name": "site", "status": "RUNNING"}, "pid-2": "junk"}
                ),
            },
            apis=apis,
        )

    async def test_update_detection_and_names(self):
        client, transport = self._client(
            [
                {
                    "name": "nginx",
                    "image": "nginx:latest",
                    "status": "running",
                    "ImageID": "sha256:old",
                },
                {
                    "name": "redis",
                    "image": "redis:7",
                    "status": "running",
                    "ImageID": "sha256:redis",
                },
                {"name": "stopped", "image": "nginx:latest", "status": "exited"},
                {"name": "dangling", "image": "sha256:abc", "status": "running"},
                {
                    "name": "site-web-1",
                    "image": "nginx:latest",
                    "status": "running",
                    "ImageID": "sha256:new",
                    "Labels": {
                        "com.docker.compose.project": "site",
                        "com.docker.compose.service": "web",
                    },
                },
            ]
        )
        containers = {c.name: c for c in await client.get_containers()}
        assert set(containers) == {"nginx", "redis", "site-web-1"}
        assert containers["nginx"].update_available is True  # image id mismatch
        assert containers["redis"].update_available is True  # upgradable flag
        assert containers["site-web-1"].update_available is False
        assert containers["site-web-1"].display_name == "Site"
        assert containers["site-web-1"].project_name == "site"
        params, _ = transport.sent("SYNO.Docker.Container", "list")[0]
        assert params == {"limit": -1, "offset": 0, "type": "all"}

    async def test_update_detection_with_registry_port(self):
        client, _ = self._client(
            [
                {
                    "name": "app",
                    "image": "host:5000/org/app:1",
                    "status": "running",
                    "ImageID": "sha256:old",
                }
            ],
            images=ok(
                {"images": [{"repository": "host:5000/org/app", "tags": ["1"], "id": "sha256:new"}]}
            ),
        )
        [ctr] = await client.get_containers()
        assert ctr.update_available is True
        assert ctr.latest_version == "1 (sha256:new)"

    async def test_digest_shows_short(self):
        digest = "sha256:" + "0123456789ab" + "f" * 52
        client, _ = self._client(
            [{"name": "app", "image": f"org/app@{digest}", "status": "running", "ImageID": "x"}]
        )
        [ctr] = await client.get_containers()
        assert ctr.update_available is False
        assert ctr.installed_version == "@0123456789ab"

    async def test_digest_with_tag_shows_both(self):
        digest = "sha256:" + "0123456789ab" + "f" * 52
        client, _ = self._client(
            [{"name": "app", "image": f"org/app:1@{digest}", "status": "running", "ImageID": "x"}]
        )
        [ctr] = await client.get_containers()
        assert ctr.installed_version == "1@0123456789ab"

    async def test_image_list_failure_does_not_crash(self):
        client, _ = self._client(
            [{"name": "nginx", "image": "nginx:latest", "status": "running", "ImageID": "x"}],
            images=SynologyApiError("SYNO.Docker.Image", "list", 117),
        )
        containers = await client.get_containers()
        assert [c.update_available for c in containers] == [False]

    async def test_no_docker_returns_empty(self):
        client, transport = self._client([], apis={})
        assert await client.get_containers() == []
        assert await client.get_projects() == []
        assert transport.calls == []

    async def test_get_projects(self):
        client, _ = self._client([])
        projects = await client.get_projects()
        assert [(p.project_id, p.name, p.status) for p in projects] == [
            ("pid-1", "site", "RUNNING")
        ]

    async def test_project_list_failure_raises(self):
        client, transport = self._client([])
        transport.routes[("SYNO.Docker.Project", "list")] = SynologyApiError(
            "SYNO.Docker.Project", "list", 117
        )
        with pytest.raises(SynologyApiError):
            await client.get_projects()


class TestDockerWrites:
    def _client(self, project_result):
        def entry(params, _kwargs):
            inner = json.loads(params["compound"])[0]
            if inner["api"] == "SYNO.Core.Package":
                return CM_RUNNING
            return project_result

        return make_client(
            {
                ("SYNO.Entry.Request", "request"): entry,
                ("SYNO.Docker.Container", "list"): ok(
                    {
                        "containers": [
                            {"name": "web", "Labels": {"com.docker.compose.project": "site"}},
                            {"name": "db", "Labels": {"com.docker.compose.project": "site"}},
                            {"name": "solo", "Labels": {}},
                        ]
                    }
                ),
                ("SYNO.Docker.Project", "list"): ok({"pid-1": {"name": "site"}}),
                ("SYNO.Docker.Container", "start"): ok(),
                ("SYNO.Docker.Container", "stop"): ok(),
                ("SYNO.Docker.Container", "delete"): ok(),
                ("SYNO.Docker.Container", "create"): ok(),
            }
        )

    @staticmethod
    def _project_calls(transport):
        return [
            json.loads(p["compound"])[0]
            for p, _ in transport.sent("SYNO.Entry.Request", "request")
            if json.loads(p["compound"])[0]["api"] == "SYNO.Docker.Project"
        ]

    async def test_stop_project_uses_compound_api(self):
        client, transport = self._client(compound({"success": True, "data": {}}))
        await client.stop_project("pid-1")
        assert self._project_calls(transport) == [
            {"api": "SYNO.Docker.Project", "method": "stop", "version": 1, "id": "pid-1"}
        ]
        _params, kwargs = transport.sent("SYNO.Entry.Request", "request")[-1]
        assert kwargs == {"version": 1, "post": True}

    async def test_start_project_falls_back_to_containers(self):
        client, transport = self._client(compound({"success": False, "error": {"code": 117}}))
        await client.start_project("pid-1")
        assert [p["name"] for p, _ in transport.sent("SYNO.Docker.Container", "start")] == [
            "web",
            "db",
        ]

    async def test_update_container_in_project_builds_twice(self):
        client, transport = self._client(compound({"success": True, "data": {}}))
        await client.update_container("web", "nginx:1.27")
        assert [c["method"] for c in self._project_calls(transport)] == ["build", "build"]
        assert not transport.sent("SYNO.Docker.Image", "pull_start")

    @staticmethod
    def _ctr(service, image_id, *, name=None, status="running"):
        return {
            "id": f"{service}-{image_id}",
            "name": name or service,
            "image": "nginx:1.27",
            "status": status,
            "ImageID": image_id,
            "Labels": {
                "com.docker.compose.project": "site",
                "com.docker.compose.service": service,
            },
        }

    def _timeout_client(
        self, polls, *, before=None, first_error=None, images=None, project_status="RUNNING"
    ):
        """A project whose first build times out.

        ``before`` is the container list before the build (default: one ``web``
        on the old image); ``polls`` gives the list each wait poll sees, the
        last one repeating. ``images`` answers the image list (a callable may
        raise).
        """
        builds = []

        def entry(params, _kwargs):
            inner = json.loads(params["compound"])[0]
            if inner["api"] == "SYNO.Core.Package":
                return CM_RUNNING
            builds.append(inner["method"])
            if len(builds) == 1:
                raise first_error or request_error(TimeoutError())
            return compound({"success": True, "data": {}})

        states = [before if before is not None else [self._ctr("web", "old")], *polls]
        reads = []

        def containers(_params, _kwargs):
            reads.append(1)
            return ok({"containers": states[min(len(reads), len(states)) - 1]})

        client, transport = make_client(
            {
                ("SYNO.Entry.Request", "request"): entry,
                ("SYNO.Docker.Container", "list"): containers,
                ("SYNO.Docker.Project", "list"): ok(
                    {"pid-1": {"name": "site", "status": project_status}}
                ),
                ("SYNO.Docker.Image", "list"): images
                or ok({"images": [{"repository": "nginx", "id": "new", "tags": ["1.27"]}]}),
            }
        )
        return client, transport, builds

    async def test_build_timeout_waits_for_the_rebuild(self, no_sleep):
        old, new = [self._ctr("web", "old")], [self._ctr("web", "new")]
        client, _transport, builds = self._timeout_client([old, old, new])
        await client.update_project("pid-1")
        # Two polls still saw the old image, the third and fourth the new one
        # (done needs two polls in a row); then the name-normalizing build.
        assert builds == ["build", "build"]
        assert no_sleep.await_count == 4

    async def test_build_timeout_bare_timeout_error(self, no_sleep):
        client, _transport, builds = self._timeout_client(
            [[self._ctr("web", "new")]], first_error=TimeoutError()
        )
        await client.update_project("pid-1")
        assert builds == ["build", "build"]
        assert no_sleep.await_count == 2

    async def test_build_timeout_ignores_dsm_upgradable_flag(self, no_sleep):
        # DSM still reports a newer image in the registry; the rebuild from
        # disk can't clear that, so only the image IDs decide.
        client, _transport, builds = self._timeout_client(
            [[self._ctr("web", "new")]],
            images=ok(
                {
                    "images": [
                        {"repository": "nginx", "id": "new", "tags": ["1.27"], "upgradable": True}
                    ]
                }
            ),
        )
        await client.update_project("pid-1")
        assert builds == ["build", "build"]
        assert no_sleep.await_count == 2

    async def test_build_timeout_waits_for_every_service(self, no_sleep):
        before = [self._ctr("web", "old"), self._ctr("db", "old")]
        half = [self._ctr("web", "new", name="1a2b_web")]  # db not recreated yet
        done = [self._ctr("web", "new", name="1a2b_web"), self._ctr("db", "new")]
        client, _transport, builds = self._timeout_client([half, half, done], before=before)
        await client.update_project("pid-1")
        assert builds == ["build", "build"]
        assert no_sleep.await_count == 4

    async def test_build_timeout_image_list_failure_is_not_done(self, no_sleep):
        calls = []

        def images(_params, _kwargs):
            calls.append(1)
            if len(calls) < 3:
                raise SynologyApiError("SYNO.Docker.Image", "list", 117)
            return ok({"images": [{"repository": "nginx", "id": "new", "tags": ["1.27"]}]})

        client, _transport, builds = self._timeout_client(
            [[self._ctr("web", "new")]], images=images
        )
        await client.update_project("pid-1")
        assert builds == ["build", "build"]
        assert no_sleep.await_count == 4

    async def test_build_timeout_fails_when_the_rebuild_never_finishes(self, no_sleep):
        client, _transport, builds = self._timeout_client([[self._ctr("web", "old")]])
        with pytest.raises(RuntimeError, match="did not finish within 10 minutes") as exc:
            await client.update_project("pid-1")
        assert builds == ["build"]
        assert exc.value.__cause__ is None
        assert "last check failed" not in str(exc.value)

    async def test_build_timeout_failure_keeps_the_last_poll_error(self, no_sleep):
        def images(_params, _kwargs):
            raise SynologyPermissionError("SYNO.Docker.Image", "list", 105)

        client, _transport, builds = self._timeout_client(
            [[self._ctr("web", "new")]], images=images
        )
        with pytest.raises(RuntimeError, match="last check failed") as exc:
            await client.update_project("pid-1")
        assert builds == ["build"]
        assert isinstance(exc.value.__cause__, SynologyPermissionError)

    async def test_build_timeout_failure_drops_an_earlier_poll_error(self, no_sleep):
        calls = []

        def images(_params, _kwargs):
            calls.append(1)
            if len(calls) == 1:
                raise SynologyApiError("SYNO.Docker.Image", "list", 117)
            return ok({"images": [{"repository": "nginx", "id": "new", "tags": ["1.27"]}]})

        client, _transport, builds = self._timeout_client(
            [[self._ctr("web", "old")]], images=images
        )
        with pytest.raises(RuntimeError, match="did not finish within 10 minutes") as exc:
            await client.update_project("pid-1")
        assert builds == ["build"]
        assert exc.value.__cause__ is None
        assert "last check failed" not in str(exc.value)

    async def test_build_timeout_accepts_a_removed_service_at_the_end(self, no_sleep, caplog):
        # db was dropped from the compose file: it never comes back, but the
        # wait doesn't end early for it, and at the end the update counts.
        before = [self._ctr("web", "old"), self._ctr("db", "old")]
        client, _transport, builds = self._timeout_client(
            [[self._ctr("web", "new")]], before=before
        )
        await client.update_project("pid-1")
        assert builds == ["build", "build"]
        assert no_sleep.await_count == 60
        assert "which have no new container (removed from the compose file?): db" in caplog.text

    async def test_build_timeout_service_that_does_not_start_fails(self, no_sleep):
        before = [self._ctr("web", "old"), self._ctr("db", "old")]
        client, _transport, builds = self._timeout_client(
            [[self._ctr("web", "new"), self._ctr("db", "new", status="exited")]], before=before
        )
        with pytest.raises(RuntimeError, match=r"did not start: db \(exited\)"):
            await client.update_project("pid-1")
        assert builds == ["build"]

    async def test_build_timeout_service_in_recreation_at_the_end_fails(self, no_sleep):
        # db had no container on poll 58, a "created" one on 59 and none on
        # 60: not stable, so the end of the wait doesn't accept it.
        before = [self._ctr("web", "old"), self._ctr("db", "old")]
        web = self._ctr("web", "new")
        polls = [[web]] * 58 + [[web, self._ctr("db", "new", status="created")], [web]]
        client, _transport, builds = self._timeout_client(polls, before=before)
        with pytest.raises(RuntimeError, match="did not finish within 10 minutes"):
            await client.update_project("pid-1")
        assert builds == ["build"]

    async def test_build_timeout_gone_service_then_failed_last_poll_fails(self, no_sleep):
        calls = []

        def images(_params, _kwargs):
            calls.append(1)
            if len(calls) == 60:
                raise SynologyApiError("SYNO.Docker.Image", "list", 117)
            return ok({"images": [{"repository": "nginx", "id": "new", "tags": ["1.27"]}]})

        before = [self._ctr("web", "old"), self._ctr("db", "old")]
        client, _transport, builds = self._timeout_client(
            [[self._ctr("web", "new")]], before=before, images=images
        )
        with pytest.raises(RuntimeError, match="last check failed"):
            await client.update_project("pid-1")
        assert builds == ["build"]

    async def test_build_timeout_gone_service_then_stopped_project_fails(self, no_sleep):
        reads = []

        def projects(_params, _kwargs):
            reads.append(1)
            # One read before the build, then one per poll: the last is poll 60.
            status = "STOPPED" if len(reads) == 61 else "RUNNING"
            return ok({"pid-1": {"name": "site", "status": status}})

        before = [self._ctr("web", "old"), self._ctr("db", "old")]
        client, transport, builds = self._timeout_client([[self._ctr("web", "new")]], before=before)
        transport.routes[("SYNO.Docker.Project", "list")] = projects
        with pytest.raises(RuntimeError, match="did not finish within 10 minutes"):
            await client.update_project("pid-1")
        assert builds == ["build"]

    async def test_build_timeout_orphan_of_a_removed_service_is_not_stuck(self, no_sleep):
        # db left the compose file; DSM keeps its old container, exited. That
        # container predates the build, so db counts as removed, not stuck.
        before = [self._ctr("web", "old"), self._ctr("db", "old")]
        client, _transport, builds = self._timeout_client(
            [[self._ctr("web", "new"), self._ctr("db", "old", status="exited")]], before=before
        )
        await client.update_project("pid-1")
        assert builds == ["build", "build"]
        assert no_sleep.await_count == 60

    async def test_build_timeout_crash_loop_seen_running_once_fails(self, no_sleep):
        up = [self._ctr("web", "new")]
        down = [self._ctr("web", "new", status="restarting")]
        # Running on single polls only; the last state repeats to the end.
        client, _transport, builds = self._timeout_client([up, down, up, down, up, down])
        with pytest.raises(RuntimeError, match=r"did not start: web \(restarting\)"):
            await client.update_project("pid-1")
        assert builds == ["build"]

    async def test_build_timeout_missing_service_on_old_image_still_fails(self, no_sleep):
        before = [self._ctr("web", "old"), self._ctr("db", "old")]
        client, _transport, builds = self._timeout_client(
            [[self._ctr("web", "old")]], before=before
        )
        with pytest.raises(RuntimeError, match="did not finish within 10 minutes"):
            await client.update_project("pid-1")
        assert builds == ["build"]

    async def test_build_timeout_of_a_stopped_project(self, no_sleep):
        # Nothing ran before the update, so no service is required; the
        # project running on the local image is enough.
        before = [self._ctr("web", "old", status="exited")]
        client, _transport, builds = self._timeout_client(
            [[], [self._ctr("web", "new")]], before=before
        )
        await client.update_project("pid-1")
        assert builds == ["build", "build"]
        assert no_sleep.await_count == 3

    async def test_build_error_other_than_timeout_still_raises(self):
        client, _transport, builds = self._timeout_client(
            [], first_error=SynologyApiError("SYNO.Entry.Request", "request", 117)
        )
        with pytest.raises(SynologyApiError):
            await client.update_project("pid-1")
        assert builds == ["build"]

    async def test_update_standalone_container_with_registry_port(self):
        client, transport = self._client(compound({"success": True, "data": {}}))
        await client.update_container("solo", "host:5000/org/solo:1")
        create = transport.sent("SYNO.Docker.Container", "create")[0][0]
        assert create["image"] == "host:5000/org/solo:1"

    async def test_update_standalone_container_pinned_by_digest(self):
        client, transport = self._client(compound({"success": True, "data": {}}))
        await client.update_container("solo", "org/solo:1@sha256:abc")
        create = transport.sent("SYNO.Docker.Container", "create")[0][0]
        assert create["image"] == "org/solo:1@sha256:abc"

    async def test_update_standalone_container_recreates_it(self):
        client, transport = self._client(compound({"success": True, "data": {}}))
        await client.update_container("solo", "lscr.io/org/solo:1")
        assert transport.sent("SYNO.Docker.Container", "stop") == [({"name": "solo"}, {})]
        assert transport.sent("SYNO.Docker.Container", "create")[0][0] == {
            "name": "solo",
            "image": "lscr.io/org/solo:1",
            "is_run_instantly": True,
        }

    async def test_update_project_builds_without_pulling(self):
        client, transport = self._client(compound({"success": True, "data": {}}))
        await client.update_project("pid-1")
        assert [c["method"] for c in self._project_calls(transport)] == ["build", "build"]
        assert not transport.sent("SYNO.Docker.Image", "pull_start")


class TestCompoundRequests:
    REQUESTS: ClassVar[list] = [
        {"api": "SYNO.A", "method": "check", "version": 2},
        {"api": "SYNO.B", "method": "upgrade", "version": 1},
    ]

    async def test_returns_data_in_order(self):
        client, transport = make_client(
            {
                ("SYNO.Entry.Request", "request"): compound(
                    {"success": True, "data": {"a": 1}}, {"success": True, "data": {"b": 2}}
                )
            }
        )
        assert await client._compound_requests(self.REQUESTS) == [{"a": 1}, {"b": 2}]
        params, kwargs = transport.sent("SYNO.Entry.Request", "request")[0]
        assert params["mode"] == "sequential"
        assert params["stop_when_error"] == "true"
        assert json.loads(params["compound"]) == self.REQUESTS
        assert kwargs == {"version": 1, "post": True}

    async def test_raises_on_failed_request(self):
        client, _ = make_client(
            {
                ("SYNO.Entry.Request", "request"): compound(
                    {"success": True}, {"success": False, "error": {"code": 4501}}
                )
            }
        )
        with pytest.raises(RuntimeError, match=r"SYNO\.B upgrade failed"):
            await client._compound_requests(self.REQUESTS)

    async def test_raises_on_missing_results(self):
        client, _ = make_client({("SYNO.Entry.Request", "request"): compound({"success": True})})
        with pytest.raises(RuntimeError, match="1 of 2"):
            await client._compound_requests(self.REQUESTS)


HYBRID: dict = {
    "id": "HybridShare",
    "version": "1.5.2-1832",
    "link": "https://example.com/hs.spk",
    "md5": "deadbeef",
    "size": 12345,
    "type": 0,
    "beta": False,
    "source": "syno",
}
CONTACTS: dict = {
    "id": "Contacts",
    "version": "1.0.11-20661",
    "link": "https://example.com/contacts.spk",
    "md5": "c0ffee",
    "size": 8807790,
    "type": 0,
    "beta": False,
    "source": "syno",
    "deppkgs": {"Node.js_v22": ""},
    "depsers": "pgsql-adapter.service",
}
NODEJS: dict = {
    "id": "Node.js_v22",
    "version": "22.14.0-1000",
    "link": "https://example.com/node22.spk",
    "md5": "beef",
    "size": 999,
    "type": 0,
    "beta": False,
    "source": "syno",
}
CHECK_MISSING_NODE = {
    "success": False,
    "error": {"code": 4526, "errors": {"uninstall_packages": {"Node.js_v22": ""}}},
}


def upgrade_client(
    catalog: list[dict],
    installed: list[dict],
    installation: dict | None = None,
    third_party: list[dict] | None = None,
) -> tuple[SynologyClient, FakeTransport]:
    """A client whose installs succeed unless ``installation`` routes say otherwise.

    ``installation`` maps a ``SYNO.Core.Package.Installation`` method to its
    answer (download/upgrade/install/check). The read-only volume ``check``
    is the GET one (no ``json_values``); the pre-upgrade check is the POST.
    """
    answers = {
        "upgrade": ok({"taskid": "task-1"}),
        "install": ok({"taskid": "task-1"}),
        "check": {"success": True},
        **(installation or {}),
    }

    def installation_route(method):
        def route(params, kwargs):
            if method == "check" and not kwargs.get("json_values"):
                return ok({"volume_path": "/volume1"})
            answer = answers[method]
            if callable(answer):
                return answer(params, kwargs)
            if isinstance(answer, list):
                return answer.pop(0) if len(answer) > 1 else answer[0]
            return answer

        return route

    def catalog_route(params, _kwargs):
        if params["blloadothers"]:
            return ok({"packages": third_party or []})
        return ok({"packages": catalog})

    routes = {
        ("SYNO.Core.Package.Server", "list"): catalog_route,
        ("SYNO.Core.Package", "list"): ok({"packages": installed}),
        ("SYNO.Core.Package.Installation", "status"): ok({"finished": True}),
    }
    for method in ("upgrade", "install", "check"):
        routes[("SYNO.Core.Package.Installation", method)] = installation_route(method)
    return make_client(routes)


class TestPackageUpgrade:
    async def test_download_then_quick_upgrade_with_json_encoded_post(self):
        client, transport = upgrade_client(
            [HYBRID], [{"id": "HybridShare", "version": "1.5.2-1832"}]
        )
        await client.upgrade_package("HybridShare")

        writes = transport.sent("SYNO.Core.Package.Installation", "upgrade")
        assert len(writes) == 2
        download, download_kwargs = writes[0]
        assert download["operation"] == "upgrade"
        assert download["url"] == "https://example.com/hs.spk"
        assert download["checksum"] == "deadbeef"
        assert download["blqinst"] is False
        assert download_kwargs == {
            "version": 1,
            "post": True,
            "json_values": True,
            "raise_on_error": False,
        }
        quick, _ = writes[1]
        assert quick["blqinst"] is True
        assert quick["volume_path"] == "/volume1"
        assert quick["installrunpackage"] is True

    async def test_raises_when_download_returns_no_task(self):
        client, _ = upgrade_client(
            [HYBRID],
            [{"id": "HybridShare", "version": "1.5.2-1831"}],
            installation={"upgrade": ok({})},
        )
        with pytest.raises(RuntimeError, match="did not return a task id"):
            await client.upgrade_package("HybridShare")

    async def test_surfaces_dsm_error_payload(self):
        client, _ = upgrade_client(
            [HYBRID],
            [{"id": "HybridShare", "version": "1.5.2-1831"}],
            installation={
                "upgrade": {
                    "success": False,
                    "error": {"code": 120, "errors": {"name": "checksum", "reason": "type"}},
                }
            },
        )
        with pytest.raises(
            RuntimeError, match=r"HybridShare download failed: DSM error 120: .*checksum"
        ):
            await client.upgrade_package("HybridShare")

    async def test_payload_less_error_gets_known_code_hint(self):
        client, _ = upgrade_client(
            [HYBRID],
            [{"id": "HybridShare", "version": "1.5.2-1831"}],
            installation={"upgrade": {"success": False, "error": {"code": 119}}},
        )
        with pytest.raises(RuntimeError, match="invalid session"):
            await client.upgrade_package("HybridShare")

    async def test_quick_upgrade_timeout_is_confirmed_by_version(self):
        """DSM can answer the quick upgrade after the connection's time limit."""
        client, transport = upgrade_client(
            [HYBRID],
            [{"id": "HybridShare", "version": "1.5.2-1832"}],
            installation={
                "upgrade": [
                    ok({"taskid": "task-1"}),
                    request_error(TimeoutError()),
                ]
            },
        )
        await client.upgrade_package("HybridShare")
        assert len(transport.sent("SYNO.Core.Package", "list")) == 1

    async def test_download_timeout_is_a_failure(self):
        client, _ = upgrade_client(
            [HYBRID],
            [{"id": "HybridShare", "version": "1.5.2-1831"}],
            installation={"upgrade": request_error(TimeoutError())},
        )
        with pytest.raises(RuntimeError, match="download failed"):
            await client.upgrade_package("HybridShare")

    async def test_not_in_catalog_raises(self):
        client, _ = upgrade_client([], [])
        with pytest.raises(RuntimeError, match="not found in installable list"):
            await client.upgrade_package("HybridShare")


class TestPackageUpgradeDependencies:
    INSTALLED: ClassVar[list] = [
        {"id": "Contacts", "version": "1.0.11-20661"},
        {"id": "Node.js_v22", "version": "22.14.0-1000"},
    ]

    async def test_missing_dependency_installed_before_upgrade(self):
        client, transport = upgrade_client(
            [CONTACTS, NODEJS],
            self.INSTALLED,
            installation={"check": [CHECK_MISSING_NODE, {"success": True}]},
        )
        await client.upgrade_package("Contacts")
        installs = transport.sent("SYNO.Core.Package.Installation", "install")
        assert [p["name"] for p, _ in installs] == ["Node.js_v22", "Node.js_v22"]
        upgrades = transport.sent("SYNO.Core.Package.Installation", "upgrade")
        assert [p["name"] for p, _ in upgrades] == ["Contacts", "Contacts"]

    async def test_check_sends_catalog_dependencies_json_encoded(self):
        client, transport = upgrade_client([CONTACTS], self.INSTALLED)
        await client.upgrade_package("Contacts")
        checks = [
            (p, k)
            for p, k in transport.sent("SYNO.Core.Package.Installation", "check")
            if k.get("json_values")
        ]
        params, kwargs = checks[0]
        assert params == {
            "id": "Contacts",
            "ver": "1.0.11-20661",
            "blupgrade": True,
            "deppkgs": {"Node.js_v22": ""},
            "depsers": "pgsql-adapter.service",
        }
        assert kwargs["version"] == 2
        assert kwargs["post"] is True

    async def test_empty_uninstall_packages_means_no_missing_deps(self):
        client, transport = upgrade_client(
            [CONTACTS],
            self.INSTALLED,
            installation={
                "check": {
                    "success": False,
                    "error": {"code": 4526, "errors": {"uninstall_packages": ""}},
                }
            },
        )
        await client.upgrade_package("Contacts")
        assert not transport.sent("SYNO.Core.Package.Installation", "install")

    async def test_check_failure_proceeds_with_upgrade(self):
        client, transport = upgrade_client(
            [CONTACTS],
            self.INSTALLED,
            installation={"check": request_error(OSError("reset"))},
        )
        await client.upgrade_package("Contacts")
        assert len(transport.sent("SYNO.Core.Package.Installation", "upgrade")) == 2

    async def test_persistently_missing_dependencies_raise(self):
        client, _ = upgrade_client(
            [CONTACTS, NODEJS], self.INSTALLED, installation={"check": CHECK_MISSING_NODE}
        )
        with pytest.raises(RuntimeError, match="still has unmet dependencies"):
            await client.upgrade_package("Contacts")

    async def test_dependency_install_that_never_confirms_raises(self):
        client, _ = upgrade_client(
            [CONTACTS, NODEJS],
            [{"id": "Contacts", "version": "1.0.11-20661"}],
            installation={"check": CHECK_MISSING_NODE},
        )
        with pytest.raises(RuntimeError, match=r"Node\.js_v22 install did not complete"):
            await client.upgrade_package("Contacts")

    async def test_install_confirmation_waits_ten_minutes(self, no_sleep):
        """The apply request can time out at 60 s while DSM installs; 0.7 waited 10 min."""
        client, _ = upgrade_client(
            [CONTACTS, NODEJS],
            [{"id": "Contacts", "version": "1.0.11-20661"}],
            installation={"check": CHECK_MISSING_NODE},
        )
        with pytest.raises(RuntimeError, match="did not complete"):
            await client.upgrade_package("Contacts")
        confirm_wait = sum(c.args[0] for c in no_sleep.await_args_list if c.args == (2,))
        assert confirm_wait >= 600

    async def test_missing_dependency_not_installable_raises(self):
        client, _ = upgrade_client(
            [CONTACTS], self.INSTALLED, installation={"check": CHECK_MISSING_NODE}
        )
        with pytest.raises(RuntimeError, match=r"Dependency Node\.js_v22 of Contacts not found"):
            await client.upgrade_package("Contacts")


class TestThirdPartyUpgrade:
    KERNEL: ClassVar[dict] = {
        "id": "synocli-kernel",
        "version": "2.1-12",
        "source": "others",
        "beta": False,
        "link": "https://packages.synocommunity.com/synocli-kernel.spk",
        "md5": "abc123",
        "size": 1234,
    }

    def _client(self, download_check, wizard):
        client, transport = upgrade_client(
            [],
            [{"id": "synocli-kernel", "version": "2.1-12"}],
            third_party=[self.KERNEL],
        )
        transport.routes[("SYNO.Core.Package.Installation.Download", "check")] = download_check
        transport.routes[("SYNO.Entry.Request", "request")] = wizard
        return client, transport

    DOWNLOADED: ClassVar[dict] = ok(
        {
            "filename": "/volume1/@tmp/synopkg/download.x/@SYNOPKG_DOWNLOAD_synocli-kernel",
            "install_type": "",
            "install_on_cold_storage": False,
            "codesign_error": 4532,
        }
    )

    async def test_wizard_path_installs_downloaded_file(self):
        client, transport = self._client(
            self.DOWNLOADED, compound({"success": True}, {"success": True})
        )
        await client.upgrade_package("synocli-kernel")
        # Only the download goes out as a direct Installation write.
        assert len(transport.sent("SYNO.Core.Package.Installation", "upgrade")) == 1
        params, _ = transport.sent("SYNO.Entry.Request", "request")[0]
        check, upgrade = json.loads(params["compound"])
        assert check["method"] == "check"
        assert upgrade["method"] == "upgrade"
        assert upgrade["path"].endswith("@SYNOPKG_DOWNLOAD_synocli-kernel")
        assert upgrade["volume_path"] == "/volume1"
        assert upgrade["check_codesign"] is False

    async def test_download_check_failure_raises(self):
        client, _ = self._client(
            {"success": False, "error": {"code": 4520}}, compound({"success": True})
        )
        with pytest.raises(RuntimeError, match="download check failed"):
            await client.upgrade_package("synocli-kernel")

    async def test_install_failure_raises_with_package(self):
        client, _ = self._client(
            self.DOWNLOADED,
            compound({"success": True}, {"success": False, "error": {"code": 4501}}),
        )
        with pytest.raises(RuntimeError, match="synocli-kernel install failed"):
            await client.upgrade_package("synocli-kernel")


class TestSecurityScan:
    async def test_start_sends_items_all(self):
        client, transport = make_client({("SYNO.Core.SecurityScan.Operation", "start"): ok()})
        await client.trigger_security_scan()
        assert transport.sent("SYNO.Core.SecurityScan.Operation", "start") == [
            ({"items": '"ALL"'}, {"version": 1})
        ]

    async def test_failure_raises(self):
        client, _ = make_client(
            {
                ("SYNO.Core.SecurityScan.Operation", "start"): SynologyApiError(
                    "SYNO.Core.SecurityScan.Operation", "start", 1300
                )
            }
        )
        with pytest.raises(SynologyApiError):
            await client.trigger_security_scan()


class TestDisplayNameHelpers:
    """Tests for the display name helper functions."""

    def test_prettify(self):
        from custom_components.synology_manager.synology_client import _prettify

        assert _prettify("my-container") == "My Container"
        assert _prettify("my_container") == "My Container"
        assert _prettify("rallly") == "Rallly"

    def test_container_display_name_no_project(self):
        from custom_components.synology_manager.synology_client import _container_display_name

        result = _container_display_name("standalone-app", "", "", {})
        assert result == "Standalone App"

    def test_container_display_name_single_container_project(self):
        from custom_components.synology_manager.synology_client import _container_display_name

        result = _container_display_name("mealie-mealie-1", "mealie", "mealie", {"mealie": 1})
        assert result == "Mealie"

    def test_container_display_name_multi_container_project(self):
        from custom_components.synology_manager.synology_client import _container_display_name

        result = _container_display_name("rallly-rallly-1", "rallly", "rallly", {"rallly": 2})
        assert result == "Rallly - Rallly"

        result = _container_display_name("rallly-rallly_db-1", "rallly", "rallly_db", {"rallly": 2})
        assert result == "Rallly - Rallly Db"

    def test_is_newer(self):
        from custom_components.synology_manager.synology_client import _is_newer

        assert _is_newer("4.1.1-3740", "4.1.0-3735") is True
        assert _is_newer("4.1.0-3735", "4.1.0-3735") is False
        assert _is_newer("4.0.0", "4.1.0") is False
        assert _is_newer("", "4.1.0") is False
        assert _is_newer("unknown-v2", "unknown-v1") is True
        # Same version, newer build number (Synology bumps the suffix after the dash)
        assert _is_newer("1.5.2-1832", "1.5.2-1831") is True
        assert _is_newer("1.5.2-1831", "1.5.2-1832") is False


class TestOutdatedDependencies:
    """Tests for the installed-but-too-old dependency check."""

    INSTALLED: ClassVar = {"synocli-kernel": ("SynoCli Kernel Tools", "1.3-10")}

    def test_version_too_old(self):
        outdated = _outdated_dependencies({"synocli-kernel": {">=": "2.0"}}, self.INSTALLED)
        assert outdated == [
            UnmetDependency("synocli-kernel", "SynoCli Kernel Tools", ">= 2.0", "1.3-10")
        ]
        assert outdated[0].description == "SynoCli Kernel Tools >= 2.0 (installed: 1.3-10)"

    def test_version_met(self):
        assert _outdated_dependencies({"synocli-kernel": {">=": "1.3-9"}}, self.INSTALLED) == []
        assert _outdated_dependencies({"synocli-kernel": {"<": "2.0"}}, self.INSTALLED) == []

    def test_build_number_compared(self):
        assert (
            len(_outdated_dependencies({"synocli-kernel": {">=": "1.3-11"}}, self.INSTALLED)) == 1
        )

    def test_missing_dependency_skipped(self):
        """Missing dependencies are installed by upgrade_package(), so they don't block."""
        assert _outdated_dependencies({"Node.js_v22": {">=": "22.0"}}, self.INSTALLED) == []

    def test_unparsable_or_unknown_constraint_ignored(self):
        assert _outdated_dependencies({"synocli-kernel": {">=": "abc!"}}, self.INSTALLED) == []
        assert _outdated_dependencies({"synocli-kernel": {"~=": "9.0"}}, self.INSTALLED) == []
        assert _outdated_dependencies({"synocli-kernel": None}, self.INSTALLED) == []

    def test_no_dependencies(self):
        assert _outdated_dependencies(None, self.INSTALLED) == []
        assert _outdated_dependencies("", self.INSTALLED) == []


# Shapes captured live from DSM 7.4.1 (SYNO.Core.TaskScheduler list v3 and
# get_history_status_list v1). The NAS runs at UTC-6: start_time is local,
# timestamp is epoch seconds.
LIVE_TASKS = [
    {
        "id": 7,
        "name": "Download Kobo Books",
        "type": "script",
        "owner": "alex",
        "real_owner": "root",
        "enable": True,
        "can_run": True,
        "next_trigger_time": "2026-11-15 00:50",
    },
    {
        "id": 6,
        "name": "Refresh Docker Images",
        "type": "script",
        "owner": "root",
        "real_owner": "root",
        "enable": False,
        "can_run": True,
        "next_trigger_time": "2026-12-06 00:00",
    },
    {
        "id": 1000,
        "name": "Fix ports",
        "type": "event_script",
        "owner": "root",
        "real_owner": None,
        "enable": True,
        "can_run": True,
        "next_trigger_time": "bootup",
    },
]
LIVE_HISTORY_RUNNING = {
    "data": [
        {
            "exit_code": 0,
            "exit_type": "running",
            "start_time": "2026-11-14 13:46:09",
            "stop_time": "",
            "timestamp": "1794685569",
        },
        {
            "exit_code": 0,
            "exit_type": "normal",
            "start_time": "2026-11-14 00:50:01",
            "stop_time": "2026-11-14 00:50:50",
            "timestamp": "1794639001",
        },
    ],
    "success": True,
}


class TestTaskInfo:
    """Tests for the derived task fields."""

    @pytest.mark.parametrize(
        ("exit_type", "exit_code", "expected"),
        [
            (None, None, None),
            ("running", 0, "running"),
            ("normal", 0, "success"),
            ("normal", 1, "failed"),
            # Live: DSM files a plain non-zero exit (xargs's 123) as by_signal.
            ("by_signal", 123, "failed"),
            ("by_signal", 0, "success"),
            ("unknown_type", 2, "failed"),
        ],
    )
    def test_last_result(self, exit_type, exit_code, expected):
        task = TaskInfo(
            task_id=1,
            name="t",
            task_type="script",
            real_owner="root",
            enabled=True,
            can_run=True,
            next_run=None,
            last_exit_type=exit_type,
            last_exit_code=exit_code,
        )
        assert task.last_result == expected
        assert task.finished_exit_code == (None if exit_type == "running" else exit_code)

    @pytest.mark.parametrize(
        ("task_type", "real_owner", "can_run", "expected"),
        [
            ("script", "root", True, True),
            ("script", "root", False, False),
            ("script", None, True, False),
            ("event_script", "root", True, False),
        ],
    )
    def test_runnable(self, task_type, real_owner, can_run, expected):
        task = TaskInfo(
            task_id=1,
            name="t",
            task_type=task_type,
            real_owner=real_owner,
            enabled=True,
            can_run=can_run,
            next_run=None,
        )
        assert task.runnable is expected


class TestTasks:
    """Tests for Task Scheduler listing and running."""

    @staticmethod
    def _client(history):
        def task_list(params, _kwargs):
            return ok({"tasks": LIVE_TASKS, "total": len(LIVE_TASKS)})

        def task_history(params, _kwargs):
            return history(params["id"]) if callable(history) else history

        return make_client(
            {
                ("SYNO.Core.TaskScheduler", "list"): task_list,
                ("SYNO.Core.TaskScheduler", "get_history_status_list"): task_history,
                ("SYNO.Core.TaskScheduler", "run"): ok(),
            }
        )

    async def test_get_tasks_live_shapes(self):
        def history(task_id):
            if task_id == 7:
                return LIVE_HISTORY_RUNNING
            return {"data": [], "success": True}

        client, transport = self._client(history)
        tasks = {t.task_id: t for t in await client.get_tasks(fallback_tz=UTC)}

        kobo = tasks[7]
        assert kobo.name == "Download Kobo Books"
        assert kobo.runnable is True
        assert kobo.last_run == datetime(2026, 11, 14, 19, 46, 9, tzinfo=UTC)
        assert kobo.last_result == "running"
        # Offset comes from the run history (UTC-6), not the fallback zone.
        assert kobo.next_run == datetime(2026, 11, 15, 6, 50, tzinfo=UTC)

        assert tasks[6].next_run is None  # disabled
        assert tasks[6].last_run is None
        assert tasks[1000].runnable is False
        assert tasks[1000].next_run is None  # "bootup"
        params, kwargs = transport.sent("SYNO.Core.TaskScheduler", "list")[0]
        assert params == {"sort_by": "name", "sort_direction": "ASC", "offset": 0, "limit": 100}
        assert kwargs == {"version": 3}

    async def test_get_tasks_without_history_uses_fallback_zone(self):
        client, _ = self._client(lambda _id: SynologyApiError("SYNO.Core.TaskScheduler", "x", 4800))
        fallback = timezone(timedelta(hours=1))
        tasks = {t.task_id: t for t in await client.get_tasks(fallback_tz=fallback)}

        assert tasks[7].last_run is None
        assert tasks[7].next_run == datetime(2026, 11, 15, 0, 50, tzinfo=fallback)

    async def test_get_tasks_pages_through_the_list(self):
        client, transport = self._client(lambda _id: {"data": []})
        pages = {0: LIVE_TASKS[:2], 2: LIVE_TASKS[2:]}
        transport.routes[("SYNO.Core.TaskScheduler", "list")] = lambda params, _kw: ok(
            {"tasks": pages[params["offset"]], "total": 3}
        )

        assert [t.task_id for t in await client.get_tasks()] == [7, 6, 1000]
        assert len(transport.sent("SYNO.Core.TaskScheduler", "list")) == 2

    async def test_run_task(self):
        client, transport = self._client(lambda _id: {"data": []})
        await client.run_task(7, "root")
        params, kwargs = transport.sent("SYNO.Core.TaskScheduler", "run")[0]
        assert json.loads(params["tasks"]) == [{"id": 7, "real_owner": "root"}]
        assert kwargs == {"version": 2}


WRITES = [
    ("run_task", (1, "admin"), "SYNO.Core.TaskScheduler", "run"),
    ("start_package", ("Git",), "SYNO.Core.Package.Control", "start"),
    ("stop_package", ("Git",), "SYNO.Core.Package.Control", "stop"),
]
READS = [
    ("get_tasks", (), "SYNO.Core.TaskScheduler", "list"),
    ("_installed_packages", (), "SYNO.Core.Package", "list"),
]


@pytest.mark.parametrize(("name", "args", "api", "method"), WRITES)
async def test_writes_go_out_as_writes(name, args, api, method):
    """Only reads are sent again after a timeout; a write must never be one."""
    client, transport = make_client({(api, method): ok()})
    with contextlib.suppress(Exception):
        await getattr(client, name)(*args)
    assert transport.kind(api, method) == {"write"}


@pytest.mark.parametrize(("name", "args", "api", "method"), READS)
async def test_poll_reads_go_out_as_reads(name, args, api, method):
    client, transport = make_client({(api, method): ok({"tasks": [], "packages": []})})
    with contextlib.suppress(Exception):
        await getattr(client, name)(*args)
    assert transport.kind(api, method) == {"read"}
