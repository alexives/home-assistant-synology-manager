"""Structural guard: every NAS request goes through api.py's transport.

The reconnect-and-retry logic lives only in ``SynologyTransport`` (``read()``,
``write()``, ``compound()``).
It was once added method by method, and methods without it (package
start/stop) failed for hours after each lost session. These tests fail when
code reaches the NAS any other way.
"""

import ast
import pathlib

import pytest

PACKAGE = pathlib.Path(__file__).parent.parent / "custom_components" / "synology_manager"
TRANSPORT = PACKAGE / "api.py"
OTHER_MODULES = sorted(p for p in PACKAGE.glob("*.py") if p != TRANSPORT)

# Modules that send network requests or hold a NAS session.
NETWORK_MODULES = {"requests", "aiohttp", "httpx", "urllib3", "synology_api"}
# Attributes that reach into the synology_dsm connection, and HTTP session helpers.
SESSION_ATTRIBUTES = {"dsm", "async_login", "_syno_token", "_session_id"}
SESSION_NAMES = {"async_get_clientsession", "async_create_clientsession"}
# What the client may use of its transport.
TRANSPORT_ATTRIBUTES = {
    "read",
    "write",
    "compound",
    "refresh_apis",
    "available_apis",
    "configuration_url",
}


def _tree(path: pathlib.Path) -> ast.Module:
    return ast.parse(path.read_text(), filename=str(path))


@pytest.mark.parametrize("path", OTHER_MODULES, ids=lambda p: p.name)
def test_no_network_imports_outside_transport(path):
    for node in ast.walk(_tree(path)):
        if isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom) and node.level == 0:
            names = [node.module or ""]
        else:
            continue
        for name in names:
            root = name.split(".")[0]
            assert root not in NETWORK_MODULES, f"{path.name} imports {name}"
            if root == "synology_dsm":
                assert name == "synology_dsm.exceptions", (
                    f"{path.name} imports {name}; only api.py may use the connection"
                )


@pytest.mark.parametrize("path", OTHER_MODULES, ids=lambda p: p.name)
def test_no_session_access_outside_transport(path):
    for node in ast.walk(_tree(path)):
        if isinstance(node, ast.Attribute):
            bad = node.attr in SESSION_ATTRIBUTES
            name = node.attr
        elif isinstance(node, ast.Name):
            bad = node.id in SESSION_NAMES
            name = node.id
        else:
            continue
        assert not bad, (
            f"{path.name}:{node.lineno} uses {name}; send NAS requests through "
            "SynologyTransport.read()/write()"
        )


def test_client_uses_only_the_transport_interface():
    """``self._api`` is the transport; nothing but read()/write()/compound() reaches the NAS."""
    tree = _tree(PACKAGE / "synology_client.py")
    used = {
        node.attr
        for node in ast.walk(tree)
        if isinstance(node, ast.Attribute)
        and isinstance(node.value, ast.Attribute)
        and node.value.attr == "_api"
    }
    assert used, "the client no longer uses self._api"
    assert used <= TRANSPORT_ATTRIBUTES, f"client uses transport attributes {used}"


def test_transport_has_the_only_login_call():
    names = {node.attr for node in ast.walk(_tree(TRANSPORT)) if isinstance(node, ast.Attribute)}
    assert "async_login" in names


@pytest.mark.parametrize("path", OTHER_MODULES, ids=lambda p: p.name)
def test_compound_requests_only_through_the_transport(path):
    """DSM hides a lost session inside compound results; only compound() checks them."""
    for node in ast.walk(_tree(path)):
        if isinstance(node, ast.Constant) and node.value == "SYNO.Entry.Request":
            pytest.fail(
                f"{path.name}:{node.lineno} sends SYNO.Entry.Request; "
                "use SynologyTransport.compound()"
            )
