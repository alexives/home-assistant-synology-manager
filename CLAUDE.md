# Synology Manager Home Assistant Integration

## What this is

A Home Assistant custom integration for managing packages on Synology NAS devices - update entities for DSM firmware, installed packages, and Docker containers, switch entities for package and Docker compose project control, and Run buttons plus run sensors for Task Scheduler tasks.

## Architecture

- `api.py` - `SynologyTransport`, **the one path to the NAS**. It reuses the connection of the core `synology_dsm` config entry this entry is bound to (`entry.runtime_data.api`, a `SynoApi` around a `py-synologydsm-api` `SynologyDSM`), looked up per request so it follows that entry's reloads. `read()`, `write()` and `compound()` hold the **only reconnect logic**: on error 106/107/119 or `SynologyDSMNotLoggedInException` it calls `SynoApi.async_login()` (shared with the core integration, run once for concurrent callers) and retries once. It encodes params (bools as `true`/`false`, lists/dicts as JSON, `None` dropped; `json_values=True` JSON-encodes every value), pins `version` via the library's `max_version`, sends `X-SYNO-TOKEN` when the session has a token, maps DSM errors to `SynologyApiError` (105 → `SynologyPermissionError`), and with `raise_on_error=False` returns DSM's error body for callers that read it. `compound()` sends a `SYNO.Entry.Request` and checks the inner results too: DSM answers the outer request with success on a dead session and puts the 119 only inside each result (verified live), so when the first failed inner request has a session error and none before it ran, it logs in and resends once. Only `api.py` may name `SYNO.Entry.Request`. The client sends every request through `read()` or `write()` (no plain `request()`; the boundary test enforces it). Both log in again and send once more on a lost session; only `read()` also sends once more when it fails with `SynologyDSMRequestException` (timeout, reset); a write is not, because DSM may already have done the work - and many DSM writes are GETs (task `run`, package `start`/`stop`, container `create`/`delete`). `refresh_apis()` reads `SYNO.API.Info` again: the library keeps the API table from its first connection, so the coordinator refreshes it while `has_docker` is false (Container Manager installed while HA runs). `tests/test_transport_boundary.py` fails if any other module sends NAS requests or touches the session.
- `synology_client.py` - `SynologyClient(transport)`: every NAS operation, all async, all through `transport.read()` or `transport.write()`. Request parameters mirror what `synology-api` (used up to 0.7) and DSM's own UI send. No per-method retries.
- `coordinator.py` - `DataUpdateCoordinator` that polls all five data sources (DSM, packages, containers, projects, tasks) every 6 hours. Per-source error isolation: if one source fails, others still update; it does not retry (the transport does). DSM error 105 on any source raises the `not_admin` repair issue.
- `update.py` - Four `UpdateEntity` subclasses: `SynologyDSMUpdateEntity`, `SynologyPackageUpdateEntity`, `SynologyProjectUpdateEntity` (one per compose project, all its containers combined), `SynologyContainerUpdateEntity` (standalone containers only). All support `INSTALL`. Package install auto-triggers a Security Advisor scan.
- `switch.py` - `SynologyPackageSwitchEntity` (packages DSM can start/stop) and `SynologyProjectSwitchEntity` (Docker compose projects). On/off maps to start/stop.
- `entity.py` - `SynologyManagerEntity` base class (attaches to the NAS device) plus device registry helpers: NAS device registration, compose-project and task child devices, stale child-device cleanup.
- `button.py` - `SynologySecurityScanButtonEntity`, a button that triggers a Security Advisor scan on demand (same path package upgrades use), and `SynologyTaskRunButtonEntity`, a Run button per runnable Task Scheduler task.
- `sensor.py` - Per-task sensors on each task's child device: Last run, Next run (timestamps), Last result.
- `config_flow.py` - Picks a loaded Synology DSM entry (dropdown) and a name prefix; aborts with `no_synology_dsm` when there is none. Stores only `dsm_entry_id` (+ prefix); unique id = the DSM entry's unique id. No credentials, no reauth (Synology DSM owns them). Entry `VERSION = 2`.
- `__init__.py` - Entry setup: checks the bound Synology DSM entry (missing → `ConfigEntryError`, not loaded → `ConfigEntryNotReady`), builds transport + client, creates coordinator, registers the NAS device, removes stale child devices, forwards to button, sensor, switch, and update platforms. `async_migrate_entry` moves version 1 entries (own credentials) to the Synology DSM entry with the same host, dropping the credentials; with no match it raises the `migrate_no_dsm` repair issue and stays on version 1. `async_remove_config_entry_device` lets the UI delete a child device whose item is gone.

## Key details

