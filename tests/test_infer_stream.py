"""Tests for Runtime.infer_stream() streaming inference method.

Verifies that infer_stream() correctly yields Message objects incrementally
for both OpenAI SSE and Ollama newline-delimited JSON streaming protocols.
"""

import datetime
import io
import json
import logging
from unittest.mock import patch, MagicMock

from runtime.models import (
    InferenceRequest,
    Message,
    ModelConfig,
    ToolConfig,
)
from runtime.registry import ModelRegistry, ToolRegistry
from runtime.runtime import Runtime


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_model_registry(protocol: str = "openai") -> ModelRegistry:
    """Create a ModelRegistry with a test model using the given protocol."""
    registry = ModelRegistry()
    registry.register(
        ModelConfig(
            model_id="test-model",
            api_base="http://localhost:9999",
            model_name="test",
            api_protocol=protocol,
        )
    )
    return registry


def _make_openai_sse_response(
    chunks: list[str], *, field: str = "content",
) -> io.BytesIO:
    """Build a fake OpenAI SSE response from content or thinking strings.

    Each string becomes a separate SSE data line with a delta chunk. A final
    ``data: [DONE]`` line is appended. ``field`` may be ``content`` or an
    OpenAI-compatible reasoning field such as ``reasoning_content``.
    """
    lines = []
    for content in chunks:
        chunk_json = json.dumps(
            {
                "choices": [
                    {
                        "delta": {"role": "assistant", field: content},
                    }
                ]
            }
        )
        lines.append(f"data: {chunk_json}\n\n")
    lines.append("data: [DONE]\n\n")
    return io.BytesIO("".join(lines).encode("utf-8"))


def _make_ollama_stream_response(chunks: list[str]) -> io.BytesIO:
    """Build a fake Ollama newline-delimited JSON stream from content strings.

    Each string becomes a separate JSON line. The last line has done=true.
    """
    lines = []
    for i, content in enumerate(chunks):
        is_last = i == len(chunks) - 1
        obj = {
            "model": "test",
            "message": {"role": "assistant", "content": content},
            "done": is_last,
        }
        lines.append(json.dumps(obj) + "\n")
    return io.BytesIO("".join(lines).encode("utf-8"))


def _mock_urlopen_with_stream(stream: io.BytesIO):
    """Create a mock urlopen that returns the given stream."""

    def mock_urlopen(request, **kwargs):
        mock_resp = MagicMock()
        mock_resp.__iter__ = lambda self: iter(stream.readlines())
        mock_resp.read = stream.read
        mock_resp.close = MagicMock()
        mock_resp.__enter__ = lambda s: s
        mock_resp.__exit__ = MagicMock(return_value=False)
        return mock_resp

    return mock_urlopen


# ---------------------------------------------------------------------------
# Tests: OpenAI streaming
# ---------------------------------------------------------------------------


def test_infer_stream_openai_yields_messages() -> None:
    """infer_stream with OpenAI protocol yields one Message per SSE delta chunk."""
    model_registry = _make_model_registry("openai")
    tool_registry = ToolRegistry()
    runtime = Runtime(model_registry=model_registry, tool_registry=tool_registry)

    chunks = ["Hello", " world", "!"]
    stream = _make_openai_sse_response(chunks)

    request = InferenceRequest(
        model_id="test-model",
        text="hi",
        stream=True,
    )

    with patch(
        "urllib.request.urlopen",
        side_effect=_mock_urlopen_with_stream(stream),
    ):
        messages = list(runtime.infer_stream(request))

    assert len(messages) == 4
    # First 3 are content chunks
    for msg, expected_content in zip(messages[:3], chunks):
        assert isinstance(msg, Message)
        assert msg.role == "assistant"
        assert msg.content == expected_content
    # 4th is the usage stat message
    assert messages[3].role == "usage"
    # Every inference round records both request and first-output wall times.
    stat = json.loads(messages[3].content)
    assert "request_started_at" in stat
    assert "first_token_timestamp" in stat
    request_started = datetime.datetime.fromisoformat(stat["request_started_at"])
    first_token = datetime.datetime.fromisoformat(stat["first_token_timestamp"])
    assert abs((first_token - request_started).total_seconds() * 1000 - stat["ttft_ms"]) < 0.2


def test_infer_stream_openai_empty_stream_is_error() -> None:
    """A 200/[DONE] response without model output is not a successful turn."""
    model_registry = _make_model_registry("openai")
    tool_registry = ToolRegistry()
    runtime = Runtime(model_registry=model_registry, tool_registry=tool_registry)

    # Only [DONE] marker, no content/thinking/tool-call chunks.
    stream = io.BytesIO(b"data: [DONE]\n\n")
    request = InferenceRequest(model_id="test-model", text="hi", stream=True)

    with patch.dict("os.environ", {"MODEL_API_MAX_RETRIES": "0"}), patch(
        "urllib.request.urlopen",
        side_effect=_mock_urlopen_with_stream(stream),
    ):
        messages = list(runtime.infer_stream(request))

    assert len(messages) == 1
    assert messages[0].role == "assistant"
    # The count is part of the message: with retries switched off this is the
    # single send, and the operator can see no backoff was attempted.
    assert messages[0].content == (
        "Error: model API returned an empty response (1 attempt, not retried)."
    )


