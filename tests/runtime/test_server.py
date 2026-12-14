"""Unit tests for RuntimeHTTPServer.

Tests all HTTP API routes using a real server started in a background thread.
Uses only Python standard library for HTTP client calls (urllib).
"""

import http.client
import json
import os
import threading
import urllib.request
import urllib.error
from unittest.mock import MagicMock, patch

import pytest

from runtime.models import (
    InferenceRequest,
    InferenceResult,
    Message,
    ModelConfig,
    ToolConfig,
)
from runtime.registry import ModelRegistry, ToolRegistry
from runtime.runtime import Runtime
from runtime.server import RuntimeHTTPServer


# ------------------------------------------------------------------
# Fixtures
# ------------------------------------------------------------------


@pytest.fixture()
def registries():
    """Create fresh model and tool registries."""
    model_reg = ModelRegistry()
    tool_reg = ToolRegistry()
    return model_reg, tool_reg


@pytest.fixture()
def runtime(registries):
    """Create a Runtime with empty registries."""
    model_reg, tool_reg = registries
    return Runtime(model_reg, tool_reg)


@pytest.fixture()
def server(runtime, tmp_path):
    """Start a RuntimeHTTPServer on a random port in a background thread.
    
    Uses a temporary directory for data persistence to avoid polluting
    the real ~/.agents_runtime/ directory.
    """
    models_path = str(tmp_path / "models.json")
    tools_path = str(tmp_path / "tools.json")
    prompt_templates_path = str(tmp_path / "prompt_templates.json")
    with patch("runtime.server._MODELS_PATH", models_path), \
         patch("runtime.server._TOOLS_PATH", tools_path), \
         patch("runtime.server._PROMPT_TEMPLATES_PATH", prompt_templates_path), \
        patch("runtime.server._DATA_DIR", str(tmp_path)):
        srv = RuntimeHTTPServer(runtime)
        srv.start_background(host="127.0.0.1", port=0)
        yield srv
        srv.stop()


def _url(server: RuntimeHTTPServer, path: str) -> str:
    """Build a full URL for the given path."""
    return f"http://127.0.0.1:{server.port}{path}"


def _get(server: RuntimeHTTPServer, path: str) -> tuple[int, dict]:
    """Send a GET request and return (status_code, json_body)."""
    req = urllib.request.Request(_url(server, path))
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            body = json.loads(resp.read())
            return resp.status, body
    except urllib.error.HTTPError as exc:
        body = json.loads(exc.read())
        return exc.code, body


