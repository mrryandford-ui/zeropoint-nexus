"""
tests/test_server.py

Unit + integration tests for zeropoint/server.py.

Run: pytest tests/test_server.py -v
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from zeropoint.server import MCPHandler, _err, _ok, get_active_ip


###############################################################################
# Fixtures
###############################################################################

@pytest.fixture
def mock_registry():
    reg = MagicMock()
    reg.list_tools.return_value = [
        {"name": "filesystem_read", "description": "Read a file", "inputSchema": {}}
    ]
    reg.call = AsyncMock(return_value={"content": [{"type": "text", "text": "ok"}], "isError": False})
    reg.__len__ = MagicMock(return_value=1)
    return reg


@pytest.fixture
def mock_auth_pass():
    auth = MagicMock()
    auth.validate_header.return_value = True
    return auth


@pytest.fixture
def mock_auth_fail():
    auth = MagicMock()
    auth.validate_header.return_value = False
    return auth


@pytest.fixture
def handler(mock_registry, mock_auth_pass):
    return MCPHandler(registry=mock_registry, auth=mock_auth_pass, server_cfg={})


###############################################################################
# JSON-RPC helpers
###############################################################################

def test_ok_structure():
    result = _ok(1, {"foo": "bar"})
    assert result["jsonrpc"] == "2.0"
    assert result["id"] == 1
    assert result["result"] == {"foo": "bar"}


def test_err_structure():
    result = _err(1, -32600, "Bad request")
    assert result["jsonrpc"] == "2.0"
    assert result["error"]["code"] == -32600
    assert result["error"]["message"] == "Bad request"
    assert "data" not in result["error"]


def test_err_with_data():
    result = _err(1, -32603, "Internal error", data="detail")
    assert result["error"]["data"] == "detail"


###############################################################################
# MCPHandler._dispatch — routing
###############################################################################

@pytest.mark.asyncio
async def test_dispatch_parse_error(handler):
    result = await handler._dispatch("not json{{")
    assert result["error"]["code"] == -32700
    # Must NOT leak internal details to client
    assert "Traceback" not in json.dumps(result)
    assert "SyntaxError" not in json.dumps(result)


@pytest.mark.asyncio
async def test_dispatch_unknown_method(handler):
    raw = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "nonexistent"})
    result = await handler._dispatch(raw)
    assert result["error"]["code"] == -32601


@pytest.mark.asyncio
async def test_dispatch_ping(handler):
    raw = json.dumps({"jsonrpc": "2.0", "id": 2, "method": "ping"})
    result = await handler._dispatch(raw)
    assert result["result"] == {}


@pytest.mark.asyncio
async def test_dispatch_initialize(handler):
    raw = json.dumps({
        "jsonrpc": "2.0", "id": 3, "method": "initialize",
        "params": {"clientInfo": {"name": "test", "version": "0.1"}}
    })
    result = await handler._dispatch(raw)
    assert "protocolVersion" in result["result"]
    assert handler._initialized is True


@pytest.mark.asyncio
async def test_tools_list_requires_init(handler):
    """tools/list must fail before initialize."""
    raw = json.dumps({"jsonrpc": "2.0", "id": 4, "method": "tools/list"})
    result = await handler._dispatch(raw)
    assert result["error"]["code"] == -32002


@pytest.mark.asyncio
async def test_tools_list_after_init(handler):
    handler._initialized = True
    raw = json.dumps({"jsonrpc": "2.0", "id": 5, "method": "tools/list"})
    result = await handler._dispatch(raw)
    assert isinstance(result["result"]["tools"], list)


@pytest.mark.asyncio
async def test_tools_call_requires_init(handler):
    raw = json.dumps({
        "jsonrpc": "2.0", "id": 6, "method": "tools/call",
        "params": {"name": "filesystem_read", "arguments": {"path": "/tmp"}}
    })
    result = await handler._dispatch(raw)
    assert result["error"]["code"] == -32002


@pytest.mark.asyncio
async def test_tools_call_after_init(handler, mock_registry):
    handler._initialized = True
    raw = json.dumps({
        "jsonrpc": "2.0", "id": 7, "method": "tools/call",
        "params": {"name": "filesystem_read", "arguments": {"path": "/tmp"}}
    })
    result = await handler._dispatch(raw)
    mock_registry.call.assert_awaited_once()
    assert "result" in result


@pytest.mark.asyncio
async def test_dispatch_internal_error_not_leaked(handler, mock_registry):
    """Exceptions from registry.call() must not expose internals to client."""
    handler._initialized = True
    mock_registry.call = AsyncMock(side_effect=RuntimeError("secret internal path: C:/ZeroPoint"))
    raw = json.dumps({
        "jsonrpc": "2.0", "id": 8, "method": "tools/call",
        "params": {"name": "filesystem_read", "arguments": {}}
    })
    result = await handler._dispatch(raw)
    assert result["error"]["code"] == -32603
    # Internal path must NOT appear in response
    assert "C:/ZeroPoint" not in json.dumps(result)
    assert "secret" not in json.dumps(result)


###############################################################################
# Auth helper
###############################################################################

def test_check_auth_pass(mock_registry, mock_auth_pass):
    handler = MCPHandler(mock_registry, mock_auth_pass, {})
    request = MagicMock()
    request.headers.get.return_value = "Bearer validtoken"
    request.remote = "127.0.0.1"
    assert handler._check_auth(request) is True


def test_check_auth_fail(mock_registry, mock_auth_fail):
    handler = MCPHandler(mock_registry, mock_auth_fail, {})
    request = MagicMock()
    request.headers.get.return_value = "Bearer badtoken"
    request.remote = "127.0.0.1"
    assert handler._check_auth(request) is False


def test_check_auth_no_auth(mock_registry):
    """No auth configured — all requests pass."""
    handler = MCPHandler(mock_registry, auth=None, server_cfg={})
    request = MagicMock()
    assert handler._check_auth(request) is True


###############################################################################
# Notification (no id) returns None
###############################################################################

@pytest.mark.asyncio
async def test_notification_returns_none(handler):
    """JSON-RPC messages without 'id' are notifications — no response expected."""
    raw = json.dumps({"jsonrpc": "2.0", "method": "shutdown"})
    result = await handler._dispatch(raw)
    assert result is None


@pytest.mark.asyncio
async def test_notification_initialized_does_not_initialize(handler):
    """notifications/initialized must return None and not set the legacy init flag."""
    assert handler._initialized is False
    raw = json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"})
    result = await handler._dispatch(raw)
    assert result is None
    assert handler._initialized is False


@pytest.mark.asyncio
async def test_no_id_tools_call_does_not_execute(handler, mock_registry):
    """A no-id tools/call must return None and never invoke registry.call."""
    handler._initialized = True
    raw = json.dumps(
        {"jsonrpc": "2.0", "method": "tools/call",
         "params": {"name": "filesystem_read", "arguments": {"path": "/tmp"}}}
    )
    result = await handler._dispatch(raw)
    assert result is None
    mock_registry.call.assert_not_awaited()


@pytest.mark.asyncio
async def test_dispatch_empty_object_invalid(handler):
    """{} is not a valid JSON-RPC request -> -32600, id null."""
    result = await handler._dispatch("{}")
    assert result["id"] is None
    assert result["error"]["code"] == -32600


@pytest.mark.asyncio
async def test_dispatch_non_object_invalid(handler):
    """Non-object JSON values -> -32600, id null."""
    for raw in ["[1, 2]", '"not an object"', "5", "null", "true"]:
        result = await handler._dispatch(raw)
        assert result["id"] is None
        assert result["error"]["code"] == -32600


@pytest.mark.asyncio
async def test_dispatch_invalid_method_type_no_id(handler):
    """method that is not a string, without id -> -32600, id null."""
    raw = json.dumps({"jsonrpc": "2.0", "method": 1})
    result = await handler._dispatch(raw)
    assert result["id"] is None
    assert result["error"]["code"] == -32600


@pytest.mark.asyncio
async def test_dispatch_invalid_ids(handler):
    """null, bool, float, object, array IDs -> -32600, id null."""
    for bad_id in [None, True, False, 1.5, {}, [1]]:
        raw = json.dumps({"jsonrpc": "2.0", "method": "ping", "id": bad_id})
        result = await handler._dispatch(raw)
        assert result["id"] is None
        assert result["error"]["code"] == -32600


@pytest.mark.asyncio
async def test_dispatch_id_zero_preserved(handler):
    """id 0 is a valid request id and must be echoed as integer 0."""
    raw = json.dumps({"jsonrpc": "2.0", "id": 0, "method": "ping"})
    result = await handler._dispatch(raw)
    assert result["id"] == 0
    assert type(result["id"]) is int


@pytest.mark.asyncio
async def test_dispatch_params_null_invalid(handler):
    """Explicit params:null -> -32600."""
    raw = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping", "params": None})
    result = await handler._dispatch(raw)
    assert result["id"] == 1
    assert result["error"]["code"] == -32600


@pytest.mark.asyncio
async def test_tools_call_omitted_arguments_defaults_to_empty_dict(handler, mock_registry):
    """Omitted tools/call arguments -> registry receives {}."""
    handler._initialized = True
    raw = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                      "params": {"name": "filesystem_read"}})
    result = await handler._dispatch(raw)
    mock_registry.call.assert_awaited_once_with("filesystem_read", {})
    assert "result" in result


@pytest.mark.asyncio
async def test_tools_call_bad_arguments_rejected(handler, mock_registry):
    """Explicit null/non-dict arguments -> -32602; registry.call never invoked."""
    handler._initialized = True
    for bad_args in [None, "string", [1], 5]:
        raw = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                          "params": {"name": "filesystem_read", "arguments": bad_args}})
        result = await handler._dispatch(raw)
        assert result["error"]["code"] == -32602
    mock_registry.call.assert_not_awaited()


@pytest.mark.asyncio
async def test_initialize_explicit_null_protocol_version_rejected(handler):
    """protocolVersion:null -> -32602; legacy flag unchanged."""
    assert handler._initialized is False
    raw = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                      "params": {"protocolVersion": None}})
    result = await handler._dispatch(raw)
    assert result["error"]["code"] == -32602
    assert handler._initialized is False


@pytest.mark.asyncio
async def test_initialize_malformed_client_info_rejected(handler):
    """Malformed clientInfo -> -32602; legacy flag unchanged."""
    assert handler._initialized is False
    for bad_client_info in ["string", 5, [1], None]:
        raw = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                          "params": {"clientInfo": bad_client_info}})
        result = await handler._dispatch(raw)
        assert result["error"]["code"] == -32602
    # non-string name inside clientInfo
    raw = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                      "params": {"clientInfo": {"name": 123, "version": "0.1"}}})
    result = await handler._dispatch(raw)
    assert result["error"]["code"] == -32602
    assert handler._initialized is False


@pytest.mark.asyncio
async def test_stateful_initialize_uses_legacy_protocol_version(handler):
    """Initialize returns the legacy protocol version and sets the flag."""
    raw = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
    result = await handler._dispatch(raw)
    assert result["result"]["protocolVersion"] == MCPHandler.PROTOCOL_VERSION
    assert handler._initialized is True


###############################################################################
# get_active_ip
###############################################################################

def test_get_active_ip_returns_string():
    ip = get_active_ip()
    assert isinstance(ip, str)
    parts = ip.split(".")
    assert len(parts) == 4
