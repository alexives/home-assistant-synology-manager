"""Synology Manager's NAS operations, sent through the one transport in api.py."""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta, timezone, tzinfo
from typing import Any

from packaging.version import InvalidVersion, Version
from synology_dsm.exceptions import SynologyDSMException, SynologyDSMRequestException

from .api import SynologyApiError, SynologyConnectionError, SynologyTransport

_LOGGER = logging.getLogger(__name__)

# How long the installed version may take to reach the target after the
# install/upgrade request (or its timeout).
INSTALL_CONFIRM_SECONDS = 600
# After a project build request times out, poll this often (seconds) and this
# many times for the rebuild to finish: 10 minutes in all.
BUILD_WAIT_INTERVAL = 10
BUILD_WAIT_ATTEMPTS = 60
# Polls in a row that must see the same services gone before the end of the
# wait accepts a build without them.
BUILD_GONE_STABLE_POLLS = 3
# Polls in a row that must see the build done.
BUILD_DONE_POLLS = 2

__all__ = ["SynologyApiError", "SynologyClient", "SynologyConnectionError"]

# Task Scheduler times ("2026-11-15 00:50") are NAS-local with no zone.
_TASK_TIME_FORMATS = ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M")


# DSM sends these codes without any error payload on package endpoints;
# keep them readable (the library's table had entries for them).
_DSM_ERROR_HINTS = {
    101: "no parameter of API, method or version",
    119: "invalid session / SID not found",
    120: "invalid parameter",
}


def _iter_exc_chain(err: BaseException):
    """Yield err and every exception it was raised from, cycle-safe."""
    seen: set[int] = set()
    cur: BaseException | None = err
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        yield cur
        cur = cur.__cause__ or cur.__context__


def _nas_not_ready_code(err: BaseException) -> int | None:
    """Return 498/499 when the exception chain says DSM itself is not ready.

    While booting or applying a system update, DSM answers every API call -
    login included - with error 499 ("system not ready" in DSM's own login
    JS) or 498 ("system upgrading"). The code sits on ``error_code``
    (SynologyApiError) or in the error dict of a py-synologydsm-api
    exception (a failed login).
    """
    for exc in _iter_exc_chain(err):
        code = getattr(exc, "error_code", None)
        if code is None and isinstance(exc, SynologyDSMException):
            info = exc.args[0] if exc.args and isinstance(exc.args[0], dict) else {}
            code = info.get("code")
        if code in (498, 499):
            return code
    return None


def _connection_dropped(err: BaseException) -> bool:
    """True when the exception chain says the connection died mid-request.

    py-synologydsm-api wraps aiohttp client errors (a closed connection,
    DSM's web stack going away during upgrade teardown) and timeouts in
    SynologyDSMRequestException.
    """
    dropped = (SynologyDSMRequestException, ConnectionError, asyncio.TimeoutError)
    return any(isinstance(exc, dropped) for exc in _iter_exc_chain(err))


def _timed_out(err: BaseException) -> bool:
    """True when the request got no answer in time (DSM may still apply it)."""
    return any(isinstance(exc, asyncio.TimeoutError) for exc in _iter_exc_chain(err))


def _split_image(image: str) -> tuple[str, str]:
    """Split an image reference into repository and tag.

    The tag follows the last ":" unless that ":" belongs to a registry port
    (``host:5000/img``); no tag means ``latest``. A digest reference
    (``img@sha256:...``) keeps the digest as its tag, so ``repo:tag`` matches
    no local image tag.
    """
    if "@" in image:
        repo, _, digest = image.partition("@")
        return repo, digest
    repo, sep, tag = image.rpartition(":")
    if not sep or "/" in tag:
        return image, "latest"
    return repo, tag


def _service_of(ctr: dict) -> str:
    """A container's compose service, or its name when it has no service label."""
    return (ctr.get("Labels") or {}).get("com.docker.compose.service", "") or ctr.get("name", "")


def _runs_local_image(ctr: dict, images: dict[str, dict]) -> bool:
    """True unless the image on disk for the container's tag has another ID."""
    repo, tag = _split_image(ctr.get("image", ""))
    local_id = images.get(f"{repo}:{tag}", {}).get("image_id", "")
    container_id = ctr.get("ImageID", "")
    return not (local_id and container_id and local_id != container_id)


@dataclass
class DsmUpdateInfo:
    """DSM firmware update information."""

    installed_version: str
    latest_version: str | None
    update_available: bool
    release_notes: str | None
    model: str | None = None
    serial: str | None = None


@dataclass
class UnmetDependency:
    """An installed dependency package that is older than an update requires."""

    package_id: str
    name: str
    requirement: str
    installed_version: str

    @property
    def description(self) -> str:
        """Plain-text description, e.g. "SynoCli Kernel Tools >= 2.0 (installed: 1.3-10)"."""
        return f"{self.name} {self.requirement} (installed: {self.installed_version})"


@dataclass
class PackageInfo:
    """Installed package information."""

    package_id: str
    display_name: str
    installed_version: str
    latest_version: str | None
    update_available: bool
    changelog: str | None
    is_running: bool | None
    third_party: bool = False
    distributor: str | None = None
    unmet_dependencies: list[UnmetDependency] = field(default_factory=list)

    @property
    def blocked_reason(self) -> str | None:
        """Plain-text reason the update cannot be installed yet, or None."""
        if not self.unmet_dependencies:
            return None
        needs = ", ".join(dep.description for dep in self.unmet_dependencies)
        return f"Needs {needs}. Update it first."[:255]


@dataclass
class ContainerInfo:
    """Docker container information."""

    name: str
    display_name: str
    image: str
    installed_version: str
    latest_version: str | None
    update_available: bool
    status: str
    project_name: str = ""


@dataclass
class ProjectInfo:
    """Docker compose project information."""

    project_id: str
    name: str
    display_name: str
    status: str


@dataclass
class ProjectUpdateInfo:
    """Update information for a compose project (aggregated across containers)."""

    project_name: str
    display_name: str
    project_id: str | None
    containers: list[ContainerInfo]
    update_available: bool
    images: list[str]


@dataclass
class TaskInfo:
    """A user-defined Task Scheduler task and its latest run."""

    task_id: int
    name: str
    task_type: str
    real_owner: str | None
    enabled: bool
    can_run: bool
    next_run: datetime | None
    last_run: datetime | None = None
    last_exit_type: str | None = None
    last_exit_code: int | None = None

    @property
    def runnable(self) -> bool:
        """True when Run is supported: a scheduled task DSM lets this account run.

        Triggered tasks (``event_script``, boot-up/shutdown) have no
        ``real_owner``, which ``SYNO.Core.TaskScheduler`` ``run`` needs.
        """
        return self.can_run and bool(self.real_owner) and not self.task_type.startswith("event")

    @property
    def last_result(self) -> str | None:
        """``running``, ``success``, or ``failed``; None before any run.

        Judged by the exit code, not DSM's ``exit_type``: DSM reports
        ``by_signal`` ("Interrupted" in its UI) for runs that simply exited
        non-zero (verified live: ``xargs``'s 123), so only ``running`` is
        taken from the exit type.
        """
        if self.last_exit_type == "running":
            return "running"
        if self.last_exit_code is None:
            return None
        return "success" if self.last_exit_code == 0 else "failed"

    @property
    def finished_exit_code(self) -> int | None:
        """Exit code of the latest finished run; None while running (DSM reports 0 then)."""
        return None if self.last_exit_type == "running" else self.last_exit_code