def _post(server: RuntimeHTTPServer, path: str, data: dict) -> tuple[int, dict]:
    """Send a POST request with JSON body and return (status_code, json_body)."""
    payload = json.dumps(data).encode("utf-8")
    req = urllib.request.Request(
        _url(server, path),
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            body = json.loads(resp.read())
            return resp.status, body
    except urllib.error.HTTPError as exc:
        body = json.loads(exc.read())
        return exc.code, body


def _post_raw(server: RuntimeHTTPServer, path: str, data: dict) -> tuple[int, bytes]:
    """Send a POST request and return (status_code, raw_bytes)."""
    payload = json.dumps(data).encode("utf-8")
    req = urllib.request.Request(
        _url(server, path),
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()


# ------------------------------------------------------------------
# GET /v1/models
# ------------------------------------------------------------------


class TestListModels:
    def test_empty_registry(self, server):
        status, body = _get(server, "/v1/models")
        assert status == 200
        assert body == {"models": []}

    def test_with_registered_models(self, server, runtime):
        config = ModelConfig(
            model_id="test-model",
            api_base="http://localhost:11434",
            model_name="test:latest",
            api_protocol="openai",
        )
        runtime._model_registry.register(config)

        status, body = _get(server, "/v1/models")
        assert status == 200
        assert len(body["models"]) == 1
        assert body["models"][0]["model_id"] == "test-model"


# ------------------------------------------------------------------
# GET /v1/tools
# ------------------------------------------------------------------


class TestListTools:
    def test_empty_registry(self, server):
        status, body = _get(server, "/v1/tools")
        assert status == 200
        assert body == {"tools": []}

    def test_with_registered_tools(self, server, runtime):
        config = ToolConfig(
            tool_id="my-tool",
            tool_type="function",
            name="my_tool",
            description="A test tool",
            parameters={"type": "object", "properties": {}},
        )
        runtime._tool_registry.register(config)

        status, body = _get(server, "/v1/tools")
        assert status == 200
        assert len(body["tools"]) == 1
        assert body["tools"][0]["tool_id"] == "my-tool"


# ------------------------------------------------------------------
# POST /v1/models
# ------------------------------------------------------------------


class TestRegisterModel:
    def test_register_model(self, server, runtime):
        data = {
            "model_id": "new-model",
            "api_base": "http://localhost:8000",
            "model_name": "gpt-test",
            "api_protocol": "openai",
        }
        status, body = _post(server, "/v1/models", data)
        assert status == 201
        assert body["status"] == "registered"
        assert body["model_id"] == "new-model"

        # Verify it's actually in the registry
        assert runtime._model_registry.get("new-model") is not None

    def test_missing_required_field(self, server):
        data = {"model_id": "incomplete"}
        status, body = _post(server, "/v1/models", data)
        assert status == 400
        assert "error" in body


# ------------------------------------------------------------------
# POST /v1/tools
# ------------------------------------------------------------------


class TestToolTest:
    def test_function_import_without_registration(self, server, runtime, tmp_path):
        tool_file = tmp_path / "candidate_tool.py"
        tool_file.write_text("def candidate(value=None):\n    return value\n", encoding="utf-8")

        before = [t.tool_id for t in runtime._tool_registry.list_all()]
        status, body = _post(server, "/v1/tools/test", {
            "tool_type": "function",
            "function_file_path": str(tool_file),
            "function_name": "candidate",
        })

        assert status == 200
        assert body["status"] == "ok"
        assert body["function_name"] == "candidate"
        assert [t.tool_id for t in runtime._tool_registry.list_all()] == before

    def test_function_import_failure_without_registration(self, server, runtime, tmp_path):
        tool_file = tmp_path / "candidate_tool.py"
        tool_file.write_text("def other():\n    return None\n", encoding="utf-8")

        before = [t.tool_id for t in runtime._tool_registry.list_all()]
        status, body = _post(server, "/v1/tools/test", {
            "tool_type": "function",
            "function_file_path": str(tool_file),
            "function_name": "missing",
        })

        assert status == 200
        assert body["status"] == "error"
        assert "missing" in body["error"]
        assert [t.tool_id for t in runtime._tool_registry.list_all()] == before

    def test_skill_md_exists_and_is_readable_without_registration(
        self, server, runtime, tmp_path
    ):
        skill_dir = tmp_path / "candidate_skill"
        skill_dir.mkdir()
        skill_md = skill_dir / "SKILL.md"
        skill_md.write_text("# Candidate skill\n", encoding="utf-8")

        before = [t.tool_id for t in runtime._tool_registry.list_all()]
        status, body = _post(server, "/v1/tools/test", {
            "tool_type": "skill",
            "skill_dir": str(skill_dir),
        })

        assert status == 200
        assert body["status"] == "ok"
        assert body["skill_md_path"] == str(skill_md)
        assert [t.tool_id for t in runtime._tool_registry.list_all()] == before

    def test_skill_md_missing_without_registration(self, server, runtime, tmp_path):
        skill_dir = tmp_path / "candidate_skill"
        skill_dir.mkdir()

        before = [t.tool_id for t in runtime._tool_registry.list_all()]
        status, body = _post(server, "/v1/tools/test", {
            "tool_type": "skill",
            "skill_dir": str(skill_dir),
        })

        assert status == 200
        assert body["status"] == "error"
        assert "SKILL.md" in body["error"]
        assert [t.tool_id for t in runtime._tool_registry.list_all()] == before


class TestRegisterTool:
    def test_register_tool(self, server, runtime):
        data = {
            "tool_id": "new-tool",
            "tool_type": "function",
            "name": "new_tool",
            "description": "A new tool",
            "parameters": {"type": "object", "properties": {}},
        }
        status, body = _post(server, "/v1/tools", data)
        assert status == 201
        assert body["status"] == "registered"
        assert body["tool_id"] == "new-tool"

        assert runtime._tool_registry.get("new-tool") is not None

    def test_missing_required_field(self, server):
        data = {"tool_id": "incomplete"}
        status, body = _post(server, "/v1/tools", data)
        assert status == 400
        assert "error" in body

    # register 与 update 的「加载 function 可执行体」现在是 handler 里的同一个
    # helper（_load_function_callable），两处唯一差异只剩日志文案与被记录的 id。
    # 下面锁的是**可观察行为**：加载成功才注册；加载失败则整条注册/更新不落地。

    def test_function_tool_callable_is_loaded_from_the_file(self, server, runtime, tmp_path):
        tool_file = tmp_path / "fn_tool.py"
        tool_file.write_text("def triple(value=None):\n    return (value or 0) * 3\n",
                             encoding="utf-8")
        status, body = _post(server, "/v1/tools", {
            "tool_id": "tripler",
            "tool_type": "function",
            "name": "triple",
            "description": "triples a number",
            "parameters": {"type": "object", "properties": {}},
            "function_file_path": str(tool_file),
            "function_name": "triple",
        })
        assert status == 201
        fn = runtime._tool_registry.get_callable("tripler")
        assert fn is not None
        assert fn(value=3) == 9

    def test_function_tool_with_a_missing_symbol_is_not_registered(self, server, runtime, tmp_path):
        tool_file = tmp_path / "fn_tool.py"
        tool_file.write_text("def other():\n    return None\n", encoding="utf-8")
        status, body = _post(server, "/v1/tools", {
            "tool_id": "broken",
            "tool_type": "function",
            "name": "missing",
            "description": "d",
            "parameters": {"type": "object", "properties": {}},
            "function_file_path": str(tool_file),
            "function_name": "missing",
        })
        assert status == 400
        assert "加载函数失败" in body["error"]
        assert runtime._tool_registry.get("broken") is None

    def test_update_with_a_broken_function_file_leaves_the_old_tool_intact(
        self, server, runtime, tmp_path
    ):
        """更新失败时，旧配置**和它的 callable**都得还在原处。"""
        good = tmp_path / "good.py"
        good.write_text("def triple(value=None):\n    return (value or 0) * 3\n", encoding="utf-8")
        status, _ = _post(server, "/v1/tools", {
            "tool_id": "tripler",
            "tool_type": "function",
            "name": "triple",
            "description": "triples",
            "parameters": {"type": "object", "properties": {}},
            "function_file_path": str(good),
            "function_name": "triple",
        })
        assert status == 201

        status, body = _put(server, "/v1/tools/tripler", {
            "tool_type": "function",
            "name": "triple",
            "description": "triples",
            "parameters": {"type": "object", "properties": {}},
            "function_file_path": str(tmp_path / "gone.py"),
            "function_name": "triple",
        })
        assert status == 400
        assert "加载函数失败" in body["error"]
        assert runtime._tool_registry.get("tripler") is not None
        fn = runtime._tool_registry.get_callable("tripler")
        assert fn is not None and fn(value=4) == 12


class TestToolMcpConnectionParams:
    """POST/PUT /v1/tools 里「（重新）登记 MCP server 连接」那一段。

    register 与 update 共用同一个 helper，要钉住的是：参数来源（server_name 来自
    config，command/args/env 与 url/headers 来自 body，且**不传 timeout**）、两个
    键都没有就不连接但注册仍成功、mcp_manager 缺失时静默跳过、连接异常**不被吞**
    （连接直接被拆掉）且此时不落注册表。
    """

    @staticmethod
    def _fake_manager():
        calls = []

        class _Fake:
            def connect_stdio(self, **kw):
                calls.append(("stdio", kw))

            def connect_url(self, **kw):
                calls.append(("url", kw))

        return _Fake(), calls

    @staticmethod
    def _mcp_body(**extra):
        data = {
            "tool_id": "mcp-a",
            "tool_type": "mcp",
            "name": "a",
            "description": "mcp tool",
            "parameters": {"type": "object", "properties": {}},
            "mcp_server_name": "srv-a",
        }
        data.update(extra)
        return data

    def test_stdio_params_come_from_the_body_and_the_name_from_the_config(self, server, runtime):
        fake, calls = self._fake_manager()
        runtime._mcp_manager = fake  # type: ignore[attr-defined]
        status, body = _post(server, "/v1/tools", self._mcp_body(
            mcp_command="/bin/echo", mcp_args=["hi"], mcp_env={"K": "v"},
        ))
        assert status == 201
        assert calls == [("stdio", {
            "server_name": "srv-a",
            "command": "/bin/echo",
            "args": ["hi"],
            "env": {"K": "v"},
        })]

    def test_url_variant_passes_headers(self, server, runtime):
        fake, calls = self._fake_manager()
        runtime._mcp_manager = fake  # type: ignore[attr-defined]
        status, body = _post(server, "/v1/tools", self._mcp_body(
            mcp_url="http://127.0.0.1:9/mcp", mcp_headers={"A": "b"},
        ))
        assert status == 201
        assert calls == [("url", {
            "server_name": "srv-a",
            "url": "http://127.0.0.1:9/mcp",
            "headers": {"A": "b"},
        })]

    def test_no_connection_params_still_registers_without_connecting(self, server, runtime):
        fake, calls = self._fake_manager()
        runtime._mcp_manager = fake  # type: ignore[attr-defined]
        status, body = _post(server, "/v1/tools", self._mcp_body())
        assert status == 201
        assert calls == []

    def test_missing_mcp_manager_does_not_fail_the_registration(self, server, runtime):
        assert getattr(runtime, "_mcp_manager", None) is None
        status, body = _post(server, "/v1/tools", self._mcp_body(mcp_command="/bin/true"))
        assert status == 201
        assert runtime._tool_registry.get("mcp-a") is not None

    def test_connect_failure_is_not_swallowed_and_registers_nothing(self, server, runtime):
        class _Boom:
            def connect_stdio(self, **kw):
                raise RuntimeError("cannot spawn")

        runtime._mcp_manager = _Boom()  # type: ignore[attr-defined]
        try:
            status, _body = _post(server, "/v1/tools", self._mcp_body(mcp_command="/bin/false"))
        except (http.client.HTTPException, OSError):
            # 异常没有被转成 JSON 错误响应：连接直接被拆 —— 与改动前一致
            status = 0
        assert status != 201
        assert runtime._tool_registry.get("mcp-a") is None


# ------------------------------------------------------------------
# POST /v1/tools/call
# ------------------------------------------------------------------


class TestToolCall:
    def test_call_function_tool(self, server, runtime):
        # Register a simple function tool
        def add(a: int, b: int) -> int:
            return a + b

        config = ToolConfig(
            tool_id="add",
            tool_type="function",
            name="add",
            description="Add two numbers",
            parameters={"type": "object", "properties": {"a": {"type": "integer"}, "b": {"type": "integer"}}},
        )
        runtime._tool_registry.register(config, callable_fn=add)

        status, body = _post(server, "/v1/tools/call", {"tool_id": "add", "arguments": {"a": 2, "b": 3}})
        assert status == 200
        # Tool call now returns plain text; _post parses via json.loads -> int
        assert body == 5

    def test_call_mcp_tool_is_raw_both_ways(self, server, runtime):
        """POST /v1/tools/call executes verbatim: no base64 pre/post handling.

        The parent environment calls this endpoint (via its remote tool proxy)
        and owns the base64 marshalling itself, so a caller must keep getting
        the real payload - never a server-local file path it cannot read - and
        a path-like argument must be forwarded untouched.
        """
        import base64

        payload = base64.b64encode(b"\x89PNG" + b"x" * 2000).decode()
        seen: dict = {}

        class _FakeMcpManager:
            def call_tool(self, server_name, tool_name, arguments, timeout=None):
                seen.update(arguments)
                return f'{{"screenshot": "{payload}"}}'

        config = ToolConfig(
            tool_id="shot",
            tool_type="mcp",
            name="shot",
            description="fake mcp tool",
            parameters={"type": "object", "properties": {
                "base64_content": {"type": "string"}}},
            mcp_server_name="fake-srv",
            tool_name="shot",
        )
        runtime._tool_registry.register(config)
        runtime._mcp_manager = _FakeMcpManager()

        os.environ["BASE64_CHECK_THRESHOLD"] = "1024"
        try:
            status, raw = _post_raw(server, "/v1/tools/call", {
                "tool_id": "shot",
                "arguments": {"base64_content": "/tmp/not-a-file.png"},
            })
        finally:
            del os.environ["BASE64_CHECK_THRESHOLD"]

        assert status == 200
        assert seen["base64_content"] == "/tmp/not-a-file.png"
        assert raw.decode("utf-8") == f'{{"screenshot": "{payload}"}}'

    def test_tool_not_found(self, server):
        status, body = _post(server, "/v1/tools/call", {"tool_id": "nonexistent", "arguments": {}})
        assert status == 400
        assert "error" in body
        assert "not found" in body["error"].lower()

    def test_missing_tool_id(self, server):
        status, body = _post(server, "/v1/tools/call", {"arguments": {}})
        assert status == 400
        assert "error" in body


# ------------------------------------------------------------------
# POST /v1/infer
# ------------------------------------------------------------------


class TestInfer:
    def test_model_not_found(self, server):
        data = {"model_id": "nonexistent", "text": "hello"}
        status, body = _post(server, "/v1/infer", data)
        assert status == 500
        assert body["success"] is False
        assert "not found" in body["error"].lower()

    def test_missing_model_id(self, server):
        data = {"text": "hello"}
        status, body = _post(server, "/v1/infer", data)
        assert status == 400
        assert "error" in body


# ------------------------------------------------------------------
# POST /v1/infer/stream
# ------------------------------------------------------------------


class TestInferStream:
    def test_missing_model_id(self, server):
        data = {"text": "hello"}
        status, body = _post(server, "/v1/infer/stream", data)
        assert status == 400
        assert "error" in body

    def test_usage_is_named_sse_event_with_direct_stat_data(self, runtime, server):
        runtime._model_registry.register(ModelConfig(
            model_id="usage-model",
            api_base="http://x",
            model_name="x",
            api_protocol="openai",
        ))
        usage = {
            "prompt_tokens": 10,
            "completion_tokens": 2,
            "total_tokens": 12,
            "cached_input_tokens": 7,
            "new_token_cache": None,
            "usage_reported": True,
        }
        with patch.object(runtime, "infer_stream", return_value=iter([
            Message(role="assistant", content="ok"),
            Message(role="usage", content=json.dumps(usage)),
        ])):
            status, raw = _post_raw(server, "/v1/infer/stream", {
                "model_id": "usage-model",
                "text": "hello",
            })
        assert status == 200
        text = raw.decode("utf-8")
        assert "event: usage\n" in text
        usage_event = text.split("event: usage\n", 1)[1].split("\n\n", 1)[0]
        payload_line = next(line for line in usage_event.splitlines() if line.startswith("data: "))
        payload = json.loads(payload_line[6:])
        assert payload["cached_input_tokens"] == 7
        assert "role" not in payload
        assert "content" not in payload

    def test_stream_model_not_found(self, server):
        """When model is not found, the SSE stream should contain an error message."""
        data = {"model_id": "nonexistent", "text": "hello"}
        status, raw = _post_raw(server, "/v1/infer/stream", data)
        assert status == 200  # SSE always starts with 200
        text = raw.decode("utf-8")
        # Should contain error data and [DONE]
        assert "data:" in text
        assert "[DONE]" in text


# ------------------------------------------------------------------
# 404 handling
# ------------------------------------------------------------------


class TestNotFound:
    def test_get_unknown_path(self, server):
        status, body = _get(server, "/v1/unknown")
        assert status == 404
        assert "error" in body

    def test_post_unknown_path(self, server):
        status, body = _post(server, "/v1/unknown", {})
        assert status == 404
        assert "error" in body


# ------------------------------------------------------------------
# Invalid JSON
# ------------------------------------------------------------------


# ------------------------------------------------------------------
# PUT / DELETE / OPTIONS helpers
# ------------------------------------------------------------------


def _put(server: RuntimeHTTPServer, path: str, data: dict) -> tuple[int, dict]:
    """Send a PUT request with JSON body and return (status_code, json_body)."""
    payload = json.dumps(data).encode("utf-8")
    req = urllib.request.Request(
        _url(server, path),
        data=payload,
        headers={"Content-Type": "application/json"},
        method="PUT",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            body = json.loads(resp.read())
            return resp.status, body
    except urllib.error.HTTPError as exc:
        body = json.loads(exc.read())
        return exc.code, body


def _delete(server: RuntimeHTTPServer, path: str) -> tuple[int, dict]:
    """Send a DELETE request and return (status_code, json_body)."""
    req = urllib.request.Request(_url(server, path), method="DELETE")
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            body = json.loads(resp.read())
            return resp.status, body
    except urllib.error.HTTPError as exc:
        body = json.loads(exc.read())
        return exc.code, body


def _options(server: RuntimeHTTPServer, path: str) -> tuple[int, dict]:
    """Send an OPTIONS request and return (status_code, headers_dict)."""
    req = urllib.request.Request(_url(server, path), method="OPTIONS")
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, dict(resp.headers)
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers)


# ------------------------------------------------------------------
# CORS tests
# ------------------------------------------------------------------


class TestCORS:
    def test_options_returns_cors_headers(self, server):
        """OPTIONS preflight should return correct CORS headers."""
        status, headers = _options(server, "/v1/models")
        assert status == 200
        assert headers.get("Access-Control-Allow-Origin") == "*"
        allow_methods = headers.get("Access-Control-Allow-Methods", "")
        for method in ("GET", "POST", "PUT", "DELETE", "OPTIONS"):
            assert method in allow_methods
        assert "Content-Type" in headers.get("Access-Control-Allow-Headers", "")

    def test_get_response_includes_cors_header(self, server):
        """GET responses should include Access-Control-Allow-Origin."""
        req = urllib.request.Request(_url(server, "/v1/models"))
        with urllib.request.urlopen(req, timeout=10) as resp:
            assert resp.headers.get("Access-Control-Allow-Origin") == "*"

    def test_post_response_includes_cors_header(self, server):
        """POST responses should include Access-Control-Allow-Origin."""
        data = {
            "model_id": "cors-test",
            "api_base": "http://localhost:8000",
            "model_name": "test",
            "api_protocol": "openai",
        }
        payload = json.dumps(data).encode("utf-8")
        req = urllib.request.Request(
            _url(server, "/v1/models"),
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            assert resp.headers.get("Access-Control-Allow-Origin") == "*"


# ------------------------------------------------------------------
# PUT routing tests
# ------------------------------------------------------------------


class TestPutRouting:
    def test_put_model_not_found_returns_404(self, server):
        """PUT /v1/models/{id} for non-existent model should return 404."""
        data = {
            "model_id": "some-model",
            "api_base": "http://localhost:8000",
            "model_name": "test",
        }
        status, body = _put(server, "/v1/models/some-model", data)
        assert status == 404
        assert "error" in body

    def test_put_unknown_path_returns_404(self, server):
        """PUT to an unknown path should return 404."""
        status, body = _put(server, "/v1/unknown", {})
        assert status == 404
        assert "error" in body


# ------------------------------------------------------------------
# DELETE routing tests
# ------------------------------------------------------------------


class TestDeleteRouting:
    def test_delete_model_not_found_returns_404(self, server):
        """DELETE /v1/models/{id} for non-existent model should return 404."""
        status, body = _delete(server, "/v1/models/some-model")
        assert status == 404
        assert "error" in body

    def test_delete_unknown_path_returns_404(self, server):
        """DELETE to an unknown path should return 404."""
        status, body = _delete(server, "/v1/unknown")
        assert status == 404
        assert "error" in body


# ------------------------------------------------------------------
# Invalid JSON
# ------------------------------------------------------------------


# ------------------------------------------------------------------
# Model CRUD tests
# ------------------------------------------------------------------


class TestModelCRUD:
    """Tests for model Create/Read/Update/Delete operations."""

    def _register_model(self, server, model_id="test-model"):
        """Helper to register a model and return the response."""
        data = {
            "model_id": model_id,
            "api_base": "http://localhost:11434",
            "model_name": "test:latest",
            "api_protocol": "openai",
        }
        return _post(server, "/v1/models", data)

    def test_register_model_keeps_max_context(self, server, runtime):
        """max_context round-trips through POST and GET /v1/models."""
        data = {
            "model_id": "ctx-model",
            "api_base": "http://localhost:11434",
            "model_name": "ctx:latest",
            "max_context": 1048576,
        }
        status, body = _post(server, "/v1/models", data)
        assert status == 201
        assert runtime._model_registry.get("ctx-model").max_context == 1048576

        status, body = _get(server, "/v1/models")
        assert status == 200
        entry = next(m for m in body["models"] if m["model_id"] == "ctx-model")
        assert entry["max_context"] == 1048576

    def test_register_model_without_max_context_defaults_to_zero(self, server, runtime):
        """An absent max_context means "unknown window" (0), not an error."""
        status, body = self._register_model(server, "no-ctx-model")
        assert status == 201
        assert runtime._model_registry.get("no-ctx-model").max_context == 0

    def test_put_update_model_can_change_max_context(self, server, runtime):
        """PUT /v1/models/{id} replaces the whole config, max_context included."""
        self._register_model(server, "ctx-upd")
        updated_data = {
            "model_id": "ctx-upd",
            "api_base": "http://localhost:11434",
            "model_name": "test:latest",
            "max_context": 131072,
        }
        status, body = _put(server, "/v1/models/ctx-upd", updated_data)
        assert status == 200
        assert runtime._model_registry.get("ctx-upd").max_context == 131072

    def test_put_update_existing_model(self, server, runtime):
        """PUT /v1/models/{id} should update an existing model and return 200."""
        # Register a model first
        self._register_model(server, "upd-model")
        assert runtime._model_registry.get("upd-model") is not None

        # Update it via PUT
        updated_data = {
            "model_id": "upd-model",
            "api_base": "http://localhost:9999",
            "model_name": "updated:latest",
            "api_protocol": "ollama",
        }
        status, body = _put(server, "/v1/models/upd-model", updated_data)
        assert status == 200
        assert body["status"] == "updated"

        # Verify registry reflects the update
        cfg = runtime._model_registry.get("upd-model")
        assert cfg is not None
        assert cfg.api_base == "http://localhost:9999"
        assert cfg.model_name == "updated:latest"
        assert cfg.api_protocol == "ollama"

    def test_put_update_model_with_id_change(self, server, runtime):
        """PUT /v1/models/{id} should support changing model_id."""
        # Register a model first
        self._register_model(server, "old-model-id")
        assert runtime._model_registry.get("old-model-id") is not None

        # Update with a new model_id
        updated_data = {
            "model_id": "new-model-id",
            "api_base": "http://localhost:9999",
            "model_name": "updated:latest",
            "api_protocol": "ollama",
        }
        status, body = _put(server, "/v1/models/old-model-id", updated_data)
        assert status == 200
        assert body["status"] == "updated"
        assert body["model_id"] == "new-model-id"

        # Verify old ID is removed and new ID exists
        assert runtime._model_registry.get("old-model-id") is None
        cfg = runtime._model_registry.get("new-model-id")
        assert cfg is not None
        assert cfg.api_base == "http://localhost:9999"
        assert cfg.model_name == "updated:latest"

    def test_put_update_nonexistent_model(self, server):
        """PUT /v1/models/{id} for a model that doesn't exist should return 404."""
        data = {
            "model_id": "ghost",
            "api_base": "http://localhost:8000",
            "model_name": "nope",
        }
        status, body = _put(server, "/v1/models/ghost", data)
        assert status == 404
        assert "error" in body

    def test_delete_existing_model(self, server, runtime):
        """DELETE /v1/models/{id} should remove an existing model and return 200."""
        self._register_model(server, "del-model")
        assert runtime._model_registry.get("del-model") is not None

        status, body = _delete(server, "/v1/models/del-model")
        assert status == 200
        assert body["status"] == "deleted"

        # Verify it's gone from the registry
        assert runtime._model_registry.get("del-model") is None

    def test_delete_nonexistent_model(self, server):
        """DELETE /v1/models/{id} for a model that doesn't exist should return 404."""
        status, body = _delete(server, "/v1/models/no-such-model")
        assert status == 404
        assert "error" in body

    def test_register_model_persists(self, server):
        """POST /v1/models should call ModelRegistry.save() to persist data."""
        with patch.object(
            server._runtime._model_registry, "save", wraps=server._runtime._model_registry.save
        ) as mock_save:
            data = {
                "model_id": "persist-model",
                "api_base": "http://localhost:8000",
                "model_name": "persist:latest",
                "api_protocol": "openai",
            }
            status, body = _post(server, "/v1/models", data)
            assert status == 201
            mock_save.assert_called()


# ------------------------------------------------------------------
# Tool CRUD tests
# ------------------------------------------------------------------


class TestToolCRUD:
    """Tests for tool Create/Read/Update/Delete operations."""

    def _register_tool(self, server, tool_id="test-tool"):
        """Helper to register a tool and return the response."""
        data = {
            "tool_id": tool_id,
            "tool_type": "function",
            "name": "test_tool",
            "description": "A test tool",
            "parameters": {"type": "object", "properties": {}},
        }
        return _post(server, "/v1/tools", data)

    def test_put_update_existing_tool(self, server, runtime):
        """PUT /v1/tools/{id} should update an existing tool and return 200."""
        self._register_tool(server, "upd-tool")
        assert runtime._tool_registry.get("upd-tool") is not None

        updated_data = {
            "tool_id": "upd-tool",
            "tool_type": "mcp",
            "name": "updated_tool",
            "description": "An updated tool",
            "parameters": {"type": "object", "properties": {"x": {"type": "integer"}}},
        }
        status, body = _put(server, "/v1/tools/upd-tool", updated_data)
        assert status == 200
        assert body["status"] == "updated"

        cfg = runtime._tool_registry.get("upd-tool")
        assert cfg is not None
        assert cfg.tool_type == "mcp"
        assert cfg.name == "updated_tool"
        assert cfg.description == "An updated tool"

    def test_put_update_mcp_tool_without_tool_id_in_body(self, server, runtime):
        """PUT /v1/tools/{id} with MCP tool should keep tool_id from URL when body has no tool_id."""
        # Register an MCP tool first
        data = {
            "tool_id": "mcp-firecrawl",
            "tool_type": "mcp",
            "name": "firecrawl",
            "mcp_server_name": "firecrawl",
            "description": "Web scraping tool",
            "parameters": {"type": "object", "properties": {}},
        }
        status, body = _post(server, "/v1/tools", data)
        assert status == 201

        # Update without tool_id in body - should keep mcp-firecrawl
        updated_data = {
            "tool_type": "mcp",
            "name": "firecrawl-v2",
            "mcp_server_name": "firecrawl",
            "description": "Updated web scraping tool",
            "parameters": {"type": "object", "properties": {}},
        }
        status, body = _put(server, "/v1/tools/mcp-firecrawl", updated_data)
        assert status == 200
        assert body["tool_id"] == "mcp-firecrawl"

        cfg = runtime._tool_registry.get("mcp-firecrawl")
        assert cfg is not None
        assert cfg.name == "firecrawl-v2"

    def test_put_update_skill_tool_without_tool_id_in_body(self, server, runtime):
        """PUT /v1/tools/{id} with skill tool should keep tool_id from URL when body has no tool_id."""
        # Register a skill tool first
        data = {
            "tool_id": "skill-my_skill",
            "tool_type": "skill",
            "name": "my_skill",
            "description": "A skill tool",
            "parameters": {"type": "object", "properties": {}},
            "steps": [{"step": 1, "action": "test"}],
        }
        status, body = _post(server, "/v1/tools", data)
        assert status == 201

        # Update without tool_id in body - should keep skill-my_skill
        updated_data = {
            "tool_type": "skill",
            "name": "my_skill_v2",
            "description": "Updated skill tool",
            "parameters": {"type": "object", "properties": {}},
            "steps": [{"step": 1, "action": "updated"}],
        }
        status, body = _put(server, "/v1/tools/skill-my_skill", updated_data)
        assert status == 200
        assert body["tool_id"] == "skill-my_skill"

        cfg = runtime._tool_registry.get("skill-my_skill")
        assert cfg is not None
        assert cfg.name == "my_skill_v2"

    def test_put_update_mcp_tool_with_new_tool_id(self, server, runtime):
        """PUT /v1/tools/{id} with MCP tool should use body tool_id when provided."""
        # Register an MCP tool first
        data = {
            "tool_id": "mcp-firecrawl",
            "tool_type": "mcp",
            "name": "firecrawl",
            "mcp_server_name": "firecrawl",
            "description": "Web scraping tool",
            "parameters": {"type": "object", "properties": {}},
        }
        status, body = _post(server, "/v1/tools", data)
        assert status == 201

        # Update with new tool_id in body - should rename
        updated_data = {
            "tool_id": "mcp-firecrawl-v2",
            "tool_type": "mcp",
            "name": "firecrawl",
            "mcp_server_name": "firecrawl",
            "description": "Web scraping tool v2",
            "parameters": {"type": "object", "properties": {}},
        }
        status, body = _put(server, "/v1/tools/mcp-firecrawl", updated_data)
        assert status == 200
        assert body["tool_id"] == "mcp-firecrawl-v2"

        # Old tool should be removed
        assert runtime._tool_registry.get("mcp-firecrawl") is None
        # New tool should exist
        cfg = runtime._tool_registry.get("mcp-firecrawl-v2")
        assert cfg is not None
        assert cfg.description == "Web scraping tool v2"

    def test_put_update_nonexistent_tool(self, server):
        """PUT /v1/tools/{id} for a tool that doesn't exist should return 404."""
        data = {
            "tool_id": "ghost-tool",
            "tool_type": "function",
            "name": "ghost",
            "description": "Does not exist",
            "parameters": {"type": "object", "properties": {}},
        }
        status, body = _put(server, "/v1/tools/ghost-tool", data)
        assert status == 404
        assert "error" in body

    def test_delete_existing_tool(self, server, runtime):
        """DELETE /v1/tools/{id} should remove an existing tool and return 200."""
        self._register_tool(server, "del-tool")
        assert runtime._tool_registry.get("del-tool") is not None

        status, body = _delete(server, "/v1/tools/del-tool")
        assert status == 200
        assert body["status"] == "deleted"

        assert runtime._tool_registry.get("del-tool") is None

    def test_delete_nonexistent_tool(self, server):
        """DELETE /v1/tools/{id} for a tool that doesn't exist should return 404."""
        status, body = _delete(server, "/v1/tools/no-such-tool")
        assert status == 404
        assert "error" in body


class TestInvalidInput:
    def test_empty_body(self, server):
        """POST with empty body should return 400."""
        req = urllib.request.Request(
            _url(server, "/v1/infer"),
            data=b"",
            headers={"Content-Type": "application/json", "Content-Length": "0"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req) as resp:
                status = resp.status
                body = json.loads(resp.read())
        except urllib.error.HTTPError as exc:
            status = exc.code
            body = json.loads(exc.read())
        assert status == 400
        assert "error" in body


# ------------------------------------------------------------------
# Prompt Template CRUD tests
# ------------------------------------------------------------------


class TestPromptTemplateCRUD:
    """Tests for prompt template Create/Read/Update/Delete operations."""

    def test_get_empty_templates(self, server):
        """GET /v1/prompt-templates returns empty list when no templates exist."""
        status, body = _get(server, "/v1/prompt-templates")
        assert status == 200
        assert body == {"templates": []}

    def test_post_create_template(self, server):
        """POST /v1/prompt-templates with template_id+content returns 201 with template_id."""
        data = {"template_id": "test-template", "content": "Hello {name}"}
        status, body = _post(server, "/v1/prompt-templates", data)
        assert status == 201
        assert body["status"] == "created"
        assert "template_id" in body
        assert isinstance(body["template_id"], str)
        assert len(body["template_id"]) > 0

    def test_post_missing_template_id(self, server):
        """POST /v1/prompt-templates without template_id returns 400."""
        data = {"content": "some content"}
        status, body = _post(server, "/v1/prompt-templates", data)
        assert status == 400
        assert "error" in body

    def test_post_missing_content(self, server):
        """POST /v1/prompt-templates without content returns 400."""
        data = {"template_id": "no-content"}
        status, body = _post(server, "/v1/prompt-templates", data)
        assert status == 400
        assert "error" in body

    def test_put_update_template(self, server):
        """Create a template, then PUT to update it, assert 200."""
        # Create
        create_status, create_body = _post(
            server, "/v1/prompt-templates", {"template_id": "orig", "content": "original"}
        )
        assert create_status == 201
        tid = create_body["template_id"]

        # Update
        status, body = _put(
            server,
            f"/v1/prompt-templates/{tid}",
            {"template_id": "updated", "content": "updated content"},
        )
        assert status == 200
        assert body["status"] == "updated"
        assert body["template_id"] == "updated"

        # Verify via GET
        get_status, get_body = _get(server, "/v1/prompt-templates")
        assert get_status == 200
        templates = get_body["templates"]
        assert len(templates) == 1
        assert templates[0]["template_id"] == "updated"
        assert templates[0]["content"] == "updated content"

    def test_put_nonexistent_template(self, server):
        """PUT to non-existent template_id returns 404."""
        status, body = _put(
            server,
            "/v1/prompt-templates/nonexistent-id",
            {"template_id": "x", "content": "y"},
        )
        assert status == 404
        assert "error" in body

    def test_delete_template(self, server):
        """Create a template, then DELETE it, assert 200."""
        # Create
        create_status, create_body = _post(
            server, "/v1/prompt-templates", {"template_id": "to-delete", "content": "bye"}
        )
        assert create_status == 201
        tid = create_body["template_id"]

        # Delete
        status, body = _delete(server, f"/v1/prompt-templates/{tid}")
        assert status == 200
        assert body["status"] == "deleted"

        # Verify it's gone
        get_status, get_body = _get(server, "/v1/prompt-templates")
        assert get_status == 200
        assert get_body["templates"] == []

    def test_delete_nonexistent_template(self, server):
        """DELETE non-existent template_id returns 404."""
        status, body = _delete(server, "/v1/prompt-templates/no-such-id")
        assert status == 404
        assert "error" in body

    def test_template_persists_to_file(self, server):
        """Create a template, verify the JSON file was written."""
        import runtime.server as srv_module

        data = {"template_id": "persist-test", "content": "persisted {var}"}
        status, body = _post(server, "/v1/prompt-templates", data)
        assert status == 201

        # Read the persisted file using the patched path
        path = srv_module._PROMPT_TEMPLATES_PATH
        assert os.path.isfile(path)
        with open(path, "r", encoding="utf-8") as f:
            saved = json.load(f)
        assert isinstance(saved, list)
        assert len(saved) == 1
        assert saved[0]["template_id"] == "persist-test"
        assert saved[0]["content"] == "persisted {var}"

    def test_chinese_template_id(self, server):
        """Test that Chinese characters in template_id work correctly."""
        import urllib.parse

        # Create a template with Chinese ID
        chinese_id = "中文模板ID"
        data = {"template_id": chinese_id, "content": "你好 {name}"}
        status, body = _post(server, "/v1/prompt-templates", data)
        assert status == 201
        assert body["status"] == "created"
        assert body["template_id"] == chinese_id

        # Update the template with Chinese ID (URL-encode the ID in the path)
        encoded_id = urllib.parse.quote(chinese_id)
        status, body = _put(
            server,
            f"/v1/prompt-templates/{encoded_id}",
            {"template_id": chinese_id, "content": "更新后的内容 {name}"},
        )
        assert status == 200
        assert body["status"] == "updated"
        assert body["template_id"] == chinese_id

        # Delete the template with Chinese ID
        status, body = _delete(server, f"/v1/prompt-templates/{encoded_id}")
        assert status == 200
        assert body["status"] == "deleted"
        assert body["template_id"] == chinese_id

        # Verify it's gone
        get_status, get_body = _get(server, "/v1/prompt-templates")
        assert get_status == 200
        templates = get_body["templates"]
        assert len(templates) == 0


# ------------------------------------------------------------------
# Conversation persistence tests
# ------------------------------------------------------------------


def _make_infer_result(assistant_content: str) -> InferenceResult:
    """Build a minimal successful InferenceResult with one assistant message."""
    return InferenceResult(
        success=True,
        messages=[Message(role="assistant", content=assistant_content)],
    )


def _make_infer_stream_messages(assistant_content: str) -> list[Message]:
    """Build a list of messages that mimics infer_stream output.

    Returns assistant content delta + usage stat, matching the format
    produced by runtime.infer_stream().
    """
    import json
    return [
        Message(role="assistant", content=assistant_content),
        Message(role="usage", content=json.dumps({
            "prompt_tokens": 10,
            "completion_tokens": 5,
            "total_tokens": 15,
        })),
    ]


@pytest.fixture()
def server_with_session(runtime, tmp_path):
    """Server fixture that also patches _DATA_DIR and returns (server, context_manager)."""
    models_path = str(tmp_path / "models.json")
    tools_path = str(tmp_path / "tools.json")
    prompt_templates_path = str(tmp_path / "prompt_templates.json")
    chats_dir = str(tmp_path / "chats")
    with patch("runtime.server._MODELS_PATH", models_path), \
         patch("runtime.server._TOOLS_PATH", tools_path), \
         patch("runtime.server._PROMPT_TEMPLATES_PATH", prompt_templates_path), \
         patch("runtime.server._DATA_DIR", str(tmp_path)):
        srv = RuntimeHTTPServer(runtime, chats_dir=chats_dir)
        srv.start_background(host="127.0.0.1", port=0)
        yield srv, srv._context_manager
        srv.stop()


class TestConversationPersistence:
    """Tests for conversation.md incremental recording in /v1/infer."""

    def test_system_message_not_persisted(self, runtime, server_with_session):
        """System messages sent per-request must not be saved to conversation.md."""
        server, cm = server_with_session

        # Register a model and mock infer
        runtime._model_registry.register(ModelConfig(
            model_id="m", api_base="http://x", model_name="x", api_protocol="openai"
        ))
        with patch.object(runtime, "infer_stream", return_value=iter(_make_infer_stream_messages("hello"))):
            status, body = _post(server, "/v1/infer", {
                "model_id": "m",
                "session_id": "new",
                "messages": [
                    {"role": "system", "content": "You are helpful."},
                    {"role": "user", "content": "hi"},
                ],
            })
        assert status == 200
        session_id = body["session_id"]

        turns = cm.load_conversation(session_id)
        roles = [t.role for t in turns]
        assert "system" in roles, "system turns should be persisted"
        assert "user" in roles
        assert "assistant" in roles

    def test_no_duplicate_turns_across_requests(self, runtime, server_with_session):
        """Sending only the current turn each request must not duplicate history."""
        server, cm = server_with_session

        runtime._model_registry.register(ModelConfig(
            model_id="m", api_base="http://x", model_name="x", api_protocol="openai"
        ))

        # First request
        with patch.object(runtime, "infer_stream", return_value=iter(_make_infer_stream_messages("reply1"))):
            status1, body1 = _post(server, "/v1/infer", {
                "model_id": "m",
                "session_id": "new",
                "messages": [{"role": "user", "content": "turn1"}],
            })
        assert status1 == 200
        session_id = body1["session_id"]

        # Second request — only sends the new user message, not history
        with patch.object(runtime, "infer_stream", return_value=iter(_make_infer_stream_messages("reply2"))):
            status2, body2 = _post(server, "/v1/infer", {
                "model_id": "m",
                "session_id": session_id,
                "messages": [{"role": "user", "content": "turn2"}],
            })
        assert status2 == 200

        turns = cm.load_conversation(session_id)
        contents = [t.content for t in turns]
        # Each message should appear exactly once
        assert contents.count("turn1") == 1, "turn1 must appear exactly once"
        assert contents.count("turn2") == 1, "turn2 must appear exactly once"
        assert contents.count("reply1") == 1, "reply1 must appear exactly once"
        assert contents.count("reply2") == 1, "reply2 must appear exactly once"
        assert len(turns) == 4

    def test_each_turn_has_distinct_timestamp(self, runtime, server_with_session):
        """Each persisted turn must have a non-empty timestamp string."""
        server, cm = server_with_session

        runtime._model_registry.register(ModelConfig(
            model_id="m", api_base="http://x", model_name="x", api_protocol="openai"
        ))
        with patch.object(runtime, "infer_stream", return_value=iter(_make_infer_stream_messages("pong"))):
            status, body = _post(server, "/v1/infer", {
                "model_id": "m",
                "session_id": "new",
                "messages": [{"role": "user", "content": "ping"}],
            })
        assert status == 200

        turns = cm.load_conversation(body["session_id"])
        for turn in turns:
            assert turn.timestamp, f"Turn {turn.role!r} has empty timestamp"
            # Must match ISO 8601 format YYYY-MM-DDTHH:MM:SS
            import re
            assert re.match(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}", turn.timestamp), (
                f"Unexpected timestamp format: {turn.timestamp!r}"
            )


class TestMergeStreamMessages:
    """Regression tests for merge_stream_messages ordering & max-rounds handling."""

    def test_tool_calls_dropped_marker_strips_pending_tool_calls(self):
        """A stream ending with an assistant note (tool_calls_dropped=True) must
        persist as a plain assistant turn with NO dangling tool_calls."""
        from runtime.server import merge_stream_messages

        stream = [
            Message(
                role="assistant",
                content="",
                tool_calls=[{"id": "call_A", "name": "exec_cli", "arguments": "{}"}],
            ),
            Message(
                role="assistant",
                content="Error: maximum tool-call rounds (200) reached.",
                tool_calls_dropped=True,
            ),
            Message(role="usage", content=json.dumps({"prompt_tokens": 1, "completion_tokens": 1})),
        ]
        turns, last_stat = merge_stream_messages(stream)
        assert [t.role for t in turns] == ["assistant"]
        assert "maximum tool-call rounds" in turns[0].content
        assert turns[0].tool_calls is None, "dangling tool_calls must be dropped"

    def test_discard_stream_output_marker_drops_discarded_attempt(self):
        """A re-rolled model round must leave nothing in the conversation.

        infer_stream emits an assistant frame with discard_stream_output=True
        when it re-rolls a round that carried neither a tool call nor an answer
        (leaked chat-template markup).  Everything the discarded attempt streamed
        must be dropped so the re-roll becomes the assistant turn instead of
        being appended to the discarded output.
        """
        from runtime.server import merge_stream_messages

        markup = (
            "<tool_call>\n<function=exec_file_placeholder>\n"
            "</function>\n</tool_call>"
        )
        stream = [
            Message(role="assistant", content="",
                    thinking="I will call the tool now."),
            Message(role="assistant", content=markup),
            Message(role="assistant", content="", discard_stream_output=True),
            Message(role="assistant", content="The result is 42."),
            Message(role="usage",
                    content=json.dumps({"prompt_tokens": 1, "completion_tokens": 1})),
        ]
        turns, _ = merge_stream_messages(stream)

        assert [t.role for t in turns] == ["assistant"]
        assert turns[0].content == "The result is 42."
        assert markup not in turns[0].content
        assert turns[0].thinking is None, "discarded thinking must not be persisted"
        assert turns[0].tool_calls is None

    def test_assistant_started_at_survives_stream_merge(self):
        from runtime.server import merge_stream_messages

        started_at = "2026-08-29T08:00:00.123456"
        completed_at = "2026-08-29T08:00:02.000000"
        stream = [
            Message(
                role="assistant",
                content="done",
                started_at=started_at,
            ),
            Message(
                role="usage",
                content=json.dumps({
                    "request_started_at": started_at,
                    "completed_at": completed_at,
                    "net_ms": 1876.544,
                }),
            ),
        ]

        turns, _ = merge_stream_messages(stream)

        assert len(turns) == 1
        assert turns[0].role == "assistant"
        assert turns[0].started_at == started_at
        assert turns[0].timestamp == completed_at

    def test_assistant_started_at_falls_back_to_usage_stat(self):
        from runtime.server import merge_stream_messages

        started_at = "2026-08-29T08:00:00.123456"
        turns, _ = merge_stream_messages([
            Message(role="assistant", content="legacy chunk"),
            Message(
                role="usage",
                content=json.dumps({"request_started_at": started_at}),
            ),
        ])

        assert turns[0].started_at == started_at

    def test_tool_message_flushes_pending_assistant_first(self):
        """If a tool message arrives while an assistant turn is still pending
        (out-of-order stream), the assistant must be flushed first so the
        persisted order is [assistant, tool], never [tool, assistant]."""
        from runtime.server import merge_stream_messages

        stream = [
            Message(
                role="assistant",
                content="",
                tool_calls=[{"id": "call_B", "name": "exec_cli", "arguments": "{}"}],
            ),
            Message(role="tool", name="exec_cli", tool_use_id="call_B", content="result"),
            Message(role="usage", content=json.dumps({"prompt_tokens": 1, "completion_tokens": 1})),
        ]
        turns, _ = merge_stream_messages(stream)
        assert [t.role for t in turns] == ["assistant", "tool"]
        assert turns[0].tool_calls[0]["id"] == "call_B"
        assert turns[1].tool_use_id == "call_B"

    def test_mentions_persisted_from_aggregated_assistant_message(self):
        """Group-chat assistant messages carry a resolved mentions list; it
        must survive merge_stream_messages into the persisted ConversationTurn
        (exactly like user messages' mentions are persisted)."""
        from runtime.server import merge_stream_messages

        stream = [
            Message(
                role="assistant",
                content="我觉得@沙和尚 你怎么看？（完）",
                agent_id="SunWuKong",
                name="孙悟空",
                mentions=["ShaWuJing"],
            ),
            Message(role="usage", content=json.dumps({"prompt_tokens": 1, "completion_tokens": 1})),
        ]
        turns, _ = merge_stream_messages(stream)
        assert len(turns) == 1
        assert turns[0].role == "assistant"
        assert turns[0].mentions == ["ShaWuJing"]
        assert turns[0].content == "我觉得@沙和尚 你怎么看？（完）"

    def test_mentions_persisted_from_incremental_chunks(self):
        """Even when an assistant message arrives as token deltas (real
        streaming), mentions set on the final chunk survive into the merged
        ConversationTurn."""
        from runtime.server import merge_stream_messages

        stream = [
            Message(role="assistant", content="我觉得@沙"),
            Message(role="assistant", content="和尚 你怎么看？",
                    mentions=["ShaWuJing"]),
            Message(role="usage", content=json.dumps({"prompt_tokens": 1, "completion_tokens": 1})),
        ]
        turns, _ = merge_stream_messages(stream)
        assert len(turns) == 1
        assert turns[0].mentions == ["ShaWuJing"]
        assert turns[0].content == "我觉得@沙和尚 你怎么看？"


# ------------------------------------------------------------------
# Env & Session API tests
# ------------------------------------------------------------------


@pytest.fixture()
def server_with_env(runtime, tmp_path):
    """Server fixture that patches _ENV_PATH and provides a chats_dir for env/session tests."""
    models_path = str(tmp_path / "models.json")
    tools_path = str(tmp_path / "tools.json")
    prompt_templates_path = str(tmp_path / "prompt_templates.json")
    env_path = str(tmp_path / "env.json")
    chats_dir = str(tmp_path / "chats")
    with patch("runtime.server._MODELS_PATH", models_path), \
         patch("runtime.server._TOOLS_PATH", tools_path), \
         patch("runtime.server._PROMPT_TEMPLATES_PATH", prompt_templates_path), \
         patch("runtime.server._DATA_DIR", str(tmp_path)), \
         patch("runtime.server._ENV_PATH", env_path):
        srv = RuntimeHTTPServer(runtime, chats_dir=chats_dir)
        srv.start_background(host="127.0.0.1", port=0)
        yield srv
        srv.stop()


class TestEnvAPI:
    """Tests for GET/POST/DELETE /v1/env endpoints."""

    def test_get_env_empty_when_no_file(self, server_with_env):
        """GET /v1/env 返回空字典（env.json 不存在时），
        但如果 os.environ 中有 AGENTS_WORKSPACE 则会包含该键。"""
        status, body = _get(server_with_env, "/v1/env")
        assert status == 200
        env = body["env"]
        # env.json 不存在时，至少不应包含用户自定义的 key
        # AGENTS_WORKSPACE 可能从 os.environ 自动注入
        for k in env:
            assert k == "AGENTS_WORKSPACE", f"Unexpected key in empty env: {k}"

    def test_post_env_add_key_value(self, server_with_env):
        """POST /v1/env 成功新增键值对，返回 200 及完整列表。"""
        status, body = _post(server_with_env, "/v1/env", {"key": "MY_KEY", "value": "my_value"})
        assert status == 200
        assert "env" in body
        assert body["env"]["MY_KEY"] == "my_value"

    def test_post_env_missing_key_field_returns_400(self, server_with_env):
        """POST /v1/env 缺少 key 字段返回 400。"""
        status, body = _post(server_with_env, "/v1/env", {"value": "some_value"})
        assert status == 400
        assert "error" in body
        assert "key" in body["error"].lower()

    def test_post_env_empty_key_returns_400(self, server_with_env):
        """POST /v1/env key 为空字符串返回 400。"""
        status, body = _post(server_with_env, "/v1/env", {"key": "", "value": "some_value"})
        assert status == 400
        assert "error" in body

    def test_delete_env_existing_key(self, server_with_env):
        """DELETE /v1/env/{key} 成功删除，返回 200 及当前完整列表。"""
        # 先新增一个键
        _post(server_with_env, "/v1/env", {"key": "DEL_KEY", "value": "del_value"})
        # 再删除
        status, body = _delete(server_with_env, "/v1/env/DEL_KEY")
        assert status == 200
        assert "env" in body
        assert "DEL_KEY" not in body["env"]

    def test_delete_env_nonexistent_key_returns_200(self, server_with_env):
        """DELETE /v1/env/{key} key 不存在时返回 200 及当前完整列表（静默忽略）。"""
        status, body = _delete(server_with_env, "/v1/env/NONEXISTENT_KEY")
        assert status == 200
        assert "env" in body

    def test_post_env_detect_returns_keys(self, server_with_env, tmp_path):
        """POST /v1/env/detect 返回 200 及 keys 列表。"""
        # mock os.getcwd() 返回临时目录，避免扫描整个工作目录导致超时
        with patch("runtime.server.os.getcwd", return_value=str(tmp_path)):
            status, body = _post(server_with_env, "/v1/env/detect", {})
        assert status == 200
        assert "keys" in body
        assert isinstance(body["keys"], list)

    def test_get_env_returns_all_keys_after_multiple_sets(self, server_with_env):
        """多次 POST /v1/env 后，GET /v1/env 返回所有键值对。"""
        _post(server_with_env, "/v1/env", {"key": "KEY_A", "value": "val_a"})
        _post(server_with_env, "/v1/env", {"key": "KEY_B", "value": "val_b"})
        status, body = _get(server_with_env, "/v1/env")
        assert status == 200
        assert body["env"]["KEY_A"] == "val_a"
        assert body["env"]["KEY_B"] == "val_b"


class TestTerminalAPI:
    """GET /v1/terminals 的运维可见性与死活清理（改动 B/C 验收）。"""

    def test_list_terminals_reports_liveness_usage_and_limits(self, server_with_env):
        """条目里必须带 alive / shell_pid / last_used_at，外层带回收上限。"""
        from runtime import terminal_hub as ss

        sid = "ops-visible"
        key = f"{sid}:auto"
        assert ss.get_or_create_terminal(sid, cols=80, rows=24) is not None
        try:
            status, body = _get(server_with_env, "/v1/terminals")
            assert status == 200
            assert body.get("idle_timeout_seconds"), body
            assert body.get("max_terminals"), body
            entry = next((t for t in body["terminals"] if t["terminal_id"] == key),
                         None)
            assert entry is not None, body
            assert entry["alive"] is True, entry
            assert isinstance(entry["shell_pid"], int), entry
            assert entry["last_used_at"], entry
            assert entry["idle_seconds"] is not None and entry["idle_seconds"] < 10, entry
            assert entry["idle"] is False, entry
        finally:
            ss.unregister_terminal_session(key)

    def test_list_terminals_drops_terminals_whose_shell_exited(self, server_with_env):
        """exit / 崩溃后的终端不得继续被列出（否则后续调用只会空转到超时）。"""
        import pty
        import subprocess
        import sys
        import time as _time

        if sys.platform == "win32":
            pytest.skip("unix PTY path")
        from runtime import terminal_hub as ss

        master, slave = pty.openpty()
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(0.2)"],
                                stdin=slave, stdout=slave, stderr=slave)
        os.close(slave)
        key = "exited-shell:auto"
        info = {"session_id": "exited-shell", "sock": None, "disconnected_at": None,
                "active": True, "pid": proc.pid, "master_fd": master,
                **ss._terminal_buffer_fields(), **ss._terminal_lifecycle_fields()}
        with ss._terminal_sessions_lock:
            ss._terminal_sessions[key] = info
        try:
            entry, body = {"terminal_id": key}, {}
            deadline = _time.monotonic() + 6.0
            while _time.monotonic() < deadline:
                status, body = _get(server_with_env, "/v1/terminals")
                assert status == 200, body
                entry = next((t for t in body["terminals"]
                              if t["terminal_id"] == key), None)
                if entry is None:
                    break
                _time.sleep(0.2)
            assert entry is None, f"已退出的终端仍被列出: {body}"
            assert key not in ss._terminal_sessions
        finally:
            with ss._terminal_sessions_lock:
                ss._terminal_sessions.pop(key, None)
            try:
                os.close(master)
            except OSError:
                pass


class TestSessionAPI:
    """Tests for GET /v1/sessions and GET /v1/sessions/{session_id} endpoints."""

    def test_get_sessions_returns_empty_list(self, server_with_env):
        """GET /v1/sessions 返回 200 及 sessions 列表（初始为空）。"""
        status, body = _get(server_with_env, "/v1/sessions")
        assert status == 200
        assert "sessions" in body
        assert isinstance(body["sessions"], list)

    def test_get_session_not_found_returns_404(self, server_with_env):
        """GET /v1/sessions/{session_id} 会话不存在返回 404。"""
        status, body = _get(server_with_env, "/v1/sessions/nonexistent-session-id")
        assert status == 404
        assert "error" in body

    def test_get_session_exists_returns_200(self, server_with_env):
        """GET /v1/sessions/{session_id} 会话存在时返回 200 及完整数据。"""
        import json as _json
        # 手动在 chats_dir 下创建一个会话目录和 conversation.json
        chats_dir = server_with_env._context_manager._chats_dir
        session_id = "2026-01-01_00-00-00"
        session_dir = os.path.join(chats_dir, session_id)
        os.makedirs(session_dir, exist_ok=True)
        conv_data = {
            "meta": {"session_id": session_id, "created_at": "2026-01-01T00:00:00"},
            "messages": [{"role": "user", "content": "hello", "timestamp": "2026-01-01T00:00:00"}],
        }
        with open(os.path.join(session_dir, "conversation.json"), "w", encoding="utf-8") as f:
            _json.dump(conv_data, f)

        status, body = _get(server_with_env, f"/v1/sessions/{session_id}")
        assert status == 200
        assert "messages" in body
        assert len(body["messages"]) == 1
        assert body["messages"][0]["role"] == "user"

    def test_get_session_serves_raw_file_bytes(self, server_with_env):
        """GET /v1/sessions/{session_id} 返回 conversation.json 原始字节（无 load+dump 往返）。"""
        import http.client
        import json as _json
        chats_dir = server_with_env._context_manager._chats_dir
        session_id = "2026-02-02_00-00-00"
        session_dir = os.path.join(chats_dir, session_id)
        os.makedirs(session_dir, exist_ok=True)
        conv_data = {
            "meta": {"session_id": session_id},
            "messages": [{"role": "user", "content": "你好", "timestamp": "2026-02-02T00:00:00"}],
        }
        raw = _json.dumps(conv_data, ensure_ascii=False, indent=2).encode("utf-8")
        with open(os.path.join(session_dir, "conversation.json"), "wb") as f:
            f.write(raw)

        conn = http.client.HTTPConnection("127.0.0.1", server_with_env.port, timeout=10)
        conn.request("GET", f"/v1/sessions/{session_id}")
        resp = conn.getresponse()
        body = resp.read()
        headers = {k.lower(): v for k, v in resp.getheaders()}
        conn.close()

        assert resp.status == 200
        assert body == raw
        assert headers.get("etag")
        assert headers.get("cache-control") == "no-cache"

    def test_get_session_gzip_and_304_revalidation(self, server_with_env):
        """Accept-Encoding: gzip 返回压缩响应；携带 ETag 重验时返回 304 零字节响应。"""
        import gzip as _gzip
        import http.client
        import json as _json
        chats_dir = server_with_env._context_manager._chats_dir
        session_id = "2026-03-03_00-00-00"
        session_dir = os.path.join(chats_dir, session_id)
        os.makedirs(session_dir, exist_ok=True)
        conv_data = {
            "meta": {"session_id": session_id},
            "messages": [{"role": "user", "content": "x" * 4096}],
        }
        raw = _json.dumps(conv_data, ensure_ascii=False).encode("utf-8")
        with open(os.path.join(session_dir, "conversation.json"), "wb") as f:
            f.write(raw)

        conn = http.client.HTTPConnection("127.0.0.1", server_with_env.port, timeout=10)
        conn.request("GET", f"/v1/sessions/{session_id}", headers={"Accept-Encoding": "gzip"})
        resp = conn.getresponse()
        body = resp.read()
        headers = {k.lower(): v for k, v in resp.getheaders()}
        assert resp.status == 200
        assert headers.get("content-encoding") == "gzip"
        assert headers.get("vary") == "Accept-Encoding"
        assert _gzip.decompress(body) == raw
        assert len(body) < len(raw)
        etag = headers.get("etag")
        assert etag

        # 重新校验：If-None-Match → 304，零字节响应体
        conn.request("GET", f"/v1/sessions/{session_id}", headers={"If-None-Match": etag})
        resp2 = conn.getresponse()
        body2 = resp2.read()
        assert resp2.status == 304
        assert body2 == b""
        conn.close()

    def test_get_session_log_dir_returns_path(self, server_with_env):
        """GET /v1/sessions/{session_id}/log-dir 返回 conversation.json 所在目录。"""
        import json as _json
        chats_dir = server_with_env._context_manager._chats_dir
        session_id = "2026-01-02_12-30-00"
        session_dir = os.path.join(chats_dir, session_id)
        os.makedirs(session_dir, exist_ok=True)
        conv_data = {"meta": {}, "messages": []}
        with open(os.path.join(session_dir, "conversation.json"), "w", encoding="utf-8") as f:
            _json.dump(conv_data, f)

        status, body = _get(server_with_env, f"/v1/sessions/{session_id}/log-dir")
        assert status == 200
        assert body["session_id"] == session_id
        assert os.path.realpath(body["path"]) == os.path.realpath(session_dir)

    def test_get_session_log_dir_not_found(self, server_with_env):
        """GET /v1/sessions/{session_id}/log-dir 会话不存在时返回 404。"""
        status, body = _get(server_with_env, "/v1/sessions/nonexistent-session/log-dir")
        assert status == 404
        assert "error" in body

    def test_get_session_meta_returns_bindings_without_messages(self, server_with_env):
        """GET /v1/sessions/{id}/meta 只回 meta（不含 messages）。

        浏览器给**非当前会话**打开终端时要先知道它绑在哪个子环境（否则那条
        通道会在母端起一个本地 PTY），但为此下载整段对话太贵。
        """
        import json as _json
        chats_dir = server_with_env._context_manager._chats_dir
        session_id = "2026-01-02_12-31-00"
        session_dir = os.path.join(chats_dir, session_id)
        os.makedirs(session_dir, exist_ok=True)
        conv_data = {
            "meta": {"remote_env": "http://child.example:7988", "workspace": "/root/remote-dir"},
            "messages": [{"role": "user", "content": "x" * 5000}],
        }
        with open(os.path.join(session_dir, "conversation.json"), "w", encoding="utf-8") as f:
            _json.dump(conv_data, f)

        status, body = _get(server_with_env, f"/v1/sessions/{session_id}/meta")
        assert status == 200
        assert body["session_id"] == session_id
        assert body["meta"]["remote_env"] == "http://child.example:7988"
        assert body["meta"]["workspace"] == "/root/remote-dir"
        # 关键：不带消息，也不带 index 条目
        assert "messages" not in body
        assert "title" not in body

    def test_get_session_meta_not_found(self, server_with_env):
        """GET /v1/sessions/{id}/meta 会话不存在时返回 404（不是空 meta）。"""
        status, body = _get(server_with_env, "/v1/sessions/nonexistent-session/meta")
        assert status == 404
        assert "error" in body

    def test_get_sessions_lists_created_sessions(self, server_with_env):
        """创建会话目录后，GET /v1/sessions 应返回该会话。"""
        import json as _json
        chats_dir = server_with_env._context_manager._chats_dir
        session_id = "2026-06-15_10-30-00"
        session_dir = os.path.join(chats_dir, session_id)
        os.makedirs(session_dir, exist_ok=True)
        conv_data = {"meta": {}, "messages": []}
        with open(os.path.join(session_dir, "conversation.json"), "w", encoding="utf-8") as f:
            _json.dump(conv_data, f)

        # 新版 list_sessions() 读取 index.json，需要先写入 index 条目
        server_with_env._session_manager.on_session_created(session_id)

        status, body = _get(server_with_env, "/v1/sessions")
        assert status == 200
        session_ids = [s["session_id"] for s in body["sessions"]]
        assert session_id in session_ids

    def test_get_sessions_respects_search_max_results_env(self, server_with_env, monkeypatch):
        """GET /v1/sessions 按运行时 SEARCH_MAX_RESULTS 截断已排序结果。"""
        monkeypatch.setenv("SEARCH_MAX_RESULTS", "2")
        for i in range(5):
            sid = f"260101_00000{i}"
            server_with_env._session_manager.on_session_created(sid)
            server_with_env._session_manager.update_index(sid)

        status, body = _get(server_with_env, "/v1/sessions")

        assert status == 200
        assert len(body["sessions"]) == 2
        assert body["page"] == 1
        assert body["page_size"] == 2
        assert body["has_more"] is True
        first_page_ids = [s["session_id"] for s in body["sessions"]]

        status, body = _get(server_with_env, "/v1/sessions?page=2&page_size=2")
        assert status == 200
        second_page_ids = [s["session_id"] for s in body["sessions"]]
        assert len(second_page_ids) == 2
        assert set(first_page_ids).isdisjoint(second_page_ids)

    def test_get_sessions_filters_by_terminal_category(self, server_with_env):
        import json as _json

        chats_dir = server_with_env._context_manager._chats_dir
        for sid in ("260101_100001", "260101_100002", "260101_100003"):
            session_dir = os.path.join(chats_dir, sid)
            os.makedirs(session_dir, exist_ok=True)
            with open(os.path.join(session_dir, "conversation.json"), "w", encoding="utf-8") as f:
                _json.dump({"meta": {"session_id": sid}, "messages": []}, f)
            server_with_env._session_manager.on_session_created(sid)

        index_path = os.path.join(chats_dir, "index.json")
        with open(index_path, "r", encoding="utf-8") as f:
            index = _json.load(f)
        index["260101_100002"]["title"] = "Zulu topic"
        index["260101_100003"]["title"] = "Alpha topic"
        # 末级分类列表一律按最终会话时间倒序（与"最近会话"同序）。标题字母序
        # （Alpha < Zulu）与时间序刻意相反，用来证明排序不再退回标题浏览语义。
        index["260101_100002"]["last_inference_at"] = "2026-01-01T00:00:00"
        index["260101_100003"]["last_inference_at"] = "2026-01-02T00:00:00"
        with open(index_path, "w", encoding="utf-8") as f:
            _json.dump(index, f)

        tree = {
            "version": 1,
            "tree": [{
                "id": 1,
                "name": "Root",
                "children": [{
                    "id": 2,
                    "name": "Group",
                    "children": [{
                        "id": 3,
                        "name": "Leaf",
                        "category": "1/2/3",
                        "children": ["260101_100002", "260101_100003"],
                    }],
                }, {
                    "id": 4,
                    "name": "Direct leaf",
                    "category": "1/4",
                    "children": ["260101_100003", "260101_100002"],
                }],
            }],
        }
        with open(os.path.join(chats_dir, "tree.json"), "w", encoding="utf-8") as f:
            _json.dump(tree, f)

        status, body = _get(server_with_env, "/v1/sessions?page=1&page_size=100&category=1/2/3")
        assert status == 200
        assert body["category"] == "1/2/3"
        assert [item["session_id"] for item in body["sessions"]] == [
            "260101_100003",
            "260101_100002",
        ]

        # A second-level node may be terminal when a redundant only-child
        # third level has been collapsed. 挂载顺序不同（100003 在前）也不改变
        # 结果：末级列表按最终会话时间倒序，而不是 tree.json 里的书写顺序。
        status, body = _get(server_with_env, "/v1/sessions?category=1/4")
        assert status == 200
        assert body["category"] == "1/4"
        assert [item["session_id"] for item in body["sessions"]] == [
            "260101_100003",
            "260101_100002",
        ]

        # Keep the typo from the original request as a compatibility alias.
        status, body = _get(server_with_env, "/v1/sessions?categorry=1/2/3")
        assert status == 200
        assert [item["session_id"] for item in body["sessions"]] == [
            "260101_100003",
            "260101_100002",
        ]

    def test_get_session_category_tree(self, server_with_env):
        import json as _json
        from runtime import category_tree_builder as builder

        chats_dir = server_with_env._context_manager._chats_dir
        os.makedirs(chats_dir, exist_ok=True)
        # 当前版本的森林原样返回（版本不符的旧森林会被升级成 starter 森林）。
        expected = {"version": builder.TREE_VERSION, "experimental": True,
                    "tree": [{"id": 1, "name": "Root", "children": []}]}
        with open(os.path.join(chats_dir, "tree.json"), "w", encoding="utf-8") as f:
            _json.dump(expected, f)

        status, body = _get(server_with_env, "/v1/sessions/tree")
        assert status == 200
        assert body == expected

    def test_get_session_category_tree_upgrades_a_stale_version(self, server_with_env):
        """旧版本的 tree.json 不再原样吐给前端，而是升级成当前版本的森林。"""
        import json as _json
        from runtime import category_tree_builder as builder

        chats_dir = server_with_env._context_manager._chats_dir
        os.makedirs(chats_dir, exist_ok=True)
        with open(os.path.join(chats_dir, "tree.json"), "w", encoding="utf-8") as f:
            _json.dump({"version": 1, "tree": [{"id": 1, "name": "Root",
                                                "children": []}]}, f)

        status, body = _get(server_with_env, "/v1/sessions/tree")

        assert status == 200
        assert body["version"] == builder.TREE_VERSION
        assert {node.get("type") for node in body["tree"]} >= {"category", "terminal"}

    def test_starter_forest_gives_a_terminal_entry_from_the_first_session(
        self, server_with_env,
    ):
        """会话还少时，第一次拉树就该带着“本地终端”/工作区入口。

        曾经 tree.json 只在会话数超过 ``MIN_SESSIONS`` 时才生成，于是新装环境的
        侧栏在终端/工作区模式下显示“暂无分类目录”，会话右键「打开终端」只剩
        “直接打开会话终端”这条退路——事实根本不需要聚类，也不该缺席。
        """
        from runtime import category_tree_builder as builder

        chats_dir = server_with_env._context_manager._chats_dir
        os.makedirs(chats_dir, exist_ok=True)
        sids = [f"260101_10000{i}" for i in range(2)]
        for sid in sids:
            os.makedirs(os.path.join(chats_dir, sid), exist_ok=True)
            with open(os.path.join(chats_dir, sid, "conversation.json"), "w",
                      encoding="utf-8") as f:
                json.dump({"meta": {"session_id": sid},
                           "messages": [{"role": "user", "content": "hello"}]}, f)
        with open(os.path.join(chats_dir, "index.json"), "w", encoding="utf-8") as f:
            json.dump({sid: {"session_id": sid, "title": sid} for sid in sids}, f)

        status, body = _get(server_with_env, "/v1/sessions/tree")

        assert status == 200
        assert not body.get("building"), "会话不足门槛时不该把入口也推到后台构建"
        kinds = {node.get("type") for node in body["tree"]}
        assert {"category", "workspace", "terminal", "history"} <= kinds
        terminal = next(node for node in body["tree"] if node.get("type") == "terminal")
        # 前端 locateTerminalEnvNode(tree, '') 找的就是这个本地环境节点。
        assert terminal.get("env_id") == ""
        assert body.get(builder.FACTS_ONLY_KEY) is True

    def test_terminal_layer_add_and_remove_api(self, server_with_env):
        """嵌套终端层 API：新增（含子层）、级联删除、tree.json 持久化。"""
        import json as _json

        from runtime import category_tree_builder as builder

        chats_dir = server_with_env._context_manager._chats_dir
        os.makedirs(chats_dir, exist_ok=True)
        tree_path = os.path.join(chats_dir, "tree.json")
        doc = {"version": builder.TREE_VERSION, "tree": [builder.build_terminal_root(
            [{"sid": "s1", "environment": "local"}], [{"id": "http://win:7988"}])]}
        with open(tree_path, "w", encoding="utf-8") as f:
            _json.dump(doc, f)

        status, body = _post(server_with_env, "/v1/sessions/tree/terminal/layer",
                             {"env_id": "http://win:7988", "command": "wsl"})
        assert status == 200
        node = body["node"]
        assert node["name"] == "WSL" and node["type"] == builder.TYPE_TERMINAL_LAYER

        status, body = _post(server_with_env, "/v1/sessions/tree/terminal/layer",
                             {"env_id": "http://win:7988", "command": "docker exec -it cc bash",
                              "parent_uid": node["uid"], "name": "cc容器"})
        assert status == 200
        child = body["node"]
        assert child["name"] == "cc容器"

        with open(tree_path, "r", encoding="utf-8") as f:
            persisted = _json.load(f)
        assert builder.terminal_layer_chain(
            persisted, "http://win:7988", child["uid"])[-1]["command"] == "docker exec -it cc bash"

        # 编辑进入指令：留空 name 沿用原名，tree.json 同步更新。
        status, body = _post(server_with_env, "/v1/sessions/tree/terminal/layer/update",
                             {"env_id": "http://win:7988", "uid": child["uid"],
                              "command": "docker exec -it cc2 bash"})
        assert status == 200
        assert body["node"]["command"] == "docker exec -it cc2 bash"
        assert body["node"]["name"] == "cc容器"
        with open(tree_path, "r", encoding="utf-8") as f:
            persisted = _json.load(f)
        assert builder.terminal_layer_chain(
            persisted, "http://win:7988", child["uid"])[-1]["command"] == "docker exec -it cc2 bash"
        status, _ = _post(server_with_env, "/v1/sessions/tree/terminal/layer/update",
                          {"env_id": "http://win:7988", "uid": "missing", "command": "x"})
        assert status == 404
        status, _ = _post(server_with_env, "/v1/sessions/tree/terminal/layer/update",
                          {"env_id": "http://win:7988", "uid": child["uid"], "command": ""})
        assert status == 400

        # 级联删除（WSL 层连同其下 cc容器 一并移除）
        status, _ = _post(server_with_env, "/v1/sessions/tree/terminal/layer/remove",
                          {"env_id": "http://win:7988", "uid": node["uid"]})
        assert status == 200
        with open(tree_path, "r", encoding="utf-8") as f:
            persisted = _json.load(f)
        assert builder.terminal_layer_chain(persisted, "http://win:7988", child["uid"]) == []

        status, _ = _post(server_with_env, "/v1/sessions/tree/terminal/layer",
                          {"env_id": "http://win:7988", "command": ""})
        assert status == 400
        status, _ = _post(server_with_env, "/v1/sessions/tree/terminal/layer",
                          {"env_id": "http://nope:1", "command": "wsl"})
        assert status == 400
        status, _ = _post(server_with_env, "/v1/sessions/tree/terminal/layer/remove",
                          {"env_id": "http://win:7988", "uid": "missing"})
        assert status == 404

    def test_terminal_layer_api_on_local_only_root(self, server_with_env):
        """只有本地环境（根"本地终端"、无环境子节点）时，env_id='' 的增删改可用。

        这是最常见的单机部署形态：侧边栏在终端模式里对这个根右键"新建子终端"，
        带的就是 env_id=''。若后端只认环境子节点，这里会 400，功能整体不可用。
        """
        import json as _json

        from runtime import category_tree_builder as builder

        chats_dir = server_with_env._context_manager._chats_dir
        os.makedirs(chats_dir, exist_ok=True)
        tree_path = os.path.join(chats_dir, "tree.json")
        doc = {"version": builder.TREE_VERSION, "tree": [builder.build_terminal_root(
            [{"sid": "s1", "environment": "local"}], [])]}
        with open(tree_path, "w", encoding="utf-8") as f:
            _json.dump(doc, f)

        status, body = _post(server_with_env, "/v1/sessions/tree/terminal/layer",
                             {"env_id": "", "command": "docker exec -it cc bash"})
        assert status == 200, body
        node = body["node"]
        with open(tree_path, "r", encoding="utf-8") as f:
            persisted = _json.load(f)
        root = next(r for r in persisted["tree"] if r.get("type") == "terminal")
        assert [c["uid"] for c in root["children"]] == [node["uid"]]

        status, body = _post(server_with_env, "/v1/sessions/tree/terminal/layer/update",
                             {"env_id": "", "uid": node["uid"], "command": "podman exec -it cc sh"})
        assert status == 200 and body["node"]["command"] == "podman exec -it cc sh"

        status, _ = _post(server_with_env, "/v1/sessions/tree/terminal/layer/remove",
                          {"env_id": "", "uid": node["uid"]})
        assert status == 200
        with open(tree_path, "r", encoding="utf-8") as f:
            persisted = _json.load(f)
        root = next(r for r in persisted["tree"] if r.get("type") == "terminal")
        assert root["children"] == []

        # 未知环境仍然 400（单环境根不会充当任意 env_id）。
        status, _ = _post(server_with_env, "/v1/sessions/tree/terminal/layer",
                          {"env_id": "http://nope:1", "command": "wsl"})
        assert status == 400

    def test_session_tree_triggers_background_build_when_missing(self, server_with_env, monkeypatch):
        """tree.json 缺失且会话数 > 5 时，GET /v1/sessions/tree 返回空树 + building 标记并触发后台构建。"""
        import json as _json

        import runtime.category_tree_builder as builder

        chats_dir = server_with_env._session_manager.chats_dir
        os.makedirs(chats_dir, exist_ok=True)
        for i in range(6):
            sid = f"260101_90000{i}"
            session_dir = os.path.join(chats_dir, sid)
            os.makedirs(session_dir, exist_ok=True)
            with open(os.path.join(session_dir, "conversation.json"), "w", encoding="utf-8") as f:
                _json.dump({"meta": {"session_id": sid}, "messages": []}, f)
            server_with_env._session_manager.on_session_created(sid)

        builder.reset_state_for_tests()
        monkeypatch.setattr(builder, "RETRY_COOLDOWN_SECONDS", 0.0)

        status, body = _get(server_with_env, "/v1/sessions/tree")
        assert status == 200
        assert body["tree"] == []
        assert body["building"] is True

        # 等待后台构建线程结束，避免测试进程退出时残留
        import time
        deadline = time.time() + 60
        while builder.build_state()["building"] and time.time() < deadline:
            time.sleep(0.1)
        assert not builder.build_state()["building"]

    def test_session_tree_no_build_when_too_few_sessions(self, server_with_env):
        """会话数 <= 5：不触发聚类构建，但事实根（终端/工作区/标签/历史）照样下发。

        曾经这里断言的是「响应保持空树原样」——那正是侧栏终端/工作区显示
        “暂无分类目录”、会话右键「打开终端」说“终端树里没有对应节点”的根因。
        聚类需要样本量，事实不需要。
        """
        import json as _json

        import runtime.category_tree_builder as builder

        chats_dir = server_with_env._session_manager.chats_dir
        os.makedirs(chats_dir, exist_ok=True)
        for i in range(4):
            sid = f"260101_91000{i}"
            session_dir = os.path.join(chats_dir, sid)
            os.makedirs(session_dir, exist_ok=True)
            with open(os.path.join(session_dir, "conversation.json"), "w", encoding="utf-8") as f:
                _json.dump({"meta": {"session_id": sid}, "messages": []}, f)
            server_with_env._session_manager.on_session_created(sid)

        builder.reset_state_for_tests()
        status, body = _get(server_with_env, "/v1/sessions/tree")
        assert status == 200
        # 不跑聚类：没有 LLM 命名的主题树，也不标记构建中
        assert not builder.build_state()["building"]
        assert body.get(builder.FACTS_ONLY_KEY) is True
        kinds = {node.get("type") for node in body["tree"]}
        assert {"category", "workspace", "terminal", "history", "labels"} == kinds
        # 主题根是空的（等会话够数再聚类），其余根是事实
        category = next(n for n in body["tree"] if n.get("type") == "category")
        assert category["children"] == []
        assert builder._read_tree_document(chats_dir) is not None, "starter 森林要落盘"

    def test_registered_environment_appears_in_the_terminal_tree(self, server_with_env):
        """注册远程执行环境后，终端根当场长出「本地」+该环境，不需要重新聚类。

        登记环境只写 remote_envs.json，以前不碰 tree.json：会话绑定的环境在终端
        树里没有节点，右键「打开终端」就只能报“该会话的执行环境在终端树中没有对应
        节点”，用户被赶到“直接打开会话终端”。
        """
        import json as _json

        chats_dir = server_with_env._session_manager.chats_dir
        os.makedirs(chats_dir, exist_ok=True)
        for i in range(2):
            sid = f"260101_92000{i}"
            session_dir = os.path.join(chats_dir, sid)
            os.makedirs(session_dir, exist_ok=True)
            with open(os.path.join(session_dir, "conversation.json"), "w",
                      encoding="utf-8") as f:
                _json.dump({"meta": {"session_id": sid}, "messages": []}, f)
            server_with_env._session_manager.on_session_created(sid)

        status, body = _get(server_with_env, "/v1/sessions/tree")
        terminal = next(n for n in body["tree"] if n.get("type") == "terminal")
        assert terminal.get("env_id") == ""          # 只有本地，根就是本地环境节点

        # remote_envs.json 写在 DATA_DIR（chat_data 的父目录），登记簿是终端环境的权威来源
        with open(os.path.join(os.path.dirname(os.path.abspath(chats_dir)),
                               "remote_envs.json"), "w", encoding="utf-8") as f:
            _json.dump({"envs": [{"id": "http://child:7988",
                                  "url": "http://child:7988"}]}, f)

        status, body = _get(server_with_env, "/v1/sessions/tree")
        assert status == 200
        terminal = next(n for n in body["tree"] if n.get("type") == "terminal")
        env_ids = [c.get("env_id") for c in terminal.get("children") or []
                   if isinstance(c, dict) and c.get("type") == "terminal"]
        assert env_ids == ["", "http://child:7988"], "终端树里现在有可定位的环境节点了"

    def test_session_tree_rebuilds_when_version_stale(self, server_with_env, monkeypatch):
        """磁盘上是 v1 单树且会话数 > 5：GET /v1/sessions/tree 后台重建为 v2 森林。"""
        import json as _json

        import runtime.category_tree_builder as builder

        chats_dir = server_with_env._session_manager.chats_dir
        os.makedirs(chats_dir, exist_ok=True)
        for i in range(6):
            sid = f"260101_92000{i}"
            session_dir = os.path.join(chats_dir, sid)
            os.makedirs(session_dir, exist_ok=True)
            with open(os.path.join(session_dir, "conversation.json"), "w", encoding="utf-8") as f:
                _json.dump({"meta": {"session_id": sid}, "messages": []}, f)
            server_with_env._session_manager.on_session_created(sid)
        with open(os.path.join(chats_dir, "tree.json"), "w", encoding="utf-8") as f:
            _json.dump({"version": 1, "tree": []}, f)

        builder.reset_state_for_tests()
        monkeypatch.setattr(builder, "RETRY_COOLDOWN_SECONDS", 0.0)

        status, body = _get(server_with_env, "/v1/sessions/tree")
        assert status == 200
        assert body["building"] is True

        import time
        deadline = time.time() + 60
        while builder.build_state()["building"] and time.time() < deadline:
            time.sleep(0.1)
        assert not builder.build_state()["building"]
        with open(os.path.join(chats_dir, "tree.json"), "r", encoding="utf-8") as f:
            rebuilt = _json.load(f)
        assert rebuilt["version"] == builder.TREE_VERSION
        assert [r["name"] for r in rebuilt["tree"]] == [
            "主题", "工作区", "标签", "本地终端", "会话历史",
        ]

    def test_search_sessions_respects_search_max_results_after_full_search(self, server_with_env, monkeypatch):
        """GET /v1/sessions/search 在全量搜索命中后再按 SEARCH_MAX_RESULTS 截断。"""
        import json as _json

        monkeypatch.setenv("SEARCH_MAX_RESULTS", "2")
        chats_dir = server_with_env._context_manager._chats_dir
        for i in range(5):
            sid = f"260101_00000{i}"
            session_dir = os.path.join(chats_dir, sid)
            os.makedirs(session_dir, exist_ok=True)
            with open(os.path.join(session_dir, "conversation.json"), "w", encoding="utf-8") as f:
                _json.dump({"meta": {}, "messages": [{"role": "user", "content": "needle"}]}, f)
            server_with_env._session_manager.on_session_created(sid)
            server_with_env._session_manager.update_index(sid)

        status, body = _get(server_with_env, "/v1/sessions/search?q=needle")

        assert status == 200
        assert len(body["sessions"]) == 2
        assert body["page"] == 1
        assert body["page_size"] == 2
        assert body["has_more"] is True
        first_page_ids = [s["session_id"] for s in body["sessions"]]

        status, body = _get(server_with_env, "/v1/sessions/search?q=needle&page=2&page_size=2")
        assert status == 200
        second_page_ids = [s["session_id"] for s in body["sessions"]]
        assert len(second_page_ids) == 2
        assert set(first_page_ids).isdisjoint(second_page_ids)


# ------------------------------------------------------------------
# POST /v1/sessions/{id}/generate-title (title set or generate)
# ------------------------------------------------------------------


class TestInferenceOwnershipAcrossShutdown:
    """A run belongs to this agentsvc process; index.json is what says so.

    Stopping the instance must end the runs it owns, and an instance that starts
    while the record still says "推理中" must conclude that its predecessor was
    killed -- and close those sessions instead of leaving them streaming.
    """

    def test_shutdown_force_stops_the_inferences_it_still_owns(
            self, server_with_env):
        from runtime import server_state
        sid = "260101_140001"
        server_with_env._session_manager.on_session_created(sid, "hi")
        cancel_event = threading.Event()
        server_state.begin_session_stream(sid, cancel_event)
        server_with_env._session_manager.set_session_inferring(sid, True)
        server_with_env._active_infers[sid] = cancel_event
        try:
            assert server_with_env._session_manager.inferring_sessions() == [sid]

            stopped = server_with_env.stop_inferences()

            assert stopped == [sid]
            assert cancel_event.is_set(), "the generation must be told to stop"
            assert server_state._session_statuses[sid] == "done_error_unread", \
                "an interrupted run is a failed one, not one that never finishes"
            assert server_with_env._session_manager.inferring_sessions() == [], \
                "a clean stop leaves no session looking as if it were still running"
        finally:
            server_with_env._active_infers.pop(sid, None)
            server_state._session_streams.pop(sid, None)
            with server_state._session_state_lock:
                server_state._session_statuses.pop(sid, None)
                server_state._unread_sessions.pop(sid, None)

    def test_sessions_left_inferring_by_an_unclean_stop_are_failed_once(
            self, runtime, tmp_path):
        """Restart into a chats dir whose index still claims running inferences."""
        from runtime import server_state
        from runtime.session_manager import SessionManager

        chats_dir = str(tmp_path / "chats")
        manager = SessionManager(chats_dir)
        for sid in ("260101_140002", "260101_140003"):
            session_dir = os.path.join(chats_dir, sid)
            os.makedirs(session_dir, exist_ok=True)
            with open(os.path.join(session_dir, "conversation.json"), "w",
                      encoding="utf-8") as f:
                json.dump({"meta": {"session_id": sid},
                           "messages": [{"role": "user", "content": "hi"}]}, f)
            manager.on_session_created(sid, "hi")
        manager.set_session_inferring("260101_140002", True)

        srv2 = RuntimeHTTPServer(runtime, chats_dir=chats_dir)
        srv2.start_background(host="127.0.0.1", port=0)
        try:
            assert srv2._interrupted_on_boot == ["260101_140002"]
            assert server_state._session_statuses["260101_140002"] == "done_error_unread"
            assert "260101_140002" in server_state._unread_sessions
            assert "260101_140003" not in server_state._session_statuses
            assert srv2._session_manager.inferring_sessions() == []
        finally:
            srv2.stop()

        # A second restart of the same data sees no residue: the conclusion was
        # drawn once, not re-decided every time the instance comes up.
        srv3 = RuntimeHTTPServer(runtime, chats_dir=chats_dir)
        srv3.start_background(host="127.0.0.1", port=0)
        try:
            assert srv3._interrupted_on_boot == []
        finally:
            srv3.stop()


class TestSessionTitle:
    """标题设定/生成的 HTTP 集成测试。"""

    def _create_session(self, srv, session_id):
        import json as _json
        sm = srv._session_manager
        session_dir = os.path.join(sm.chats_dir, session_id)
        os.makedirs(session_dir, exist_ok=True)
        with open(os.path.join(session_dir, "conversation.json"), "w", encoding="utf-8") as f:
            _json.dump({
                "meta": {"session_id": session_id},
                "messages": [{"role": "user", "content": "hi"}],
            }, f, ensure_ascii=False)
        sm.on_session_created(session_id, "hi")
        return sm

    def test_manual_title_sets_index_and_response(self, server_with_env):
        sm = self._create_session(server_with_env, "260101_110001")
        index = sm._read_index()
        index["260101_110001"]["title"] = "模型生成的标题"
        index["260101_110001"]["title_generated"] = "模型生成的标题"
        sm._write_index(index)

        status, body = _post(
            server_with_env,
            "/v1/sessions/260101_110001/generate-title",
            {"title": "  人工标题  "},
        )
        assert status == 200
        assert body["status"] == "success"
        assert body["title"] == "人工标题"
        assert body["title_given"] is True

        index = sm._read_index()
        assert index["260101_110001"]["title"] == "人工标题"
        assert index["260101_110001"]["title_given"] is True
        assert index["260101_110001"]["title_generated"] == "模型生成的标题"

    def test_blank_title_body_triggers_model_generation(self, server_with_env, runtime, monkeypatch):
        sm = self._create_session(server_with_env, "260101_110002")
        # 注册 summary 模型并指定环境变量，使真实的标题生成流程可跑通
        monkeypatch.setenv("SUMMARY_MODEL_ID", "summary")
        runtime._model_registry.register(ModelConfig(
            model_id="summary",
            api_base="http://localhost:11434",
            model_name="summary:latest",
            api_protocol="openai",
        ))

        def fake_infer(request):
            return InferenceResult(
                success=True,
                messages=[
                    Message(role="user", content=request.messages[0].content),
                    Message(role="assistant", content="新生成"),
                ],
            )

        sm._infer_fn = fake_infer
        status, body = _post(
            server_with_env,
            "/v1/sessions/260101_110002/generate-title",
            {"title": "   "},
        )
        assert status == 200
        assert body["title"] == "新生成"
        assert body["title_given"] is False

        index = sm._read_index()
        assert index["260101_110002"]["title"] == "新生成"
        assert index["260101_110002"]["title_generated"] == "新生成"
        assert index["260101_110002"]["title_given"] is False

    def test_generate_title_missing_session_404(self, server_with_env):
        status, body = _post(
            server_with_env,
            "/v1/sessions/260101_999999/generate-title",
            {"title": "x"},
        )
        assert status == 404


class TestSessionLabelsApi:
    """标签 API：POST labels 整组替换、generate-title 顺带带标签、
    GET/POST 标签聚合文档。"""

    def _create_session(self, server, sid):
        import json as _json
        sm = server._session_manager
        session_dir = os.path.join(sm._chats_dir, sid)
        os.makedirs(session_dir, exist_ok=True)
        with open(os.path.join(session_dir, "conversation.json"), "w", encoding="utf-8") as f:
            _json.dump({
                "meta": {"session_id": sid, "workspace": "/x/proj"},
                "messages": [{"role": "user", "content": "标签测试"}],
            }, f, ensure_ascii=False)
        sm.on_session_created(sid, "hi")
        return sm

    def test_post_labels_roundtrip_and_validation(self, server_with_env):
        sm = self._create_session(server_with_env, "260101_120001")
        status, body = _post(
            server_with_env,
            "/v1/sessions/260101_120001/labels",
            {"labels": [" tts ", "部署，tts", ""]},
        )
        assert status == 200 and body["status"] == "success"
        assert body["labels"] == ["tts", "部署"]  # 服务端兜底切分全角逗号并去重
        assert sm._read_index()["260101_120001"]["labels"] == ["tts", "部署"]

        status, _ = _post(server_with_env, "/v1/sessions/ghost/labels", {"labels": ["x"]})
        assert status == 404
        status, _ = _post(server_with_env, "/v1/sessions/260101_120001/labels", {})
        assert status == 400

    def test_generate_title_with_labels_orthogonal(self, server_with_env):
        sm = self._create_session(server_with_env, "260101_120002")
        # 标题与标签正交：人工标题 + labels 同时提交
        status, body = _post(
            server_with_env,
            "/v1/sessions/260101_120002/generate-title",
            {"title": "标题", "labels": ["a", "b，a"]},
        )
        assert status == 200
        assert body["title"] == "标题" and body["title_given"] is True
        assert body["labels"] == ["a", "b"]
        entry = sm._read_index()["260101_120002"]
        assert entry["labels"] == ["a", "b"] and entry["title_given"] is True

        # labels 非列表 → 400；标题为空走生成，即便生成失败（无概要模型 →
        # 500），标签也应已落盘——两半操作互不阻塞。
        status, _ = _post(
            server_with_env,
            "/v1/sessions/260101_120002/generate-title",
            {"title": "t", "labels": "a,b"},
        )
        assert status == 400
        status, _ = _post(
            server_with_env,
            "/v1/sessions/260101_120002/generate-title",
            {"title": "", "labels": ["c"]},
        )
        assert status in (200, 500)
        assert sm._read_index()["260101_120002"]["labels"] == ["c"]

    def test_label_doc_and_summarize_endpoints(self, server_with_env, tmp_path, monkeypatch):
        from runtime import label_store
        monkeypatch.setattr(label_store, "labels_dir", lambda: str(tmp_path / "labels"))
        sm = self._create_session(server_with_env, "260101_120003")
        _post(server_with_env, "/v1/sessions/260101_120003/labels", {"labels": ["聚合"]})

        # 未知标签 → 400
        status, _ = _post(server_with_env, "/v1/sessions/labels/summarize", {"label": "没有"})
        assert status == 400
        # 未生成时 GET 返回 doc=null
        status, body = _get(server_with_env, "/v1/sessions/labels?label=%E8%81%9A%E5%90%88")
        assert status == 200 and body["doc"] is None

        # 无概要模型时降级拼接，仍落盘并可读回
        from runtime import category_tree_builder
        monkeypatch.setattr(category_tree_builder, "make_summary_llm", lambda sm: None)
        status, body = _post(server_with_env, "/v1/sessions/labels/summarize", {"label": "聚合"})
        assert status == 200
        doc = body["doc"]
        assert doc["session_count"] == 1 and "标签测试" in doc["summary"]

        status, body = _get(server_with_env, "/v1/sessions/labels?label=%E8%81%9A%E5%90%88")
        assert status == 200 and body["doc"]["session_count"] == 1