def test_infer_stream_retries_empty_response_before_output() -> None:
    """A prematurely closed 200 stream is retried like other pre-output failures."""
    runtime = Runtime(
        model_registry=_make_model_registry("openai"),
        tool_registry=ToolRegistry(),
    )
    calls = 0

    def mock_urlopen(request, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            return _mock_urlopen_with_stream(
                io.BytesIO(b"data: [DONE]\n\n")
            )(request, **kwargs)
        return _mock_urlopen_with_stream(
            _make_openai_sse_response(["recovered"])
        )(request, **kwargs)

    request = InferenceRequest(model_id="test-model", text="hi", stream=True)
    with patch.dict("os.environ", {
        "MODEL_API_MAX_RETRIES": "2", "MODEL_API_RETRY_DELAY": "0",
    }), patch("urllib.request.urlopen", side_effect=mock_urlopen):
        messages = list(runtime.infer_stream(request))

    assert calls == 2
    assert [m.content for m in messages if m.role == "assistant"] == ["recovered"]


# ---------------------------------------------------------------------------
# Tests: Ollama streaming
# ---------------------------------------------------------------------------


def test_infer_stream_ollama_yields_messages() -> None:
    """infer_stream with Ollama protocol yields one Message per JSON line."""
    model_registry = _make_model_registry("ollama")
    tool_registry = ToolRegistry()
    runtime = Runtime(model_registry=model_registry, tool_registry=tool_registry)

    chunks = ["Hello", " world", "!"]
    stream = _make_ollama_stream_response(chunks)

    request = InferenceRequest(
        model_id="test-model",
        text="hi",
        stream=True,
    )

    with patch(
        "urllib.request.urlopen",
        side_effect=_mock_urlopen_with_stream(stream),
    ):
        messages = list(runtime.infer_stream(request))

    assert len(messages) == 4
    # First 3 are content chunks
    for msg, expected_content in zip(messages[:3], chunks):
        assert isinstance(msg, Message)
        assert msg.role == "assistant"
        assert msg.content == expected_content
    # 4th is the usage stat message
    assert messages[3].role == "usage"
    stat = json.loads(messages[3].content)
    assert "first_token_timestamp" in stat


# ---------------------------------------------------------------------------
# Tests: Error handling
# ---------------------------------------------------------------------------


def test_infer_stream_model_not_found() -> None:
    """infer_stream yields an error Message when model_id is not in registry."""
    model_registry = ModelRegistry()
    tool_registry = ToolRegistry()
    runtime = Runtime(model_registry=model_registry, tool_registry=tool_registry)

    request = InferenceRequest(model_id="nonexistent", text="hi", stream=True)
    messages = list(runtime.infer_stream(request))

    assert len(messages) == 1
    assert "not found" in messages[0].content.lower()


def test_infer_stream_http_error() -> None:
    """infer_stream yields an error Message on HTTP errors."""
    import urllib.error

    model_registry = _make_model_registry("openai")
    tool_registry = ToolRegistry()
    runtime = Runtime(model_registry=model_registry, tool_registry=tool_registry)

    def mock_urlopen(request, **kwargs):
        raise urllib.error.HTTPError(
            url="http://localhost:9999/v1/chat/completions",
            code=500,
            msg="Internal Server Error",
            hdrs={},
            fp=io.BytesIO(b"server error"),
        )

    request = InferenceRequest(model_id="test-model", text="hi", stream=True)

    # Retry delay is zeroed so the (intentional) retry backoff does not add
    # seconds to the test; the sibling connection-error test does the same.
    with patch.dict("os.environ", {"MODEL_API_RETRY_DELAY": "0"}), \
         patch("urllib.request.urlopen", side_effect=mock_urlopen):
        messages = list(runtime.infer_stream(request))

    assert len(messages) == 1
    assert "500" in messages[0].content


def test_infer_stream_connection_error() -> None:
    """infer_stream yields an error Message on connection errors."""
    import urllib.error

    model_registry = _make_model_registry("openai")
    tool_registry = ToolRegistry()
    runtime = Runtime(model_registry=model_registry, tool_registry=tool_registry)

    def mock_urlopen(request, **kwargs):
        raise urllib.error.URLError("Connection refused")

    request = InferenceRequest(model_id="test-model", text="hi", stream=True)

    with patch.dict("os.environ", {"MODEL_API_RETRY_DELAY": "0"}), \
         patch("urllib.request.urlopen", side_effect=mock_urlopen):
        messages = list(runtime.infer_stream(request))

    assert len(messages) == 1
    assert "connection refused" in messages[0].content.lower()


def test_model_infer_timeout_defaults_disabled(monkeypatch) -> None:
    """MODEL_INFER_TIMEOUT defaults to 0, which disables the per-round guard."""
    from runtime.runtime import _get_model_infer_timeout

    monkeypatch.delenv("MODEL_INFER_TIMEOUT", raising=False)
    assert _get_model_infer_timeout() is None


def test_model_infer_timeout_parses_seconds(monkeypatch) -> None:
    """MODEL_INFER_TIMEOUT accepts fractional seconds."""
    from runtime.runtime import _get_model_infer_timeout

    monkeypatch.setenv("MODEL_INFER_TIMEOUT", "15.5")
    assert _get_model_infer_timeout() == 15.5


def test_model_infer_timeout_zero_and_invalid_disable(monkeypatch) -> None:
    """Zero and invalid MODEL_INFER_TIMEOUT values disable the guard."""
    from runtime.runtime import _get_model_infer_timeout

    monkeypatch.setenv("MODEL_INFER_TIMEOUT", "0")
    assert _get_model_infer_timeout() is None

    monkeypatch.setenv("MODEL_INFER_TIMEOUT", "not-a-number")
    assert _get_model_infer_timeout() is None


def test_find_repetitive_output_tail_requires_three_occurrences() -> None:
    """Loop detection needs two earlier matches of the final 100 chars."""
    from runtime.runtime import _find_repetitive_output_tail

    # Only two occurrences total: the live tail plus one previous block.
    block = "A" * 100
    assert _find_repetitive_output_tail(block * 2) is None

    # Three occurrences total: the second-last match starts at index 0.
    repeated = _find_repetitive_output_tail(block * 3)
    assert repeated == block * 3

    # Different text should not be classified as a loop.
    assert _find_repetitive_output_tail(("A" * 99) + "B" + ("C" * 100)) is None


def test_infer_stream_model_infer_timeout_aborts_round(caplog) -> None:
    """A continuous stream longer than MODEL_INFER_TIMEOUT logs diagnostics."""
    model_registry = _make_model_registry("openai")
    tool_registry = ToolRegistry()
    runtime = Runtime(model_registry=model_registry, tool_registry=tool_registry)

    stream = _make_openai_sse_response(["Hello"])
    request = InferenceRequest(model_id="test-model", text="hi", stream=True)

    # monotonic is used for: overall_start, round_start, the round guard, and
    # finally the stream-end measurement after abort.
    with caplog.at_level(logging.INFO, logger="runtime.runtime"), patch.dict(
        "os.environ", {
            "MODEL_INFER_TIMEOUT": "10",
            "MODEL_API_MAX_RETRIES": "0",
        },
    ), patch(
        "runtime.runtime.time.monotonic",
        side_effect=[0.0, 1.0, 20.0, 30.0],
    ), patch(
        "urllib.request.urlopen",
        side_effect=_mock_urlopen_with_stream(stream),
    ):
        messages = list(runtime.infer_stream(request))

    assert len(messages) == 1
    assert messages[0].role == "assistant"
    assert "model inference timed out" in messages[0].content
    assert "limit: 10.0s" in messages[0].content
    # The round died on its wall-clock bound, so it was never replayed -- and the
    # message says that instead of leaving it to be inferred.
    assert "(1 attempt, not retried)" in messages[0].content
    timeout_logs = [
        record.message for record in caplog.records
        if "infer_stream inference timeout" in record.message
    ]
    assert len(timeout_logs) == 1
    assert "first_output=19.000s" in timeout_logs[0]
    assert "last_output=19.000s" in timeout_logs[0]
    assert "last_output_gap=0.000s" in timeout_logs[0]
    assert "chunks=1" in timeout_logs[0]
    assert "content_chars=5" in timeout_logs[0]
    assert "thinking_chars=0" in timeout_logs[0]
    assert "recent_10s_chars=5" in timeout_logs[0]
    assert "repetitive_content=False" in timeout_logs[0]
    assert "repetitive_thinking=False" in timeout_logs[0]
    tail_logs = [
        record.message for record in caplog.records
        if "infer_stream timeout output tail" in record.message
    ]
    assert len(tail_logs) == 2
    assert any(
        "channel=content" in message and "last_500_chars='Hello'" in message
        for message in tail_logs
    )
    assert any(
        "channel=thinking" in message and "last_500_chars=''" in message
        for message in tail_logs
    )


def test_infer_stream_does_not_scan_repetition_before_timeout(caplog) -> None:
    """Normal streaming does not run or log repetitive-output inspection."""
    runtime = Runtime(
        model_registry=_make_model_registry("openai"),
        tool_registry=ToolRegistry(),
    )
    content = ("A" * 100) * 3
    stream = _make_openai_sse_response([content])
    request = InferenceRequest(model_id="test-model", text="hi", stream=True)

    with caplog.at_level(logging.INFO, logger="runtime.runtime"), \
         patch("urllib.request.urlopen", side_effect=_mock_urlopen_with_stream(stream)):
        messages = list(runtime.infer_stream(request))

    assert [m.content for m in messages if m.role == "assistant"] == [content]
    assert not any(
        "repetitive output detected" in record.message
        or "timeout output tail" in record.message
        for record in caplog.records
    )


def test_infer_stream_timeout_inspects_content_and_thinking(caplog) -> None:
    """Timeout scans both channels and logs tails for non-repetitive output."""
    runtime = Runtime(
        model_registry=_make_model_registry("openai"),
        tool_registry=ToolRegistry(),
    )
    repeated_thinking = ("think-step-" * 10) * 3
    content = "".join(chr(0x4E00 + index) for index in range(600))
    lines = []
    for field, value in (
        ("reasoning_content", repeated_thinking),
        ("content", content),
    ):
        chunk = {"choices": [{"delta": {"role": "assistant", field: value}}]}
        lines.append(f"data: {json.dumps(chunk)}\n\n")
    lines.append("data: [DONE]\n\n")
    stream = io.BytesIO("".join(lines).encode("utf-8"))
    request = InferenceRequest(model_id="test-model", text="hi", stream=True)

    with caplog.at_level(logging.INFO, logger="runtime.runtime"), patch.dict(
        "os.environ", {"MODEL_INFER_TIMEOUT": "10", "MODEL_API_MAX_RETRIES": "0"},
    ), patch(
        "runtime.runtime.time.monotonic",
        side_effect=[0.0, 1.0, 2.0, 20.0, 30.0],
    ), patch(
        "urllib.request.urlopen", side_effect=_mock_urlopen_with_stream(stream),
    ):
        messages = list(runtime.infer_stream(request))

    assert messages[0].thinking == repeated_thinking
    assert "model inference timed out" in messages[-1].content
    loop_logs = [
        record.message for record in caplog.records
        if "repetitive output detected" in record.message
    ]
    assert len(loop_logs) == 1
    assert "channel=thinking" in loop_logs[0]
    tail_logs = [
        record.message for record in caplog.records
        if "infer_stream timeout output tail" in record.message
    ]
    assert len(tail_logs) == 1
    assert "channel=content" in tail_logs[0]
    assert f"last_500_chars={content[-500:]!r}" in tail_logs[0]


def test_infer_stream_retries_502_before_output() -> None:
    """A transient gateway error is retried before any stream output."""
    import urllib.error

    runtime = Runtime(
        model_registry=_make_model_registry("openai"),
        tool_registry=ToolRegistry(),
    )
    success_stream = _make_openai_sse_response(["recovered"])
    calls = 0

    def mock_urlopen(request, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise urllib.error.HTTPError(
                url=request.full_url, code=502, msg="Bad Gateway",
                hdrs={}, fp=io.BytesIO(b"temporary gateway failure"),
            )
        return _mock_urlopen_with_stream(success_stream)(request, **kwargs)

    request = InferenceRequest(model_id="test-model", text="hi", stream=True)
    with patch.dict("os.environ", {
        "MODEL_API_MAX_RETRIES": "2", "MODEL_API_RETRY_DELAY": "0",
    }), patch("urllib.request.urlopen", side_effect=mock_urlopen):
        messages = list(runtime.infer_stream(request))

    assert calls == 2
    assert [m.content for m in messages if m.role == "assistant"] == ["recovered"]


def test_infer_stream_retries_read_timeout_before_first_output() -> None:
    """A connected stream that times out before its first item is reopened."""
    import socket

    runtime = Runtime(
        model_registry=_make_model_registry("openai"),
        tool_registry=ToolRegistry(),
    )
    calls = 0

    class TimeoutBeforeOutput:
        def __iter__(self):
            raise socket.timeout("timed out waiting for first token")

        def close(self):
            pass

    def mock_urlopen(request, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            return TimeoutBeforeOutput()
        return _mock_urlopen_with_stream(
            _make_openai_sse_response(["second connection"])
        )(request, **kwargs)

    request = InferenceRequest(model_id="test-model", text="hi", stream=True)
    with patch.dict("os.environ", {
        "MODEL_API_MAX_RETRIES": "2", "MODEL_API_RETRY_DELAY": "0",
    }), patch("urllib.request.urlopen", side_effect=mock_urlopen):
        messages = list(runtime.infer_stream(request))

    assert calls == 2
    assert [m.content for m in messages if m.role == "assistant"] == ["second connection"]


def test_infer_stream_retries_mid_stream_timeout_and_drops_partial() -> None:
    """A stream that stalls after partial output is replayed, not given up on.

    The aborted attempt's deltas are dropped: without the discard marker frame
    the re-roll would be appended to the truncated text it replaced.
    """
    import socket

    runtime = Runtime(
        model_registry=_make_model_registry("openai"),
        tool_registry=ToolRegistry(),
    )
    calls = 0
    first_chunk = json.dumps({"choices": [{"delta": {"content": "partial"}}]})

    class PartialThenTimeout:
        def __iter__(self):
            yield f"data: {first_chunk}\n\n".encode()
            raise socket.timeout("The read operation timed out")

        def close(self):
            pass

    def mock_urlopen(request, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            return PartialThenTimeout()
        return _mock_urlopen_with_stream(
            _make_openai_sse_response(["complete answer"])
        )(request, **kwargs)

    request = InferenceRequest(model_id="test-model", text="hi", stream=True)
    with patch.dict("os.environ", {
        "MODEL_API_MAX_RETRIES": "2", "MODEL_API_RETRY_DELAY": "0",
    }), patch("urllib.request.urlopen", side_effect=mock_urlopen):
        messages = list(runtime.infer_stream(request))

    assert calls == 2, "the stalled round is replayed once"
    markers = [m for m in messages if getattr(m, "discard_stream_output", False)]
    assert len(markers) == 1, messages
    # What the conversation (and the next model round) actually keeps: the
    # marker cuts the truncated attempt out of the assistant turn, so the
    # re-roll stands alone instead of continuing it.
    from runtime.server_state import _merge_single_agent_stream_messages
    turns, _stat = _merge_single_agent_stream_messages(messages)
    assert [t.content for t in turns] == ["complete answer"]


def test_infer_stream_mid_stream_timeout_reports_error_only_after_retries() -> None:
    """Every attempt stalling exhausts the backoff budget before the error."""
    import socket

    runtime = Runtime(
        model_registry=_make_model_registry("openai"),
        tool_registry=ToolRegistry(),
    )
    calls = 0
    first_chunk = json.dumps({"choices": [{"delta": {"content": "partial"}}]})

    class PartialThenTimeout:
        def __iter__(self):
            yield f"data: {first_chunk}\n\n".encode()
            raise socket.timeout("The read operation timed out")

        def close(self):
            pass

    def mock_urlopen(request, **kwargs):
        nonlocal calls
        calls += 1
        return PartialThenTimeout()

    request = InferenceRequest(model_id="test-model", text="hi", stream=True)
    with patch.dict("os.environ", {
        "MODEL_API_MAX_RETRIES": "2", "MODEL_API_RETRY_DELAY": "0",
    }), patch("urllib.request.urlopen", side_effect=mock_urlopen):
        messages = list(runtime.infer_stream(request))

    assert calls == 3, "one request plus MODEL_API_MAX_RETRIES replays"
    assert messages[0].content == "partial"
    assert "stream parse" in messages[-1].content.lower()
    assert "timed out" in messages[-1].content.lower()


def test_infer_stream_round_past_infer_timeout_is_not_replayed() -> None:
    """MODEL_INFER_TIMEOUT bounds the round, so its stall ends the round.

    Replaying a round that already outlived the operator's per-round wall-clock
    cap would exceed that cap; a stall inside the cap is replayed (above).
    """
    import socket
    import time as _time

    runtime = Runtime(
        model_registry=_make_model_registry("openai"),
        tool_registry=ToolRegistry(),
    )
    calls = 0
    first_chunk = json.dumps({"choices": [{"delta": {"content": "partial"}}]})

    class SlowThenTimeout:
        def __iter__(self):
            yield f"data: {first_chunk}\n\n".encode()
            _time.sleep(0.2)
            raise socket.timeout("The read operation timed out")

        def close(self):
            pass

    def mock_urlopen(request, **kwargs):
        nonlocal calls
        calls += 1
        return SlowThenTimeout()

    request = InferenceRequest(model_id="test-model", text="hi", stream=True)
    with patch.dict("os.environ", {
        "MODEL_INFER_TIMEOUT": "0.05",
        "MODEL_API_MAX_RETRIES": "2", "MODEL_API_RETRY_DELAY": "0",
    }), patch("urllib.request.urlopen", side_effect=mock_urlopen):
        messages = list(runtime.infer_stream(request))

    assert calls == 1, "the per-round cap replaces the retry budget"
    assert "model inference timed out" in messages[-1].content


def test_infer_stream_retries_peer_dropped_stream() -> None:
    """A stream cut off by the peer (IncompleteRead) is replayed too."""
    import http.client

    runtime = Runtime(
        model_registry=_make_model_registry("openai"),
        tool_registry=ToolRegistry(),
    )
    calls = 0
    first_chunk = json.dumps({"choices": [{"delta": {"content": "half"}}]})

    class PartialThenDropped:
        def __iter__(self):
            yield f"data: {first_chunk}\n\n".encode()
            raise http.client.IncompleteRead(b"partial body")

        def close(self):
            pass

    def mock_urlopen(request, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            return PartialThenDropped()
        return _mock_urlopen_with_stream(
            _make_openai_sse_response(["recovered"])
        )(request, **kwargs)

    request = InferenceRequest(model_id="test-model", text="hi", stream=True)
    with patch.dict("os.environ", {
        "MODEL_API_MAX_RETRIES": "2", "MODEL_API_RETRY_DELAY": "0",
    }), patch("urllib.request.urlopen", side_effect=mock_urlopen):
        messages = list(runtime.infer_stream(request))

    assert calls == 2
    from runtime.server_state import _merge_single_agent_stream_messages
    turns, _stat = _merge_single_agent_stream_messages(messages)
    assert [t.content for t in turns] == ["recovered"]


def test_infer_stream_returns_iterator() -> None:
    """infer_stream returns an Iterator (generator), not a list."""
    import types

    model_registry = _make_model_registry("openai")
    tool_registry = ToolRegistry()
    runtime = Runtime(model_registry=model_registry, tool_registry=tool_registry)

    chunks = ["Hello"]
    stream = _make_openai_sse_response(chunks)

    request = InferenceRequest(model_id="test-model", text="hi", stream=True)

    with patch(
        "urllib.request.urlopen",
        side_effect=_mock_urlopen_with_stream(stream),
    ):
        result = runtime.infer_stream(request)
        assert isinstance(result, types.GeneratorType)
        # Consume to avoid resource warnings
        list(result)


def test_infer_stream_unsupported_protocol() -> None:
    """infer_stream yields an error Message for unsupported api_protocol."""
    model_registry = ModelRegistry()
    model_registry.register(
        ModelConfig(
            model_id="test-model",
            api_base="http://localhost:9999",
            model_name="test",
            api_protocol="unsupported_proto",
        )
    )
    tool_registry = ToolRegistry()
    runtime = Runtime(model_registry=model_registry, tool_registry=tool_registry)

    request = InferenceRequest(model_id="test-model", text="hi", stream=True)
    messages = list(runtime.infer_stream(request))

    assert len(messages) == 1
    assert "unsupported" in messages[0].content.lower()


def _make_openai_tool_calls_sse(tool_name: str, tool_use_id: str) -> io.BytesIO:
    """Build a fake OpenAI SSE stream containing a single tool_call delta."""
    chunk_json = json.dumps({
        "choices": [{
            "delta": {
                "role": "assistant",
                "tool_calls": [{
                    "index": 0,
                    "id": tool_use_id,
                    "type": "function",
                    "function": {"name": tool_name, "arguments": "{}"},
                }],
            }
        }]
    })
    lines = [f"data: {chunk_json}\n\n", "data: [DONE]\n\n"]
    return io.BytesIO("".join(lines).encode("utf-8"))


def test_infer_stream_max_rounds_yields_assistant_note_not_fake_tool() -> None:
    """When max_tool_rounds is reached, infer_stream must yield a plain assistant
    note (with the tool_calls_dropped marker) instead of a fabricated tool reply.

    Regression test: the old code fabricated a role='tool' error message and
    yielded it BEFORE the usage/stat message, which made merge_stream_messages
    persist [tool, assistant] in the wrong order and 400 on the next request.
    """
    model_registry = _make_model_registry("openai")
    tool_registry = ToolRegistry()

    def dummy_tool() -> str:
        return "tool_result"

    tool_registry.register(
        ToolConfig(
            tool_id="dummy_tool",
            tool_type="function",
            name="dummy_tool",
            description="A dummy tool",
            parameters={"type": "object", "properties": {}, "required": []},
        ),
        callable_fn=dummy_tool,
    )
    runtime = Runtime(model_registry=model_registry, tool_registry=tool_registry)

    request = InferenceRequest(
        model_id="test-model",
        tool_ids=["dummy_tool"],
        text="hi",
        stream=True,
        max_tool_rounds=1,
    )

    call_count = [0]

    def mock_urlopen(request, **kwargs):
        call_count[0] += 1
        stream = _make_openai_tool_calls_sse("dummy_tool", f"call_{call_count[0]}")
        mock_resp = MagicMock()
        mock_resp.__iter__ = lambda self: iter(stream.readlines())
        mock_resp.read = stream.read
        mock_resp.close = MagicMock()
        mock_resp.__enter__ = lambda s: s
        mock_resp.__exit__ = MagicMock(return_value=False)
        return mock_resp

    with patch("urllib.request.urlopen", side_effect=mock_urlopen):
        collected = list(runtime.infer_stream(request))

    # Round 1 executed the tool (tool result), round 2 hit the limit.
    assert call_count[0] == 2

    # Each assistant inference round has its own complete timing record. The
    # client can use the first round's first_token_timestamp as the loop output
    # start, and the last round's completed_at as the loop completion time.
    usage_stats = [json.loads(m.content) for m in collected if m.role == "usage"]
    assistant_msgs = [m for m in collected if m.role == "assistant"]
    assert len(usage_stats) == 2
    assert assistant_msgs
    # Every real model round emits at least one assistant delta carrying the
    # request-send time. Synthetic notes (such as max-rounds text) may not.
    assistant_starts = {m.started_at for m in assistant_msgs if m.started_at}
    assert {stat["request_started_at"] for stat in usage_stats}.issubset(
        assistant_starts
    )
    assert all("request_started_at" in s for s in usage_stats)
    assert all("first_token_timestamp" in s for s in usage_stats)
    assert all("ttft_ms" in s for s in usage_stats)
    assert all("completed_at" in s for s in usage_stats)
    assert "overall_ms" not in usage_stats[0]
    assert "overall_ms" in usage_stats[1]
    for stat in usage_stats:
        request_started = datetime.datetime.fromisoformat(stat["request_started_at"])
        first_token = datetime.datetime.fromisoformat(stat["first_token_timestamp"])
        assert abs((first_token - request_started).total_seconds() * 1000 - stat["ttft_ms"]) < 0.2

    # Only one real tool-role message (the executed result) — no fabricated
    # "Error: maximum tool-call rounds" tool reply.
    tool_msgs = [m for m in collected if m.role == "tool"]
    assert len(tool_msgs) == 1
    assert tool_msgs[0].content == "tool_result"

    # The limit round ends with a plain assistant note carrying the marker.
    note_msgs = [m for m in collected if getattr(m, "tool_calls_dropped", False)]
    assert len(note_msgs) == 1
    assert "maximum tool-call rounds" in note_msgs[0].content
    assert note_msgs[0].role == "assistant"


def test_infer_stream_usage_frames_separate_round_from_generation():
    """A usage frame written before a round's tools run marks the round; the
    frame that ends the generation also marks the generation.

    Both kinds come from one builder now, so this pins what still differs and
    what must not:
      * the mid-loop frame carries no ``overall_ms`` (this round's tool time
        has not happened yet) and no timestamp on the message itself;
      * the frames that end the generation carry ``overall_ms`` and a message
        timestamp;
      * every other key is present at both sites — a field added to one copy
        must not silently miss the other.
    """
    model_registry = _make_model_registry("openai")
    tool_registry = ToolRegistry()
    runtime = Runtime(model_registry=model_registry, tool_registry=tool_registry)

    stream = _make_openai_sse_response(["done"])
    request = InferenceRequest(model_id="test-model", text="hi", stream=True)
    with patch("urllib.request.urlopen", side_effect=_mock_urlopen_with_stream(stream)):
        messages = list(runtime.infer_stream(request))

    one_round = [m for m in messages if m.role == "usage"]
    assert len(one_round) == 1
    assert one_round[0].timestamp is not None, "the frame that ends the turn is timestamped"
    assert "overall_ms" in json.loads(one_round[0].content)

    # max_tool_rounds=1 with a tool call emits both kinds: the mid-loop frame
    # of round 1, then the frame that ends the generation.
    tool_registry.register(
        ToolConfig(
            tool_id="dummy_tool",
            tool_type="function",
            name="dummy_tool",
            description="A dummy tool",
            parameters={"type": "object", "properties": {}, "required": []},
        ),
        callable_fn=lambda: "tool_result",
    )
    request = InferenceRequest(
        model_id="test-model",
        tool_ids=["dummy_tool"],
        text="hi",
        stream=True,
        max_tool_rounds=1,
    )
    call_count = [0]

    def mock_urlopen(request, **kwargs):
        call_count[0] += 1
        tool_stream = _make_openai_tool_calls_sse("dummy_tool", f"call_{call_count[0]}")
        mock_resp = MagicMock()
        mock_resp.__iter__ = lambda self: iter(tool_stream.readlines())
        mock_resp.read = tool_stream.read
        mock_resp.close = MagicMock()
        mock_resp.__enter__ = lambda s: s
        mock_resp.__exit__ = MagicMock(return_value=False)
        return mock_resp

    with patch("urllib.request.urlopen", side_effect=mock_urlopen):
        messages = list(runtime.infer_stream(request))

    usage = [m for m in messages if m.role == "usage"]
    assert len(usage) == 2
    mid_loop, last = usage
    assert mid_loop.timestamp is None, "the round frame is not a generation boundary"
    assert last.timestamp is not None

    mid_stat = json.loads(mid_loop.content)
    last_stat = json.loads(last.content)
    assert "overall_ms" not in mid_stat
    assert "overall_ms" in last_stat
    assert set(mid_stat) == set(last_stat) - {"overall_ms"}, (
        "both sites must report the same fields apart from overall_ms: "
        f"{sorted(set(mid_stat) ^ (set(last_stat) - {'overall_ms'}))}"
    )


# ---------------------------------------------------------------------------
# Tests: degenerate model rounds (no tool call, text is XML markup only)
# ---------------------------------------------------------------------------

# Exactly what the production incident recorded: the chat template emitted the
# tool call as text, the protocol layer had nothing to parse, and the session
# ended with markup as the assistant reply.
_LEAKED_TOOL_MARKUP = (
    "<tool_call>\n<function=exec_file_placeholder>\n</function>\n</tool_call>"
)


def _make_openai_delta_sse(deltas: list[dict]) -> io.BytesIO:
    """Build an OpenAI SSE body from raw ``delta`` dicts.

    Lets a single response mix reasoning, content and tool-call chunks, which
    is what a degenerate round looks like in the wild (thinking, then markup).
    """
    lines = [
        f"data: {json.dumps({'choices': [{'delta': delta}]})}\n\n"
        for delta in deltas
    ]
    lines.append("data: [DONE]\n\n")
    return io.BytesIO("".join(lines).encode("utf-8"))


def _runtime_for_stream() -> Runtime:
    return Runtime(
        model_registry=_make_model_registry("openai"),
        tool_registry=ToolRegistry(),
    )


def test_infer_stream_rolls_back_markup_only_round() -> None:
    """A round with no tool call whose text is markup only is re-rolled."""
    runtime = _runtime_for_stream()
    calls = 0

    def mock_urlopen(request, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            body = _make_openai_delta_sse([
                {"role": "assistant", "reasoning_content": "I should call the tool."},
                {"content": _LEAKED_TOOL_MARKUP},
            ])
        else:
            body = _make_openai_sse_response(["Now I have the answer."])
        return _mock_urlopen_with_stream(body)(request, **kwargs)

    request = InferenceRequest(model_id="test-model", text="hi", stream=True)
    with patch.dict("os.environ", {
        "MODEL_API_MAX_RETRIES": "2", "MODEL_API_RETRY_DELAY": "0",
    }), patch("urllib.request.urlopen", side_effect=mock_urlopen):
        messages = list(runtime.infer_stream(request))

    assert calls == 2, "the degenerate round must be re-requested"
    contents = [m.content for m in messages if m.role == "assistant" and m.content]
    assert contents == ["Now I have the answer."], (
        "the discarded attempt must contribute neither markup nor thinking"
    )
    assert all("<tool_call" not in (m.content or "") for m in messages)
    markers = [m for m in messages if getattr(m, "discard_stream_output", False)]
    assert len(markers) == 1
    assert markers[0].role == "assistant"
    # The discarded attempt is not reported as a model round.
    assert len([m for m in messages if m.role == "usage"]) == 1


def test_infer_stream_rolls_back_whitespace_and_thinking_only_rounds() -> None:
    """Empty/whitespace bodies (even with thinking) carry no answer either."""
    runtime = _runtime_for_stream()
    calls = 0

    def mock_urlopen(request, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            body = _make_openai_delta_sse([
                {"role": "assistant", "reasoning_content": "hmm"},
                {"content": "  \n\t \n"},
            ])
        elif calls == 2:
            body = _make_openai_delta_sse(
                [{"role": "assistant", "reasoning_content": "still thinking"}]
            )
        else:
            body = _make_openai_sse_response(["finally"])
        return _mock_urlopen_with_stream(body)(request, **kwargs)

    request = InferenceRequest(model_id="test-model", text="hi", stream=True)
    with patch.dict("os.environ", {
        "MODEL_API_MAX_RETRIES": "2", "MODEL_API_RETRY_DELAY": "0",
    }), patch("urllib.request.urlopen", side_effect=mock_urlopen):
        messages = list(runtime.infer_stream(request))

    assert calls == 3
    assert [
        m.content for m in messages if m.role == "assistant" and m.content
    ] == ["finally"]


def test_infer_stream_markup_only_round_honours_retry_budget() -> None:
    """The re-roll shares MODEL_API_MAX_RETRIES and never loops forever.

    When the budget is exhausted the attempt is kept as the reply (with a
    logged error) instead of turning the failure into a silent infinite retry.
    """
    runtime = _runtime_for_stream()
    calls = 0

    def mock_urlopen(request, **kwargs):
        nonlocal calls
        calls += 1
        body = _make_openai_delta_sse([
            {"role": "assistant", "reasoning_content": "thinking"},
            {"content": _LEAKED_TOOL_MARKUP},
        ])
        return _mock_urlopen_with_stream(body)(request, **kwargs)

    request = InferenceRequest(model_id="test-model", text="hi", stream=True)
    with patch.dict("os.environ", {
        "MODEL_API_MAX_RETRIES": "2", "MODEL_API_RETRY_DELAY": "0",
    }), patch("urllib.request.urlopen", side_effect=mock_urlopen):
        messages = list(runtime.infer_stream(request))

    assert calls == 3, "one request plus MODEL_API_MAX_RETRIES re-rolls"
    contents = [m.content for m in messages if m.role == "assistant" and m.content]
    assert contents == [_LEAKED_TOOL_MARKUP], (
        "output must not be lost once the retry budget is exhausted"
    )


def test_infer_stream_keeps_rounds_that_carry_an_answer() -> None:
    """Prose is streamed as usual, even when it quotes or trails markup."""
    runtime = _runtime_for_stream()
    prose = f"Let me run it: {_LEAKED_TOOL_MARKUP}"
    calls = 0

    def mock_urlopen(request, **kwargs):
        nonlocal calls
        calls += 1
        body = _make_openai_delta_sse([
            {"role": "assistant", "content": "Let me run it: "},
            {"content": _LEAKED_TOOL_MARKUP},
        ])
        return _mock_urlopen_with_stream(body)(request, **kwargs)

    request = InferenceRequest(model_id="test-model", text="hi", stream=True)
    with patch.dict("os.environ", {
        "MODEL_API_MAX_RETRIES": "2", "MODEL_API_RETRY_DELAY": "0",
    }), patch("urllib.request.urlopen", side_effect=mock_urlopen):
        messages = list(runtime.infer_stream(request))

    assert calls == 1, "an answer is never re-rolled"
    assert not [m for m in messages if getattr(m, "discard_stream_output", False)]
    assert "".join(
        m.content or "" for m in messages if m.role == "assistant"
    ) == prose


def test_infer_stream_released_prefix_is_not_duplicated() -> None:
    """A withheld prefix is released exactly once, merged into one frame."""
    runtime = _runtime_for_stream()
    calls = 0

    def mock_urlopen(request, **kwargs):
        nonlocal calls
        calls += 1
        # The first chunk looks like protocol noise and is withheld; the next
        # one proves it was prose, so the buffer is flushed as a single frame.
        body = _make_openai_delta_sse([
            {"role": "assistant", "content": "<"},
            {"content": "b>ok</b>"},
        ])
        return _mock_urlopen_with_stream(body)(request, **kwargs)

    request = InferenceRequest(model_id="test-model", text="hi", stream=True)
    with patch.dict("os.environ", {
        "MODEL_API_MAX_RETRIES": "2", "MODEL_API_RETRY_DELAY": "0",
    }), patch("urllib.request.urlopen", side_effect=mock_urlopen):
        messages = list(runtime.infer_stream(request))

    assert calls == 1
    streamed = [m.content for m in messages if m.role == "assistant" and m.content]
    assert streamed == ["<b>ok</b>"]


def test_degenerate_output_detection_rules() -> None:
    """Detection is total over markup, whitespace and truncation."""
    from runtime.runtime import _is_degenerate_output

    assert _is_degenerate_output(_LEAKED_TOOL_MARKUP) is True
    # Truncated by max_tokens / a stop sequence: no closing tag at all.
    assert _is_degenerate_output("<tool_call>\n<function=exec_file_") is True
    assert _is_degenerate_output("<tool_call>") is True
    assert _is_degenerate_output("<|im_start|>assistant\n<function=x>") is True
    assert _is_degenerate_output("") is True
    assert _is_degenerate_output("  \n\t ") is True
    # Real answers, including ones that merely quote protocol names.
    assert _is_degenerate_output("Sure, here you are.") is False
    assert _is_degenerate_output("The tag is: <tool_call>") is False
    assert _is_degenerate_output("<system>reminder</system>") is False


def test_degenerate_response_detection_for_non_streaming() -> None:
    """The non-streaming path checks the assembled assistant message."""
    from runtime.runtime import _is_degenerate_response

    assert _is_degenerate_response(
        [Message(role="assistant", content=_LEAKED_TOOL_MARKUP)]
    ) is True
    assert _is_degenerate_response(
        [Message(role="assistant", content=_LEAKED_TOOL_MARKUP,
                 tool_calls=[{"id": "c1", "name": "x", "arguments": {}}])]
    ) is False, "a real tool call makes the round usable"
    assert _is_degenerate_response(
        [Message(role="assistant", content="ok")]
    ) is False
    assert _is_degenerate_response(
        [Message(role="usage", content="{}")]
    ) is False, "no assistant message is left to the empty-response path"


def test_content_worth_streaming_rules() -> None:
    """Withholding is bounded: protocol-looking prefixes only, never prose."""
    from runtime.runtime import (
        _MAX_MARKUP_HOLD_CHARS,
        _content_worth_streaming,
    )

    assert _content_worth_streaming("") is False
    assert _content_worth_streaming("<") is False
    assert _content_worth_streaming("<too") is False
    assert _content_worth_streaming("<tool_call>") is False
    assert _content_worth_streaming(_LEAKED_TOOL_MARKUP) is False
    assert _content_worth_streaming("<invoke name=\"exec\"") is False
    assert _content_worth_streaming("H") is True
    assert _content_worth_streaming("The tool tag is <tool_call>") is True
    assert _content_worth_streaming(
        "<x>" * (_MAX_MARKUP_HOLD_CHARS // 3 + 1)
    ) is True, "content is never withheld without bound"


import io
import json


def test_infer_stream_output_cap_aborts_runaway_reasoning(monkeypatch) -> None:
    """MAX_INFER_OUTPUT_CHARS cuts a round that emits too much reasoning.

    A single round that streams megabytes of hidden thinking is replayed into
    every later request, until the endpoint rejects the whole conversation.  The
    cap bounds it at the source: generation is stopped, the unusable round is
    discarded and retried, and the runaway text never reaches the history.
    """
    from runtime.runtime import Runtime
    from runtime.models import InferenceRequest, ModelConfig
    from runtime.registry import ModelRegistry, ToolRegistry

    monkeypatch.setenv("MAX_INFER_OUTPUT_CHARS", "40")
    monkeypatch.setenv("MODEL_RETRY_BACKOFF", "0")

    registry = ModelRegistry()
    registry.register(ModelConfig(
        model_id="test-model", api_base="http://localhost:9999",
        model_name="test", api_protocol="openai",
    ))
    runtime = Runtime(model_registry=registry, tool_registry=ToolRegistry())

    runaway = ["思考" * 60] * 20          # far beyond the 40-character cap
    calls = {"n": 0}

    def fake_urlopen(request, **kwargs):
        calls["n"] += 1
        stream = _make_openai_sse_response(runaway, field="reasoning_content")
        from unittest.mock import MagicMock
        resp = MagicMock()
        resp.__iter__ = lambda self: iter(stream.readlines())
        resp.read = stream.read
        resp.close = MagicMock()
        resp.__enter__ = lambda s: s
        resp.__exit__ = MagicMock(return_value=False)
        return resp

    request = InferenceRequest(model_id="test-model", text="hi", stream=True)
    from unittest.mock import patch
    with patch("urllib.request.urlopen", side_effect=fake_urlopen):
        messages = list(runtime.infer_stream(request))

    # the round was retried up to the cap-retry budget, then surfaced as an error
    assert calls["n"] == 3, calls
    final = messages[-1]
    assert final.role == "assistant"
    assert "MAX_INFER_OUTPUT_CHARS" in final.content, final.content

    # nothing near the runaway volume was forwarded to the caller
    streamed = sum(len(m.thinking or "") for m in messages if m.role == "assistant")
    assert streamed <= 40 * 3, streamed
    # and no usage/success stat was emitted for an aborted round
    assert not [m for m in messages if m.role == "usage"], messages


def test_infer_stream_output_cap_disabled_streams_everything(monkeypatch) -> None:
    from runtime.runtime import Runtime
    from runtime.models import InferenceRequest, ModelConfig
    from runtime.registry import ModelRegistry, ToolRegistry

    monkeypatch.setenv("MAX_INFER_OUTPUT_CHARS", "0")

    registry = ModelRegistry()
    registry.register(ModelConfig(
        model_id="test-model", api_base="http://localhost:9999",
        model_name="test", api_protocol="openai",
    ))
    runtime = Runtime(model_registry=registry, tool_registry=ToolRegistry())

    chunks = ["思考" * 60] * 20
    # The round must also carry an answer: reasoning-only output is a
    # degenerate round (see test_degenerate_round_is_rerolled_with_discard_marker)
    # and gets re-rolled, which is not what this test exercises.  Both parts
    # must live in one SSE body -- parsing stops at the first ``[DONE]``.
    def _delta(field: str, text: str) -> str:
        payload = {"choices": [{"delta": {"role": "assistant", field: text}}]}
        return f"data: {json.dumps(payload)}\n\n"

    stream = io.BytesIO(
        "".join([_delta("reasoning_content", c) for c in chunks]
                + [_delta("content", "完成")]
                + ["data: [DONE]\n\n"]).encode("utf-8")
    )
    from unittest.mock import MagicMock, patch

    def fake_urlopen(request, **kwargs):
        resp = MagicMock()
        resp.__iter__ = lambda self: iter(stream.readlines())
        resp.read = stream.read
        resp.close = MagicMock()
        resp.__enter__ = lambda s: s
        resp.__exit__ = MagicMock(return_value=False)
        return resp

    request = InferenceRequest(model_id="test-model", text="hi", stream=True)
    with patch("urllib.request.urlopen", side_effect=fake_urlopen):
        messages = list(runtime.infer_stream(request))

    streamed = sum(len(m.thinking or "") for m in messages if m.role == "assistant")
    assert streamed == sum(len(c) for c in chunks)
    assert messages[-1].role == "usage"


# ---------------------------------------------------------------------------
# Tests: degenerate model round (chat-template markup / no answer) is re-rolled,
# and the discarded attempt must not leak into conversation history.
# ---------------------------------------------------------------------------


def test_is_degenerate_output_classifies_markup_and_prose() -> None:
    from runtime.runtime import _is_degenerate_output

    # empty / whitespace-only turns carry no answer
    assert _is_degenerate_output("")
    assert _is_degenerate_output("   \n\t")
    # leaked chat-template protocol
    assert _is_degenerate_output("<tool_call>do_it</tool_call>")
    assert _is_degenerate_output("<|im_start|>assistant<|im_end|>")
    assert _is_degenerate_output("<invoke name=\"read_file\">")
    # Known limitation, pinned so it stays visible: a template frame whose tags
    # are stripped leaves bare role words ("assistant"/"analysis"), which the
    # tag-stripping classifier cannot distinguish from prose.  Only rounds whose
    # *every* remaining character is markup are re-rolled -- deliberately
    # conservative, because re-rolling a real answer is worse than keeping one.
    assert not _is_degenerate_output("<|start|>assistant<|channel|>analysis<|message|>")
    # prose is an answer even when it mentions markup
    assert not _is_degenerate_output("The fix is in the loop guard.")
    assert not _is_degenerate_output("The tag <tool_call> leaked into content.")


def test_degenerate_round_is_rerolled_with_discard_marker(monkeypatch) -> None:
    """A markup-only round is retried and marked so its stream is dropped."""
    from runtime.runtime import Runtime
    from runtime.models import InferenceRequest, ModelConfig
    from runtime.registry import ModelRegistry, ToolRegistry
    from unittest.mock import MagicMock, patch

    monkeypatch.setenv("MODEL_API_MAX_RETRIES", "2")
    monkeypatch.setenv("MODEL_API_RETRY_DELAY", "0")

    registry = ModelRegistry()
    registry.register(ModelConfig(
        model_id="test-model", api_base="http://localhost:9999",
        model_name="test", api_protocol="openai",
    ))
    runtime = Runtime(model_registry=registry, tool_registry=ToolRegistry())

    streams = [
        _make_openai_sse_response(["<tool_call>", "read_file</tool_call>"]),
        _make_openai_sse_response(["修复已完成"]),
    ]

    def fake_urlopen(request, **kwargs):
        stream = streams.pop(0)
        resp = MagicMock()
        resp.__iter__ = lambda self: iter(stream.readlines())
        resp.read = stream.read
        resp.close = MagicMock()
        resp.__enter__ = lambda s: s
        resp.__exit__ = MagicMock(return_value=False)
        return resp

    request = InferenceRequest(model_id="test-model", text="hi", stream=True)
    with patch("urllib.request.urlopen", side_effect=fake_urlopen):
        messages = list(runtime.infer_stream(request))

    markers = [m for m in messages if getattr(m, "discard_stream_output", False)]
    assert len(markers) == 1, messages
    released = "".join(
        m.content or "" for m in messages
        if m.role == "assistant" and not getattr(m, "discard_stream_output", False)
    )
    assert "修复已完成" in released, released
    assert "<|" not in released and "tool_call" not in released, released
    assert not streams  # the re-roll actually re-issued the request


def test_discard_marker_drops_streamed_text_thinking_and_tool_calls() -> None:
    from runtime.models import Message
    from runtime.server_state import _merge_single_agent_stream_messages

    turns, _stat = _merge_single_agent_stream_messages([
        Message(role="assistant", content="<tool_call>read_file</tool_call>",
                thinking="被丢弃的思考"),
        Message(role="assistant", content="",
                tool_calls=[{"id": "t1", "name": "read_file", "arguments": {}}]),
        Message(role="assistant", content="", discard_stream_output=True),
        Message(role="assistant", content="真正的回答", thinking="保留的思考"),
        Message(role="usage", content=json.dumps({"completed_at": "2026-11-01T00:00:00"})),
    ])

    assert len(turns) == 1, turns
    assert turns[0].content == "真正的回答"
    assert turns[0].thinking == "保留的思考"
    assert turns[0].tool_calls is None


def test_discard_marker_alone_produces_no_turn() -> None:
    from runtime.models import Message
    from runtime.server_state import _merge_single_agent_stream_messages

    turns, _stat = _merge_single_agent_stream_messages([
        Message(role="assistant", content="half-streamed", thinking="x"),
        Message(role="assistant", content="", discard_stream_output=True),
    ])
    assert turns == [], turns