def _parse_task_time(value: str | None, tz: tzinfo) -> datetime | None:
    """Parse a NAS-local Task Scheduler time; None for blanks and "bootup"-style words."""
    if not value:
        return None
    for fmt in _TASK_TIME_FORMATS:
        try:
            return datetime.strptime(value, fmt).replace(tzinfo=tz)
        except ValueError:
            continue
    return None


def _latest_task_run(history: dict) -> dict | None:
    """Return the newest run record from ``get_history_status_list``."""
    runs = [r for r in history.get("data", []) or [] if isinstance(r, dict)]
    if not runs:
        return None
    return max(runs, key=lambda r: int(r.get("timestamp") or 0))


def _nas_utc_offset(run: dict) -> timezone | None:
    """Derive the NAS's UTC offset from a run record.

    Each record carries ``start_time`` in NAS-local time and ``timestamp`` as
    epoch seconds, so their difference is the NAS's offset at that run. This
    avoids mapping DSM's own time zone names to IANA names.
    """
    try:
        local = datetime.strptime(run["start_time"], _TASK_TIME_FORMATS[0])
        utc = datetime.fromtimestamp(int(run["timestamp"]), UTC).replace(tzinfo=None)
    except (KeyError, TypeError, ValueError):
        return None
    minutes = round((local - utc).total_seconds() / 60)
    return timezone(timedelta(minutes=minutes))


def apply_task_run(task: TaskInfo, run: dict | None) -> None:
    """Copy a run record from ``get_history_status_list`` onto the task."""
    if run is None:
        return
    try:
        task.last_run = datetime.fromtimestamp(int(run["timestamp"]), UTC)
    except (KeyError, TypeError, ValueError):
        task.last_run = None
    task.last_exit_type = run.get("exit_type")
    code = run.get("exit_code")
    task.last_exit_code = (
        int(code) if isinstance(code, int | str) and str(code).lstrip("-").isdigit() else None
    )


def _err_detail(err: Exception) -> str:
    """Extract a diagnosable message from any exception.

    Some exceptions stringify to "" (the text lives in ``error_message``),
    and DSM's reserved error codes (112-149) mean nothing without their
    number, so include the numeric code. py-synologydsm-api exceptions carry
    a dict with ``code``/``reason``/``details``. DSM 498/499 mean the NAS
    itself is booting or applying an update - say so instead of surfacing
    "499".
    """
    not_ready = _nas_not_ready_code(err)
    if not_ready is not None:
        return (
            f"DSM error {not_ready}: the NAS is not ready (starting up or "
            "applying a system update); it should recover on its own"
        )
    if isinstance(err, SynologyDSMException) and err.args and isinstance(err.args[0], dict):
        info = err.args[0]
        text = info.get("details") or info.get("reason") or type(err).__name__
        code = info.get("code")
        return f"DSM error {code}: {text}" if isinstance(code, int) and code > 0 else str(text)
    detail = getattr(err, "error_message", None) or str(err) or type(err).__name__
    code = getattr(err, "error_code", None)
    if code is not None:
        detail = f"DSM error {code}: {detail}"
    return detail


def _prettify(name: str) -> str:
    """Convert a container/project name to a human-readable title."""
    return name.replace("-", " ").replace("_", " ").title()


def _container_display_name(
    container_name: str,
    project: str,
    service: str,
    project_counts: dict[str, int],
) -> str:
    """Build a display name from compose project and service labels."""
    if not project:
        return _prettify(container_name)
    if project_counts.get(project, 1) == 1:
        return _prettify(project)
    return f"{_prettify(project)} - {_prettify(service or container_name)}"


def _version_key(version: str) -> tuple[Version, int]:
    """Sort key for Synology package versions such as "2.0-11" (base version, build)."""
    base, _, build = version.partition("-")
    return Version(base), int(build) if build.isdigit() else 0


_DEP_OPS = {
    ">=": lambda a, b: a >= b,
    ">": lambda a, b: a > b,
    "<=": lambda a, b: a <= b,
    "<": lambda a, b: a < b,
    "=": lambda a, b: a == b,
    "==": lambda a, b: a == b,
}


def _outdated_dependencies(
    deppkgs: Any, installed: dict[str, tuple[str, str]]
) -> list[UnmetDependency]:
    """Installed dependency packages whose version does not meet the catalog constraint.

    deppkgs comes from the Package Center catalog, e.g.
    {"synocli-kernel": {">=": "2.0"}}; installed maps package ID to (name, version).
    Dependencies that are not installed are skipped: upgrade_package() installs
    those first, as the Package Center wizard does. A constraint that cannot be
    parsed is treated as met.
    """
    if not isinstance(deppkgs, dict):
        return []
    outdated = []
    for dep_id, constraints in deppkgs.items():
        if dep_id not in installed or not isinstance(constraints, dict):
            continue
        name, version = installed[dep_id]
        for op, required in constraints.items():
            check = _DEP_OPS.get(op)
            if check is None:
                continue
            try:
                ok = check(_version_key(version), _version_key(str(required)))
            except InvalidVersion:
                continue
            if not ok:
                outdated.append(UnmetDependency(dep_id, name, f"{op} {required}", version))
    return outdated


def _is_newer(candidate: str, installed: str) -> bool:
    """Return True if candidate is a newer version than installed.

    Synology versions are ``X.Y.Z-BUILD``. The build suffix is significant -
    updates often bump only the build (e.g. ``1.5.2-1831`` -> ``1.5.2-1832``) -
    so compare it when the leading version is equal.
    """
    if not candidate or candidate == installed:
        return False
    try:
        cand_ver = Version(candidate.split("-")[0])
        inst_ver = Version(installed.split("-")[0])
    except InvalidVersion:
        return candidate != installed
    if cand_ver != inst_ver:
        return cand_ver > inst_ver
    cand_build = candidate.split("-", 1)[1] if "-" in candidate else ""
    inst_build = installed.split("-", 1)[1] if "-" in installed else ""
    try:
        return int(cand_build) > int(inst_build)
    except ValueError:
        return cand_build > inst_build