- `manifest.json` has `"dependencies": ["synology_dsm"]` and no requirements: `py-synologydsm-api` ships with the core integration. It is async (aiohttp); nothing runs in the executor.
- Session handling: one session per Synology DSM entry, owned by the core integration. Up to 0.7 the integration used `synology-api`, whose process-global session cache broke reconnect in 0.9.6.1 (every reconnect reused the dead SID until HA restarted) and made multi-NAS unsound; per-method retries also left gaps (package switches had none). Both are why all requests now go through one transport. The library's own 119 handling only clears the SID and retries, which then raises `SynologyDSMNotLoggedInException`; the transport's login-and-retry covers that. Its default timeout is 60 s total (`DEFAULT_TIMEOUT` in the core integration); the quick install/upgrade requests can take longer, so a timeout there counts as sent and the installed-version poll confirms the result.
- Package upgrade flow: DSM needs the SPK downloaded first. `upgrade_package()` sends raw `SYNO.Core.Package.Installation` requests with **method `upgrade`**: download (with url/checksum) → poll `get_dowload_package_status()` → `check_installation()` (resolve volume) → quick-upgrade request (`blqinst: true`, `installrunpackage: true`, no url). Both request shapes mirror Package Center's `PkgManApp.js` (`_onRequestDownload` / `_onRequestQuickInstall`), verified live against DSM 7.3.2. Don't use the library's `download_package`/`install_package` (they hardcode method `install`, which DSM 7.3.2 rejects with reserved error 120 - shown as "Preserve for other purpose" - for an already-installed package) nor its bare `upgrade` method (error 4501 "system busy" for system packages). `_installation_request()` sends both write requests as **raw POSTs with the `X-SYNO-TOKEN` header and every payload value JSON-encoded** - the library's transport can't make the fresh-install request at all (its GET trips method `install`'s stricter validation, error 120 on `checksum`; its POST never attaches the token, error 119; Python bools serialize to "True"/"False", which DSM rejects with 120 reason "type" on `install` while method `upgrade` happens to tolerate them - all verified live) - and logs/re-raises with the step name plus DSM's error payload (`errors.name`/`reason`), which the library drops. Package install also triggers a Security Advisor scan via `SYNO.Core.SecurityScan.Operation` `start` to clear Security Advisor warnings. The `start` call needs `items='"ALL"'` (a JSON-encoded string, exactly what the DSM Security Advisor "Scan" button sends - `doScan` in `synosecurityscan.js`, fetchable from the NAS at `/webman/modules/SecurityScan/synosecurityscan.js` with the `id` session cookie). Gotchas, all verified against a live DSM 7 NAS: the earlier `SYNO.Core.SecurityScan.Status` `system_scan` does **not** exist (error 103, so the scan never ran) - the status method the UI actually polls is `system_get` (returns `sysStatus`/`sysProgress`/`lastScanTime`); `start` *without* `items` returns error 1300; and a stale SID fails with error 119, so `trigger_security_scan` retries once on a fresh session and raises on final failure (the post-upgrade caller treats it as best-effort; the button surfaces it). A manual scan button is also exposed via `button.py`.
- Package upgrade dependencies: before the upgrade, `_installation_check()` mirrors the wizard's `SYNO.Core.Package.Installation` `check` v2 with the installable record's `deppkgs`/`depsers` etc. **String params must be JSON-encoded** (bare strings fail with error 120 reason "type" - same gotcha as SecurityScan's `items`) **and the `X-SYNO-TOKEN` header is required** (without it, error 119 even on a fresh SID). The check goes out raw because the library drops error payloads, and the payload is the point: error **4526** carries `errors.uninstall_packages`, the dependency packages Package Center's wizard fresh-installs first (verified live: Contacts 1.0.11 requires `Node.js_v22`). `upgrade_package()` installs those with **method `install`** (correct for a not-yet-installed package) before running the upgrade.
- Third-party packages (Package Center sources such as SynoCommunity): `SYNO.Core.Package.Server` `list` returns **only** Synology packages with `blloadothers: false` (what the library's `list_installable()` sends) and **only** third-party packages (`source: "others"`) with `blloadothers: true`, so `_installable_map()` merges both, Synology entries first. They are usually unsigned, and DSM silently ignores the quick-upgrade request for them (download finishes, version never changes - verified live). `_run_package_operation()` therefore sends third-party packages down Package Center's wizard path (`_onRequestInstall`): `SYNO.Core.Package.Installation.Download` `check` (gives `filename` and `codesign_error`, e.g. 4532 "unknown publisher"), then one `SYNO.Entry.Request` compound of `check` v2 + `upgrade` with `path`/`volume_path`/`force: true` and `check_codesign: false` when there is a codesign error - what Package Center sends after the user clicks "Agree". The update dialog shows a "Community package" notice for these.
- Outdated dependencies: a catalog `deppkgs` constraint on an *installed* package that is too old (e.g. `synokernel-cdrom` 2.0 needs `synocli-kernel >= 2.0`) is not something `upgrade_package()` fixes - DSM refuses that upgrade with 4501. `get_packages()` flags it as `unmet_dependencies`; the entity drops `INSTALL`, puts the reason in `release_summary`, and its release notes link to the dependency's update entity via `/config/updates?more-info-entity-id=<entity_id>` (the frontend opens the more-info dialog from that param). The release notes, not `release_summary`, carry the link: the frontend hides `release_summary` when the entity supports release notes.
- DSM upgrade / reboot window, all observed live during the 7.3.2 → 7.4.1 upgrade: once `SYNO.Core.Upgrade` `start` is accepted, DSM tears down its web stack - for ~4 min every API call *including login* returns error **499** ("system not ready" in DSM's login JS; **498** = "system upgrading"), then the NAS drops off the network entirely for the reboot (~5 min), then services come back but **Container Manager sits in `starting` for ~2 more min** answering with misleading error codes, and some packages can linger in status `upgrading`. Client behavior: `_err_detail()` translates 498/499 into "the NAS is not ready"; `upgrade_dsm()` treats a dropped connection (confirmed by a probe 30 s later - a healthy NAS still reporting the update as pending means the start never landed) or 498/499 on the final `start` as success; the DSM entity skips the immediate coordinator refresh (a failed refresh would mark all entities unavailable for the full 6h interval) and schedules one 25 min out; Docker writes gate on the Container Manager package reporting `running`. Synology's guidance: the whole update can take up to 20 minutes - the DSM entity posts a persistent notification saying so.
- Error surfacing: every entity write action goes through `actions.run_action`, which logs the full traceback at ERROR, creates a persistent notification with a clickable link to `/config/logs?filter=synology_manager` (the frontend pre-fills the search box from the `filter` param), and raises `HomeAssistantError` so the popup carries the real cause. Client-side best-effort failures log at WARNING with `_err_detail()` (never a bare `str(err)` - library exceptions can stringify to `""`).
- Update entities override `version_is_newer` to compare the build suffix (`X.Y.Z-BUILD`); HA's default (AwesomeVersion) ignores it, so build-only bumps like `1.5.2-1831` → `1.5.2-1832` would otherwise show as "Up-to-date".
- Devices: one NAS device per config entry (identifier = entry id; model/serial from `SYNO.DSM.Info` `getinfo`, `sw_version` kept in step with the DSM source by a coordinator listener). Each compose project is a **child device** (HA 2026.9+ `ChildDeviceInfo` with `parent_device_id`, not the older `via_device`) keyed `<entry_id>_project_<project name>`, holding the project switch and project update entity; everything else sits on the NAS device. Child devices reference the NAS device by device id, so `__init__` registers it before forwarding platforms. Stale child devices (projects and tasks) are removed at setup, before entities load (so no live entity needs re-adding if the item comes back), and only when every source behind that kind succeeded: the coordinator records `failed_sources`, `get_projects()` raises instead of returning `[]` on failure, and no Container Manager (`client.has_docker` false, e.g. still starting after a reboot) counts the Docker sources as failed. An empty list must never read as "everything was deleted". Look devices up with `async_get_device_by_identifier` / `async_get_child_device_by_identifier`; HA 2026.10 raises on the old `async_get_device`.
- Task Scheduler tasks: `SYNO.Core.TaskScheduler` `list` v3 returns scheduled **and** triggered tasks, `get_history_status_list` v1 the run history, `run` v2 (`tasks=[{"id", "real_owner"}]`) runs one; all verified live with plain GETs (no token or JSON-encoded values needed). Each task is a child device keyed `<entry_id>_task_<DSM task id>`, entities use `has_entity_name` ("Run", "Last run", ...), and HA 2026.10 prefixes their entity ids with the NAS device name (`button.synology_download_kobo_books_run`). Triggered tasks (`event_script`, boot-up/shutdown) have `real_owner: null` and no tested run path, so they get sensors but no Run button (`TaskInfo.runnable`). Times: `next_trigger_time` is NAS-local with no zone ("2026-11-15 00:50", or "bootup"); each history record has NAS-local `start_time` plus epoch `timestamp`, so `get_tasks()` derives the NAS's UTC offset from them (avoids DSM's own zone names) and falls back to HA's zone when no task has history. A disabled task still reports a next time; Next run shows unknown for it. After Run, `coordinator.async_watch_task()` re-reads only that task's history (5 s, then every 30 s, up to 30 min) until a run started after the press finishes, so Last result doesn't sit at "running" until the next 6-hour poll. Last result (`enum`) is `running` when DSM's `exit_type` is `running`, otherwise judged by the exit code alone (0 = `success`, else `failed`): DSM's `exit_type` `by_signal` (its UI string: "Interrupted") also covers plain non-zero exits - verified live, a script whose `xargs` returned 123 was filed as `by_signal`. The raw `exit_type` stays as an attribute; the exit code is its own diagnostic sensor (Last exit code), unknown while a run is in progress because DSM reports 0 then. Script output is not reachable: it lives in the Task Scheduler output share (`<share>/synoscheduler/<task id>/<epoch>/output.log`), and the library's run-log call is commented out because DSM answers it with error 4800.
- Container update detection: compares `downloaded_images().id` (local image on disk) with container `ImageID` (image the container was created from). No remote registry polling.
- Unmanaged compose projects: containers can carry a `com.docker.compose.project` label that Container Manager has no project for (seen live: leftover Portainer stacks, `working_dir` `/data/compose/<n>`). `group_container_updates()` still groups them, with `project_id` None, and `SYNO.Docker.Project` can't rebuild them, so the project update entity drops `INSTALL`, explains why in `release_summary` and the release notes, and raises `HomeAssistantError` if an install still arrives (it used to return silently, so the Update button did nothing).
- Container update for compose projects = stop + build + start via `SYNO.Docker.Project`. The integration never pulls images; a Synology Task Scheduler task does (README). It used to try `SYNO.Docker.Image` `pull_start` for Docker Hub images, but DSM answered with error 114 (seen live on DSM 7.4.1), so every update rebuilt from the image already on disk anyway. A `build` that recreates containers can outlast the library's 60 s request timeout while DSM keeps going (seen live: Obsidian Livesync and Rallly), so `_build_project()` treats a timeout as sent and `_wait_for_project_build()` polls every 10 s, up to 10 min, until the project is `running` and none of its containers has an update (the same image-ID check update detection makes); only then does it send the second, name-normalizing build.

## Running tests

```bash
# Install dev dependencies
pip install -e ".[dev]"

# Unit tests (tests/integration needs synology_api and a live NAS; skip it locally)
mise exec -- python -m pytest tests/ -v --ignore=tests/integration

# Lint
mise exec -- ruff check custom_components/ tests/
mise exec -- ruff format --check custom_components/ tests/
```

## Local dev environment

The `ha-dev` container comes from this repo's `docker-compose.dev.yml` (its compose labels point here; the sibling duo repo that used to manage it is no longer checked out). It mounts this repo's `custom_components/` into the `ha-config` volume, so edits appear immediately:

```bash
docker start ha-dev     # existing container; don't recreate it, the config lives in the volume
# HA at http://localhost:8123
docker restart ha-dev   # reload after code changes
```

### Validating against a real NAS

`ha-dev` needs a Synology DSM entry for the NAS (set it up in the dev UI; its credentials live in that entry, not in this integration). Then add Synology Manager on it and use the dev UI. To check recovery from a lost session: in DSM, open Resource Monitor → Connections, kill the `ha-dev` connection (this ends its SID), then run an action or `homeassistant.update_entity`; with debug logging on, the log shows `session lost (...), logging in again` and the call succeeds.

## File layout

```
custom_components/synology_manager/   # The integration
tests/                                # Unit tests (HA test framework)
docker-compose.dev.yml                # Local HA dev instance
```

## Making a change

Each discrete change goes through its own pull request - that PR is the system of record for *what* changed and *why*, so put the full description and rationale there.

1. Branch per change (e.g. `fix/...`, `feat/...`).
2. Open a PR with a complete description. Run tests + lint first.
3. Merge the PR (`gh pr merge`). Don't push functional changes straight to `main`.

Exception: trivial non-functional changes (docs, comments) may be committed directly to `main`.

## Releasing a set of changes

A release bundles one or more merged PRs.

1. Bump `version` in `custom_components/synology_manager/manifest.json`
2. Bump `version` in `pyproject.toml`
3. `gh release create v<version> --target main` - this creates the tag. Group the
   notes under these category headings (omit any with no entries), one short bullet
   per PR with its `(#N)` link; the detail lives in the PRs:
   - `## ⚠️ Breaking Changes`
   - `## 🆕 Enhancements`
   - `## ✅ Bug Fixes`
   - `## ⚓ Code Quality`
   - `## 📝 Documentation`
   - `## 📦 Dependencies`
   - `## 🧹 Housekeeping`

## Conventions

- Python 3.14+, async/await throughout (the transport and client too)
- Tests use `pytest-homeassistant-custom-component`; the client is tested against a fake transport (`FakeTransport` in `tests/test_synology_client.py`), the transport against a stand-in `SynoApi`. `tests/conftest.py` stubs `synology_dsm.exceptions` when the library is absent and provides a `dsm_entry` fixture on a test-only domain (a real `synology_dsm` entry would make HA import the core integration).
- Auth belongs to the Synology DSM entry (its reauth flow); this integration raises `ConfigEntryNotReady` while that entry or the NAS is unavailable (triggers retry)