class SynologyClient:
    """Synology Manager's NAS operations.

    Holds no session of its own: every request goes through the transport,
    which reuses the synology_dsm entry's session and owns the only
    reconnect-and-retry logic. Request parameters mirror what synology-api
    (used before 0.8.0) and DSM's own UI send.
    """

    def __init__(self, transport: SynologyTransport) -> None:
        self._api = transport

    @property
    def configuration_url(self) -> str | None:
        """URL of the DSM web UI, for the NAS device page."""
        return self._api.configuration_url

    @property
    def has_docker(self) -> bool:
        """True when the NAS offers the Container Manager API."""
        return "SYNO.Docker.Container" in self._api.available_apis

    async def refresh_available_apis(self) -> None:
        """Read the NAS's API table again (e.g. after Container Manager was installed)."""
        await self._api.refresh_apis()

    async def get_dsm_update(self) -> DsmUpdateInfo:
        """Check for DSM firmware updates.

        On DSM 7 the upgrade check nests its payload under ``data.update``
        (e.g. ``{"update": {"available": true, "version": "DSM 7.3.2-86009
        Update 4", ...}}``) and does not include the installed version, which
        comes from a separate SYNO.DSM.Info getinfo call (``version_string``).
        """
        info = await self._api.read("SYNO.Core.Upgrade.Server", "check")
        update = info.get("data", {}).get("update", {})
        available = update.get("available", False)
        dsm_info = await self._api.read("SYNO.DSM.Info", "getinfo", version=2)
        info_data = dsm_info.get("data", {})
        return DsmUpdateInfo(
            installed_version=info_data.get("version_string", ""),
            latest_version=update.get("version", None) if available else None,
            update_available=available,
            release_notes=update.get("release_note", None),
            model=info_data.get("model") or None,
            serial=info_data.get("serial") or None,
        )

    async def _get_package_status(self) -> dict[str, dict[str, Any]]:
        """Fetch per-package status and startable flags via compound API.

        Returns a dict keyed by package ID with 'status' and 'startable' values.
        """
        try:
            result = await self._compound_request(
                "SYNO.Core.Package",
                "list",
                2,
                params={"additional": ["status", "startable"]},
            )
            return {
                pkg["id"]: pkg.get("additional", {})
                for pkg in result.get("packages", [])
                if isinstance(pkg, dict) and pkg.get("id")
            }
        except Exception as err:
            _LOGGER.warning(
                "Package status fetch failed, running/stopped state unavailable: %s",
                _err_detail(err),
                exc_info=True,
            )
            return {}

    async def _installed_packages(self) -> list[dict]:
        """``SYNO.Core.Package`` ``list``: the installed packages."""
        result = await self._api.read("SYNO.Core.Package", "list")
        packages = result.get("data", {}).get("packages", [])
        return [p for p in packages if isinstance(p, dict)]

    async def get_packages(self) -> list[PackageInfo]:
        """List all installed packages with update status."""
        installed_data = await self._installed_packages()

        installable_map = await self._installable_map()

        status_map = await self._get_package_status()

        installed_map = {
            pkg["id"]: (pkg.get("name", pkg["id"]), pkg.get("version", ""))
            for pkg in installed_data
            if pkg.get("id")
        }

        packages = []
        for pkg in installed_data:
            pkg_id = pkg.get("id", "")
            installed_ver = pkg.get("version", "")
            installable_pkg = installable_map.get(pkg_id, {})
            latest_ver = installable_pkg.get("version", "") if installable_pkg else None
            update_available = _is_newer(latest_ver, installed_ver) if latest_ver else False

            outdated = (
                _outdated_dependencies(installable_pkg.get("deppkgs"), installed_map)
                if update_available
                else []
            )

            pkg_status = status_map.get(pkg_id, {})
            if pkg_status.get("startable"):
                is_running = pkg_status.get("status") == "running"
            else:
                is_running = None

            packages.append(
                PackageInfo(
                    package_id=pkg_id,
                    display_name=pkg.get("name", pkg_id),
                    installed_version=installed_ver,
                    latest_version=latest_ver if update_available else installed_ver,
                    update_available=update_available,
                    changelog=installable_pkg.get("changelog") if installable_pkg else None,
                    is_running=is_running,
                    third_party=installable_pkg.get("source") == "others",
                    distributor=installable_pkg.get("distributor") or None,
                    unmet_dependencies=outdated,
                )
            )
        return packages

    async def _list_containers(self) -> list[dict]:
        """``SYNO.Docker.Container`` ``list``: every container."""
        result = await self._api.read(
            "SYNO.Docker.Container", "list", {"limit": -1, "offset": 0, "type": "all"}
        )
        return [c for c in result.get("data", {}).get("containers", []) if isinstance(c, dict)]

    async def _list_projects(self) -> dict[str, dict]:
        """``SYNO.Docker.Project`` ``list``: compose projects keyed by id."""
        result = await self._api.read("SYNO.Docker.Project", "list")
        data = result.get("data", {})
        return data if isinstance(data, dict) else {}

    async def _list_images(self) -> dict[str, dict]:
        """``SYNO.Docker.Image`` ``list``: local images keyed ``repo:tag``.

        Each value has ``upgradable`` (DSM's registry check) and ``image_id``.
        Raises when the list fails.
        """
        images = await self._api.read(
            "SYNO.Docker.Image", "list", {"limit": -1, "offset": 0, "show_dsm": False}
        )
        image_info: dict[str, dict] = {}
        for img in images.get("data", {}).get("images", []):
            if not isinstance(img, dict):
                continue
            repo = img.get("repository", "")
            image_id = img.get("id", "")
            for tag in img.get("tags", []):
                if tag == "<none>":
                    continue
                image_info[f"{repo}:{tag}"] = {
                    "upgradable": img.get("upgradable", False),
                    "image_id": image_id,
                }
        return image_info

    async def get_containers(self) -> list[ContainerInfo]:
        """List all Docker containers with update status."""
        if not self.has_docker:
            return []

        data = await self._list_containers()

        try:
            image_info = await self._list_images()
        except Exception as err:
            image_info = {}
            _LOGGER.warning(
                "Image list failed, container update detection degraded: %s",
                _err_detail(err),
                exc_info=True,
            )

        project_counts: dict[str, int] = {}
        parsed: list[tuple[dict, str, str]] = []
        for ctr in data:
            if ctr.get("status", "") != "running":
                continue
            image = ctr.get("image", "")
            if image.startswith("sha256:"):
                continue
            labels = ctr.get("Labels", {})
            project = labels.get("com.docker.compose.project", "")
            service = labels.get("com.docker.compose.service", "")
            if project:
                project_counts[project] = project_counts.get(project, 0) + 1
            parsed.append((ctr, project, service))

        containers = []
        for ctr, project, service in parsed:
            image = ctr.get("image", "")
            repo, tag = _split_image(image)
            info = image_info.get(f"{repo}:{tag}", {})
            update_available = bool(info.get("upgradable"))

            if not update_available:
                local_image_id = info.get("image_id", "")
                container_image_id = ctr.get("ImageID", "")
                if local_image_id and container_image_id and local_image_id != container_image_id:
                    update_available = True

            if "@" in image:
                # Pinned by digest: show it short, like the image IDs, after
                # the tag when the reference has one (org/app:1@sha256:...).
                name_part = image.partition("@")[0]
                name_repo, name_tag = _split_image(name_part)
                tag = (
                    (name_tag if name_repo != name_part else "") + "@" + tag.rpartition(":")[2][:12]
                )

            if update_available:
                local_short = ctr.get("ImageID", "")[-12:]
                local_image_id = info.get("image_id", "")
                container_image_id = ctr.get("ImageID", "")
                installed_version = f"{tag} ({local_short})" if local_short else tag
                if local_image_id and local_image_id != container_image_id:
                    latest_version = f"{tag} ({local_image_id[-12:]})"
                else:
                    latest_version = f"{tag} (update available)"
            else:
                installed_version = tag
                latest_version = tag

            display_name = _container_display_name(
                ctr.get("name", ""), project, service, project_counts
            )

            containers.append(
                ContainerInfo(
                    name=ctr.get("name", ""),
                    display_name=display_name,
                    image=image,
                    installed_version=installed_version,
                    latest_version=latest_version,
                    update_available=update_available,
                    status=ctr.get("status", "unknown"),
                    project_name=project,
                )
            )
        return containers

    @staticmethod
    def group_container_updates(
        containers: list[ContainerInfo], projects: list[ProjectInfo]
    ) -> tuple[list[ProjectUpdateInfo], list[ContainerInfo]]:
        """Group containers into project-level updates and standalone containers.

        Returns (project_updates, standalone_containers).
        """
        project_id_by_name = {p.name: p.project_id for p in projects}

        grouped: dict[str, list[ContainerInfo]] = {}
        standalone: list[ContainerInfo] = []

        for ctr in containers:
            if ctr.project_name:
                grouped.setdefault(ctr.project_name, []).append(ctr)
            else:
                standalone.append(ctr)

        project_updates = []
        for proj_name, ctrs in grouped.items():
            project_updates.append(
                ProjectUpdateInfo(
                    project_name=proj_name,
                    display_name=_prettify(proj_name),
                    project_id=project_id_by_name.get(proj_name),
                    containers=ctrs,
                    update_available=any(c.update_available for c in ctrs),
                    images=[c.image for c in ctrs],
                )
            )

        return project_updates, standalone

    async def get_projects(self) -> list[ProjectInfo]:
        """List all Docker compose projects."""
        if not self.has_docker:
            return []

        # Raise on failure so the coordinator records the source as failed:
        # an empty list would read as "every project was deleted" and remove
        # the project devices.
        projects = []
        for pid, proj in (await self._list_projects()).items():
            if not isinstance(proj, dict):
                continue
            name = proj.get("name", "")
            status = proj.get("status", "unknown")
            projects.append(
                ProjectInfo(
                    project_id=pid,
                    name=name,
                    display_name=_prettify(name),
                    status=status,
                )
            )
        return projects

    async def _compound_request(
        self, api: str, method: str, version: int, params: dict | None = None
    ) -> dict:
        """Send a request via the SYNO.Entry.Request compound API wrapper.

        APIs with requestFormat=JSON only work through this wrapper,
        not via direct GET/POST.
        """
        inner: dict[str, Any] = {"api": api, "method": method, "version": version}
        if params:
            inner.update(params)
        results = await self._api.compound([inner])
        result = (results or [{}])[0]
        if not result.get("success"):
            raise RuntimeError(f"{api} {method} failed: {result}")
        return result.get("data", {})

    async def _compound_requests(self, requests: list[dict[str, Any]]) -> list[dict]:
        """Send several requests in order in one SYNO.Entry.Request call.

        DSM stops at the first failed request; this raises RuntimeError with
        its result. Returns the data of each request.
        """
        results = await self._api.compound(requests, sequential=True)
        for request, result in zip(requests, results, strict=False):
            if not result.get("success"):
                raise RuntimeError(f"{request['api']} {request['method']} failed: {result}")
        if len(results) < len(requests):
            raise RuntimeError(
                f"Compound request returned {len(results)} of {len(requests)} results"
            )
        return [result.get("data", {}) for result in results]

    async def _compound_project_request(self, method: str, params: dict | None = None) -> dict:
        """Send a SYNO.Docker.Project request via the compound API."""
        return await self._compound_request("SYNO.Docker.Project", method, 1, params)

    async def _build_project(self, project_id: str) -> dict:
        """Rebuild a compose project (recreate containers from local images).

        Calls build twice: the first recreates containers with new images but
        Synology may assign hash-prefixed names. The second normalizes names
        back to those declared in the compose file.
        """
        services, old_ids = await self._project_snapshot(project_id)
        try:
            result = await self._compound_project_request("build", {"id": project_id})
        except Exception as err:
            # A build that recreates containers can outlast the library's 60 s
            # request timeout while DSM keeps going: wait for the result
            # instead of reporting a failure.
            if not _timed_out(err):
                raise
            await self._wait_for_project_build(project_id, services, old_ids)
            result = {}
        try:
            await self._compound_project_request("build", {"id": project_id})
        except Exception:
            _LOGGER.debug("Second build (name normalization) failed", exc_info=True)
        return result

    async def _project_snapshot(self, project_id: str) -> tuple[set[str], set[str]]:
        """A project before a build: its running services and all container ids.

        Best effort: empty sets let the post-timeout wait accept any running
        container set.
        """
        try:
            project = (await self._list_projects()).get(project_id)
            if not isinstance(project, dict):
                return set(), set()
            name = project.get("name", project_id)
            containers = [
                ctr
                for ctr in await self._list_containers()
                if (ctr.get("Labels") or {}).get("com.docker.compose.project") == name
            ]
        except Exception as err:
            _LOGGER.debug(
                "Reading the containers of project %s failed: %s", project_id, _err_detail(err)
            )
            return set(), set()
        services = {_service_of(ctr) for ctr in containers if ctr.get("status") == "running"}
        return services, {str(ctr["id"]) for ctr in containers if ctr.get("id")}

    async def _wait_for_project_build(
        self, project_id: str, services: set[str], old_ids: set[str]
    ) -> None:
        """Wait until a project rebuilt after its build request timed out.

        Done means the project is running, every service that ran before the
        build runs again, and each running container uses the image on disk
        for its tag (compared by image ID only: DSM's ``upgradable`` flag
        tracks the registry, which a rebuild from disk never clears). A failed
        read counts as not done yet.

        At the end of the wait, a service that ran before the build and now
        has no container, or only one from before the build that no longer
        runs, was removed from the compose file (a build gives every service
        it still declares a new container): if the
        last polls all saw everything else done with the same services gone,
        the build counts as done with a warning. Checked only then, and only
        when stable, so a slow rebuild never ends the wait early. A service
        whose new container exists but doesn't run (the new image doesn't
        start) still fails the update; a container that was there before the
        build (``old_ids``, e.g. the orphan of a removed service) doesn't count.
        Done needs two polls in a row, so a crash-looping container caught in
        a short ``running`` window doesn't pass.
        """
        name = project_id
        last_err: Exception | None = None
        # Per poll: the services gone when everything else was done, else None.
        gone_by_poll: list[frozenset[str] | None] = []
        stuck: dict[str, str] = {}
        done_polls = 0
        for attempt in range(BUILD_WAIT_ATTEMPTS):
            await asyncio.sleep(BUILD_WAIT_INTERVAL)
            gone_by_poll.append(None)
            stuck = {}
            done = False
            try:
                project = (await self._list_projects()).get(project_id)
                # Only the latest poll's failure explains a timeout; a read
                # failure from an earlier poll would blame the wrong cause.
                last_err = None
                if not isinstance(project, dict):
                    # Also while the build has the project torn down; poll on.
                    continue
                name = project.get("name", project_id)
                if str(project.get("status", "")).lower() != "running":
                    continue
                images = await self._list_images()
                containers = [
                    ctr
                    for ctr in await self._list_containers()
                    if (ctr.get("Labels") or {}).get("com.docker.compose.project") == name
                ]
                running = [ctr for ctr in containers if ctr.get("status") == "running"]
                running_services = {_service_of(ctr) for ctr in running}
                missing = services - running_services
                # New containers of missing services that don't run; recorded
                # before the checks below so the error can name them.
                stuck = {
                    _service_of(ctr): str(ctr.get("status", "unknown"))
                    for ctr in containers
                    if _service_of(ctr) in missing and str(ctr.get("id", "")) not in old_ids
                }
                if not running or not all(_runs_local_image(ctr, images) for ctr in running):
                    continue
                if not missing:
                    # No continue here: the check after the try must run.
                    done = True
                else:
                    gone_by_poll[-1] = frozenset(missing - set(stuck))
            except Exception as err:
                last_err = err
                _LOGGER.debug(
                    "Project %s build poll %d failed: %s", name, attempt + 1, _err_detail(err)
                )
            finally:
                # Also on an early continue, so a poll that wasn't done resets it.
                done_polls = done_polls + 1 if done else 0
            if done_polls >= BUILD_DONE_POLLS:
                _LOGGER.debug("Project %s build finished after the timeout", name)
                return
        last = gone_by_poll[-BUILD_GONE_STABLE_POLLS:]
        if (
            not stuck
            and len(last) == BUILD_GONE_STABLE_POLLS
            and last[0]
            and all(gone == last[0] for gone in last)
        ):
            _LOGGER.warning(
                "Project %s rebuilt without these services, which have no new container "
                "(removed from the compose file?): %s",
                name,
                ", ".join(sorted(last[0])),
            )
            return
        if stuck:
            raise RuntimeError(
                f"Project {name} rebuilt, but these services did not start: "
                + ", ".join(f"{svc} ({status})" for svc, status in sorted(stuck.items()))
                + "; check them in Container Manager"
            )
        message = (
            f"The build of project {name} did not finish within "
            f"{BUILD_WAIT_ATTEMPTS * BUILD_WAIT_INTERVAL // 60} minutes; "
            "check it in Container Manager"
        )
        if last_err is not None:
            message += f" (last check failed: {_err_detail(last_err)})"
        raise RuntimeError(message) from last_err

    async def _get_project_containers(self, project_name: str) -> list[str]:
        """Get container names belonging to a compose project."""
        names = [
            ctr.get("name", "")
            for ctr in await self._list_containers()
            if ctr.get("Labels", {}).get("com.docker.compose.project", "") == project_name
        ]
        return [n for n in names if n]

    async def _get_project_name(self, project_id: str) -> str | None:
        """Resolve project UUID to project name."""
        proj = (await self._list_projects()).get(project_id)
        if proj:
            return proj.get("name")
        return None

    async def _container_action(self, action: str, name: str) -> None:
        """Start or stop one container."""
        await self._api.write("SYNO.Docker.Container", action, {"name": name})

    async def _container_fallback(self, project_id: str, action: str) -> None:
        """Start/stop individual containers when the project API fails."""
        name = await self._get_project_name(project_id)
        if not name:
            raise RuntimeError(f"Project {project_id} not found")
        for ctr in await self._get_project_containers(name):
            await self._container_action(action, ctr)

    async def start_project(self, project_id: str) -> None:
        """Start a compose project."""
        await self._wait_for_container_manager()
        try:
            await self._compound_project_request("start", {"id": project_id})
        except Exception as err:
            _LOGGER.warning(
                "Project start via SYNO.Docker.Project failed (%s), "
                "falling back to container-level start",
                _err_detail(err),
            )
            await self._container_fallback(project_id, "start")

    async def stop_project(self, project_id: str) -> None:
        """Stop a compose project."""
        await self._wait_for_container_manager()
        try:
            await self._compound_project_request("stop", {"id": project_id})
        except Exception as err:
            _LOGGER.warning(
                "Project stop via SYNO.Docker.Project failed (%s), "
                "falling back to container-level stop",
                _err_detail(err),
            )
            await self._container_fallback(project_id, "stop")

    async def start_package(self, package_id: str) -> None:
        """Start a package."""
        await self._api.write("SYNO.Core.Package.Control", "start", {"id": package_id}, version=1)

    async def stop_package(self, package_id: str) -> None:
        """Stop a package."""
        await self._api.write("SYNO.Core.Package.Control", "stop", {"id": package_id}, version=1)

    async def upgrade_dsm(self) -> None:
        """Download the pending DSM update, then trigger the install.

        Mirrors what DSM's own Update & Restore UI sends (captured from
        admin_center.js on DSM 7.3.2): start the download via
        SYNO.Core.Upgrade.Server.Download (target "update"), poll its
        progress until "finished", then fire SYNO.Core.Upgrade start with
        force=true and type "server". The install reboots the NAS. These
        write methods reject GET (error 101), so they go out as POST.
        """
        await self._api.write(
            "SYNO.Core.Upgrade.Server.Download",
            "start",
            {"target": "update", "need_auto_smallupdate": True},
            version=2,
            post=True,
        )

        for _ in range(240):
            progress = await self._api.read(
                "SYNO.Core.Upgrade.Server.Download",
                "progress",
                {"need_download_target": True},
                version=2,
            )
            status = progress.get("data", {}).get("status", "")
            if status == "finished":
                break
            if status in ("failed", "stopped"):
                raise RuntimeError(f"DSM update download {status}")
            await asyncio.sleep(5)
        else:
            raise RuntimeError("DSM update download did not finish within timeout")

        try:
            await self._api.write(
                "SYNO.Core.Upgrade",
                "start",
                {"force": True, "type": "server"},
                version=1,
                post=True,
            )
        except Exception as err:
            # Once DSM accepts the start it tears down its web stack, so a
            # dropped connection or 498/499 here means the upgrade is running
            # (verified live: 7.3.2 -> 7.4.1 applied while this call "failed").
            # A bare connection drop could also be a network blip that ate the
            # POST, so confirm the NAS actually went dark before calling it done.
            confirmed = _nas_not_ready_code(err) is not None or (
                _connection_dropped(err) and await self._nas_went_dark()
            )
            if confirmed:
                _LOGGER.info(
                    "DSM upgrade started; the NAS is applying the update and will reboot (%s)",
                    _err_detail(err),
                )
                return
            raise

    async def _nas_went_dark(self) -> bool:
        """Distinguish upgrade teardown from a network blip after a dropped POST.

        Give DSM a moment to enter its pre-upgrade state, then probe it (the
        transport logs in again if the session is gone): an unreachable or
        not-ready NAS confirms the upgrade is running, while a healthy NAS
        that still reports the update as pending means the start request
        never landed.
        """
        await asyncio.sleep(30)
        try:
            dsm = await self.get_dsm_update()
        except Exception:
            return True
        return not dsm.update_available

    async def _raw_entry_post(
        self, api: str, version: int | str, method: str, payload: dict[str, Any]
    ) -> dict:
        """POST to entry.cgi, JSON-encoding every payload value.

        DSM's own UI JSON-stringifies every non-string param of these
        requests; bare strings and Python-style bools fail with error 120
        reason "type" (verified live). Returns DSM's body without raising on
        success=false: some callers need the error payload.
        """
        return await self._api.write(
            api,
            method,
            payload,
            version=int(version),
            post=True,
            json_values=True,
            raise_on_error=False,
        )

    async def _installation_request(
        self, package_id: str, step: str, params: dict, *, timeout_ok: bool = False
    ) -> dict:
        """Send a ``SYNO.Core.Package.Installation`` write, surfacing DSM errors.

        Raw responses keep the error payload - ``errors.name``/``reason`` say
        which param DSM disliked, and reserved-range codes keep their number.
        With ``timeout_ok``, a request that gets no answer in time counts as
        sent: DSM applies quick install/upgrade requests synchronously and
        can answer after the connection's time limit, and the caller then
        confirms the result from the installed version.
        """
        payload = dict(params)
        method = payload.pop("method", "")
        version = payload.pop("version", 1)
        try:
            result = await self._raw_entry_post(
                "SYNO.Core.Package.Installation", version, method, payload
            )
        except Exception as err:
            if timeout_ok and _timed_out(err):
                _LOGGER.info(
                    "Package %s %s got no answer in time; confirming from the installed version",
                    package_id,
                    step,
                )
                return {"success": True, "data": {}}
            detail = _err_detail(err)
            _LOGGER.warning("Package %s %s failed: %s", package_id, step, detail)
            raise RuntimeError(f"Package {package_id} {step} failed: {detail}") from err
        if not result.get("success"):
            error = result.get("error", {})
            code = error.get("code")
            detail_body = error.get("errors") or _DSM_ERROR_HINTS.get(code, "no detail")
            detail = f"DSM error {code}: {detail_body}"
            _LOGGER.warning("Package %s %s failed: %s", package_id, step, detail)
            raise RuntimeError(f"Package {package_id} {step} failed: {detail}")
        return result

    async def _catalog(self, *, third_party: bool) -> list[dict]:
        """``SYNO.Core.Package.Server`` ``list``: one Package Center catalog.

        ``blloadothers`` false returns only Synology packages; true returns
        only third-party ones (package sources added in Package Center).
        """
        response = await self._api.read(
            "SYNO.Core.Package.Server",
            "list",
            {"blforcereload": False, "blloadothers": third_party},
        )
        packages = response.get("data", {}).get("packages", [])
        if not isinstance(packages, list):
            return []
        return [p for p in packages if isinstance(p, dict) and p.get("id")]

    async def _installable_map(self) -> dict[str, dict]:
        """Fetch the installable feed once, keyed by package id.

        Merges the Synology catalog with the third-party catalog (package
        sources added in Package Center, e.g. SynoCommunity). Synology
        entries win when an id is in both.
        """
        merged = {p["id"]: p for p in await self._catalog(third_party=False)}
        for pkg in await self._third_party_installable():
            merged.setdefault(pkg["id"], pkg)
        return merged

    async def _third_party_installable(self) -> list[dict]:
        """Packages from third-party sources (source "others"), best-effort."""
        try:
            return await self._catalog(third_party=True)
        except Exception as err:
            _LOGGER.warning(
                "Third-party package catalog fetch failed, their updates are unavailable: %s",
                _err_detail(err),
            )
            return []

    async def _installation_check(self, pkg_info: dict) -> dict:
        """Mirror Package Center's pre-upgrade check, keeping the error payload.

        ``SYNO.Core.Package.Installation`` ``check`` v2 answers error 4526
        whose ``errors.uninstall_packages`` lists the dependency packages the
        wizard would install first (verified live: Contacts 1.0.11 requires
        Node.js_v22), so success=false is an expected answer here.
        """
        payload: dict[str, Any] = {
            "id": pkg_info.get("id", ""),
            "ver": pkg_info.get("version", ""),
            "blupgrade": True,
        }
        for key in ("deppkgs", "depsers", "conflictpkgs", "breakpkgs", "replacepkgs"):
            value = pkg_info.get(key)
            if value is not None:
                payload[key] = value
        return await self._raw_entry_post("SYNO.Core.Package.Installation", 2, "check", payload)

    async def _missing_dependencies(self, pkg_info: dict) -> list[str]:
        """Dependency packages that must be installed before this upgrade.

        Best-effort: if the check itself fails, proceed and let the upgrade
        surface its own error. DSM sends ``uninstall_packages`` as a dict of
        missing package ids, or "" when nothing is missing - tolerate any
        shape, since empty collections arrive as "" in this payload.
        """
        try:
            result = await self._installation_check(pkg_info)
        except Exception as err:
            _LOGGER.warning(
                "Pre-upgrade dependency check for %s failed, proceeding without it: %s",
                pkg_info.get("id"),
                _err_detail(err),
            )
            return []
        error = result.get("error") if isinstance(result.get("error"), dict) else {}
        errors_payload = error.get("errors")
        missing = (
            errors_payload.get("uninstall_packages") if isinstance(errors_payload, dict) else None
        )
        if isinstance(missing, (dict, list)) and missing:
            return list(missing)
        if not result.get("success") and error.get("code") != 4526:
            # 4526 is the expected "wizard info" answer; anything else means
            # the check itself misfired - don't let best-effort hide it.
            _LOGGER.warning(
                "Pre-upgrade dependency check for %s returned DSM error %s, proceeding without it",
                pkg_info.get("id"),
                error.get("code"),
            )
        return []

    async def _run_package_operation(self, package_id: str, pkg_info: dict, method: str) -> None:
        """Download an SPK then apply it via Package Center's quick request.

        ``method`` is ``upgrade`` for installed packages and ``install`` for
        new ones (dependencies) - the same split Package Center makes.
        """
        target_ver = pkg_info.get("version", "")
        is_syno = pkg_info.get("source") == "syno"
        beta = bool(pkg_info.get("beta", False))

        # Step 1: download the SPK to the NAS; this returns a task id.
        download = await self._installation_request(
            package_id,
            "download",
            {
                "method": method,
                "version": 1,
                "operation": method,
                "name": package_id,
                "url": pkg_info.get("link", ""),
                "checksum": pkg_info.get("md5", ""),
                "filesize": pkg_info.get("size", 0),
                "type": pkg_info.get("type", 0),
                "blqinst": False,
                "is_syno": is_syno,
                "beta": beta,
            },
        )
        task_id = download.get("data", {}).get("taskid", "")
        if not task_id:
            raise RuntimeError(
                f"Package {package_id} download did not return a task id: {download}"
            )

        # Step 2: wait for the download to finish.
        for _ in range(120):
            status = await self._api.read(
                "SYNO.Core.Package.Installation", "status", {"task_id": task_id}, version=1
            )
            if status.get("data", {}).get("finished"):
                break
            await asyncio.sleep(2)
        else:
            raise RuntimeError(f"Package {package_id} download did not finish within timeout")

        # Step 3: resolve the target volume.
        checked = await self._api.read(
            "SYNO.Core.Package.Installation",
            "check",
            {
                "id": package_id,
                "install_type": "",
                "install_on_cold_storage": False,
                "blCheckDep": False,
                "replacepkgs": {},
            },
        )
        volume_path = checked.get("data", {}).get("volume_path", "")

        if not is_syno:
            # Third-party packages are usually unsigned; DSM silently ignores the
            # quick request for them (verified live: SynoCommunity packages).
            await self._apply_downloaded_package(package_id, task_id, method, volume_path)
        else:
            await self._quick_apply(package_id, method, volume_path, is_syno, beta)

        # Step 5: confirm the installed version reaches the target. The apply
        # request can end at the 60 s request timeout while DSM keeps going;
        # this covers the 10 minutes 0.7 waited on that request.
        for _ in range(INSTALL_CONFIRM_SECONDS // 2):
            for pkg in await self._installed_packages():
                if pkg.get("id") == package_id and pkg.get("version") == target_ver:
                    return
            await asyncio.sleep(2)

        if method == "install":
            # A dependency that never confirms would be blindly re-downloaded
            # and re-installed by the caller's retry loop; fail it instead.
            raise RuntimeError(f"Package {package_id} install did not complete within timeout")
        _LOGGER.warning("Package %s %s did not complete within timeout", package_id, method)

    async def _apply_downloaded_package(
        self, package_id: str, task_id: str, method: str, volume_path: str
    ) -> None:
        """Install a downloaded SPK the way Package Center's wizard does.

        Mirrors PkgManApp.js ``_onRequestInstall``: ``Installation.Download``
        ``check`` validates the file and reports ``codesign_error`` (e.g. 4532,
        unknown publisher); then one compound request sends ``check`` v2 and
        the install/upgrade with the downloaded file's ``path``. Package Center
        asks the user to agree to a codesign error and then sends
        ``check_codesign: false``; this is only used for third-party packages,
        which come from a package source the user added. Verified live on
        DSM 7.4 with SynoCommunity packages.
        """
        checked = await self._raw_entry_post(
            "SYNO.Core.Package.Installation.Download", 1, "check", {"taskid": task_id}
        )
        if not checked.get("success"):
            raise RuntimeError(
                f"Package {package_id} download check failed: {checked.get('error')}"
            )
        data = checked.get("data", {})
        codesign_error = data.get("codesign_error")
        if codesign_error:
            _LOGGER.info(
                "Package %s has codesign error %s (third-party package); installing it "
                "as Package Center does after the user agrees",
                package_id,
                codesign_error,
            )
        api = "SYNO.Core.Package.Installation"
        try:
            await self._compound_requests(
                [
                    {
                        "api": api,
                        "method": "check",
                        "version": 2,
                        "id": package_id,
                        "install_type": data.get("install_type", ""),
                        "install_on_cold_storage": data.get("install_on_cold_storage", False),
                        "breakpkgs": None,
                        "blCheckDep": False,
                        "replacepkgs": None,
                    },
                    {
                        "api": api,
                        "method": method,
                        "version": 1,
                        "volume_path": volume_path,
                        "path": data.get("filename", ""),
                        "extra_values": "{}",
                        "type": 0,
                        "check_codesign": not codesign_error,
                        "force": True,
                        "installrunpackage": True,
                    },
                ]
            )
        except Exception as err:
            if _timed_out(err):
                _LOGGER.info(
                    "Package %s install got no answer in time; confirming from the "
                    "installed version",
                    package_id,
                )
                return
            detail = _err_detail(err)
            _LOGGER.warning("Package %s install failed: %s", package_id, detail)
            raise RuntimeError(f"Package {package_id} install failed: {detail}") from err

    async def _quick_apply(
        self, package_id: str, method: str, volume_path: str, is_syno: bool, beta: bool
    ) -> None:
        """Apply a downloaded Synology package via Package Center's quick request."""
        await self._installation_request(
            package_id,
            "install",
            {
                "method": method,
                "version": 1,
                "name": package_id,
                "blqinst": True,
                "volume_path": volume_path,
                "is_syno": is_syno,
                "beta": beta,
                "installrunpackage": True,
            },
            timeout_ok=True,
        )

    async def upgrade_package(self, package_id: str) -> None:
        """Upgrade a package via the DSM download-then-upgrade flow.

        Both write requests use method ``upgrade``: DSM 7.3.2 rejects method
        ``install`` for an already-installed package with reserved error 120.
        The requests mirror what Package Center's ``_onRequestDownload`` and
        ``_onRequestQuickInstall`` send (captured from PkgManApp.js).

        Missing dependency packages are fresh-installed first, exactly like
        Package Center's wizard (verified live: Contacts 1.0.11 requires
        Node.js_v22; DSM answers the pre-upgrade check with error 4526 until
        it is installed).
        """
        feed = await self._installable_map()
        pkg_info = feed.get(package_id)
        if pkg_info is None:
            raise RuntimeError(f"Package {package_id} not found in installable list")
        _LOGGER.debug("Upgrading package %s to %s", package_id, pkg_info.get("version", ""))

        # The raise must come from a re-check, never right after an install -
        # installing on the final round and then failing would report an
        # upgrade that may have just become viable.
        for attempt in range(3):
            missing = await self._missing_dependencies(pkg_info)
            if not missing:
                break
            if attempt == 2:
                raise RuntimeError(
                    f"Package {package_id} still has unmet dependencies after installing {missing}"
                )
            for dep_id in missing:
                dep_info = feed.get(dep_id)
                if dep_info is None:
                    raise RuntimeError(
                        f"Dependency {dep_id} of {package_id} not found in installable list"
                    )
                _LOGGER.info("Package %s requires %s; installing it first", package_id, dep_id)
                await self._run_package_operation(dep_id, dep_info, "install")

        await self._run_package_operation(package_id, pkg_info, "upgrade")

    async def trigger_security_scan(self) -> None:
        """Trigger a Security Advisor scan.

        Uses ``SYNO.Core.SecurityScan.Operation`` ``start`` with
        ``items='"ALL"'`` (a JSON-encoded string) - exactly what the DSM
        Security Advisor "Scan" button sends (``doScan`` in
        ``synosecurityscan.js``). Both pieces matter:

        - The previously used ``SYNO.Core.SecurityScan.Status`` ``system_scan``
          does not exist on DSM 7 (returns error 103), so the scan never ran.
          (The status method the UI polls is ``system_get``.)
        - ``start`` without the ``items`` parameter returns error 1300.
        """
        await self._api.write(
            "SYNO.Core.SecurityScan.Operation", "start", {"items": '"ALL"'}, version=1
        )

    async def get_tasks(self, fallback_tz: tzinfo = UTC) -> list[TaskInfo]:
        """List Task Scheduler tasks with their latest run.

        ``SYNO.Core.TaskScheduler`` ``list`` returns scheduled and triggered
        tasks alike (verified live). Next-run times are NAS-local; their zone
        comes from any task's run history (see ``_nas_utc_offset``), else
        ``fallback_tz``. One history call per task; a failed history only
        blanks that task's last run.
        """
        records: list[dict] = []
        while True:
            result = await self._api.read(
                "SYNO.Core.TaskScheduler",
                "list",
                {
                    "sort_by": "name",
                    "sort_direction": "ASC",
                    "offset": len(records),
                    "limit": 100,
                },
                version=3,
            )
            data = result.get("data", {})
            batch = [t for t in data.get("tasks", []) if isinstance(t, dict) and "id" in t]
            records.extend(batch)
            if not batch or len(records) >= int(data.get("total") or 0):
                break

        runs = {rec["id"]: await self.get_task_last_run(rec["id"]) for rec in records}
        tz = next(
            (offset for run in runs.values() if run and (offset := _nas_utc_offset(run))),
            fallback_tz,
        )

        tasks = []
        for rec in records:
            enabled = bool(rec.get("enable", False))
            task = TaskInfo(
                task_id=int(rec["id"]),
                name=rec.get("name") or f"Task {rec['id']}",
                task_type=rec.get("type", ""),
                real_owner=rec.get("real_owner"),
                enabled=enabled,
                can_run=bool(rec.get("can_run", False)),
                # DSM still reports a next time for a disabled task; it won't run.
                next_run=_parse_task_time(rec.get("next_trigger_time"), tz) if enabled else None,
            )
            apply_task_run(task, runs[rec["id"]])
            tasks.append(task)
        return tasks

    async def get_task_last_run(self, task_id: int) -> dict | None:
        """Return the newest run record for a task (best-effort, None on failure)."""
        try:
            history = await self._api.read(
                "SYNO.Core.TaskScheduler", "get_history_status_list", {"id": task_id}, version=1
            )
        except Exception as err:
            _LOGGER.debug("Task %s run history unavailable: %s", task_id, _err_detail(err))
            return None
        return _latest_task_run(history)

    async def run_task(self, task_id: int, real_owner: str) -> None:
        """Run a Task Scheduler task now, as Task Scheduler's "Run" button does.

        ``SYNO.Core.TaskScheduler`` ``run`` v2, verified live.
        """
        tasks = json.dumps([{"id": task_id, "real_owner": real_owner}])
        await self._api.write("SYNO.Core.TaskScheduler", "run", {"tasks": tasks}, version=2)

    async def _wait_for_container_manager(self, attempts: int = 36) -> None:
        """Wait until the Container Manager package reports running.

        After a reboot (e.g. a DSM update) the package sits in "starting" for
        minutes while its API answers with misleading error codes, so gate
        Docker writes on it. An empty status map means the fetch itself failed
        (the API may be flapping in that same window) - keep polling rather
        than proceeding blind. A populated map with no Container Manager (or
        legacy Docker) entry means it isn't installed; proceed and let the
        Docker call report its own error.
        """
        last_status: str | None = None
        for attempt in range(attempts):
            status_map = await self._get_package_status()
            if status_map:
                entry = status_map.get("ContainerManager")
                if entry is None:
                    entry = status_map.get("Docker")
                if entry is None:
                    return
                last_status = entry.get("status")
                if last_status == "running":
                    return
                if last_status in ("stop", "stopped", "broken"):
                    raise RuntimeError(
                        f"Container Manager is {last_status}; start it in Package "
                        "Center before managing containers"
                    )
                _LOGGER.debug("Container Manager is %s, waiting", last_status)
            else:
                _LOGGER.debug("Container Manager status unavailable, retrying")
            if attempt < attempts - 1:
                await asyncio.sleep(5)
        raise RuntimeError(
            "Could not confirm Container Manager is ready (last status: "
            f"{last_status or 'unknown'}); try again in a few minutes"
        )

    async def update_container(self, container_name: str, image: str) -> None:
        """Rebuild a container with the image already on disk.

        The integration does not pull images: a Task Scheduler task on the NAS
        keeps them current (see the README).
        """
        await self._wait_for_container_manager()
        project_id = await self._find_project_for_container(container_name)
        if project_id:
            await self._build_project(project_id)
        else:
            repo, tag = _split_image(image)
            ref = image if "@" in image else f"{repo}:{tag}"
            await self._container_action("stop", container_name)
            await self._api.write(
                "SYNO.Docker.Container",
                "delete",
                {"name": container_name, "force": True, "preserve_profile": True},
                version=1,
            )
            await self._api.write(
                "SYNO.Docker.Container",
                "create",
                {"name": container_name, "image": ref, "is_run_instantly": True},
                version=1,
            )

    async def update_project(self, project_id: str) -> None:
        """Rebuild a compose project with the images already on disk."""
        await self._wait_for_container_manager()
        await self._build_project(project_id)

    async def _find_project_for_container(self, container_name: str) -> str | None:
        """Look up the compose project ID for a container."""
        for ctr in await self._list_containers():
            if ctr.get("name") != container_name:
                continue
            project_name = ctr.get("Labels", {}).get("com.docker.compose.project", "")
            if not project_name:
                return None
            for pid, proj in (await self._list_projects()).items():
                if isinstance(proj, dict) and proj.get("name") == project_name:
                    return pid
            return None
        return None
