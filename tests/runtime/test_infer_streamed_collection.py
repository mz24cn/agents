"""The compression round streams, and its timeout is sized by its own prompt.

Context compression asks for a slice of the session as large as the model's whole
window, and it asked for that answer as a single JSON body.  Non-streaming, the
socket then says nothing for the entire generation, so ``MODEL_API_TIMEOUT`` --
read as it was, one flat number applied to every model call -- could not tell a
busy endpoint from a dead one: the audit trail in ``conversation.json`` recorded
compression sends expiring at 180s and replayed at the same price until
``MODEL_API_MAX_RETRIES`` ran out (23 of 542 recorded compressions cost
452--543s and produced no summary).

Two things changed, and both are pinned here:

  * the compression round asks for ``stream=True``, and ``Runtime.infer`` honours
    it -- the SSE pieces are collected and handed back as one ``InferenceResult``,
    tool calls, thinking trace and token stats intact.  The first token restarts
    the silence clock over and over, so the deadline only fires on a stream that
    really went quiet.
  * ``MODEL_API_TIMEOUT`` is now a *floor* (120s, down from 180s) and each
    request buys one more second per 1000 prompt tokens: 200k tokens of prefill
    gets ~320s, a 200-token request still gets 120s and not a second more.  The
    pointless wait shrinks in the same move that makes the honest one generous.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from runtime.context_manager import ContextManager, ConversationTurn
from runtime.models import InferenceRequest, Message, ModelConfig
from runtime.registry import ModelRegistry, ToolRegistry
from runtime.runtime import (
    Runtime,
    _MODEL_API_TIMEOUT_DEFAULT,
    _model_api_timeout_for,
    _read_stream_body,
)

# Scripted-model harness, shared with the persistence and pool tests.
from tests.runtime.test_incremental_persist_and_continue import (
    _make_resp,
    _openai_sse_text,
)


# ---------------------------------------------------------------------------
# The timeout: a floor that the request's own prefill lifts
# ---------------------------------------------------------------------------


def test_the_floor_is_120_seconds():
    """Down from 180: a dead endpoint should not cost three minutes a send."""
    assert _MODEL_API_TIMEOUT_DEFAULT == 120


def test_a_short_prompt_gets_the_floor_and_nothing_more():
    assert _model_api_timeout_for("m", [Message(role="user", content="hi")]) == _MODEL_API_TIMEOUT_DEFAULT


def test_a_big_prompt_buys_its_own_prefill():
    """200 000 tokens of prompt is ~200s of reading it, on top of the floor."""
    prompt = "x" * (200_000 * 4)
    got = _model_api_timeout_for("m", [Message(role="user", content=prompt)])
    assert 300 <= got <= 340, got


def test_an_estimate_handed_in_is_not_measured_twice():
    """The pre-send guard already walks the prompt every round; reuse its number."""
    assert _model_api_timeout_for(
        "m", [Message(role="user", content="short")], prompt_tokens=199_000
    ) == 319


def test_the_floor_is_the_env_value_when_one_is_set(monkeypatch):
    monkeypatch.setenv("MODEL_API_TIMEOUT", "10")
    assert _model_api_timeout_for("m", [Message(role="user", content="hi")]) == 10
    assert _model_api_timeout_for("m", [Message(role="user", content="hi")], prompt_tokens=5_000) == 15


def test_infer_dials_with_the_per_request_budget():
    """The scaled value must reach the transport, not just the helper."""
    runtime = _runtime()

    seen: list = []

    def model_urlopen(request, **kwargs):
        seen.append(kwargs.get("timeout"))
        return _make_resp(json.dumps({
            "choices": [{"message": {"role": "assistant", "content": "ok"}}],
        }).encode("utf-8"))

    with patch("urllib.request.urlopen", side_effect=model_urlopen):
        runtime.infer(InferenceRequest(model_id="m", messages=[Message(role="user", content="hi")]))
        runtime.infer(InferenceRequest(
            model_id="m", messages=[Message(role="user", content="y" * (150_000 * 4))],
        ))

    assert seen[0] == _MODEL_API_TIMEOUT_DEFAULT, seen
    assert seen[1] >= 260, seen


# ---------------------------------------------------------------------------
# infer() honours InferenceRequest.stream
# ---------------------------------------------------------------------------


def _runtime() -> Runtime:
    registry = ModelRegistry()
    registry.register(ModelConfig(
        model_id="m",
        api_base="http://model.test/v1",
        model_name="m",
        api_protocol="openai",
        max_context=196_608,
    ))
    return Runtime(model_registry=registry, tool_registry=ToolRegistry())


def _sse(*events) -> bytes:
    return "".join(f"data: {json.dumps(e)}\n\n" for e in events).encode("utf-8")


def _chunk(**choice) -> dict:
    return {"choices": [choice]}


def test_a_streamed_round_is_asked_for_and_collected():
    """``stream=True`` goes out on the wire; one InferenceResult comes back."""
    runtime = _runtime()
    seen: list = []

    def model_urlopen(request, **kwargs):
        seen.append(json.loads(request.data.decode("utf-8")))
        return _make_resp(_openai_sse_text("摘要正文"))

    with patch("urllib.request.urlopen", side_effect=model_urlopen):
        result = runtime.infer(InferenceRequest(
            model_id="m", messages=[Message(role="user", content="summarise")], stream=True,
        ))

    assert result.success, result.error
    assert result.messages[-1].content == "摘要正文"
    assert result.messages[-1].role == "assistant"
    assert len(seen) == 1 and seen[0]["stream"] is True


def test_a_round_that_did_not_ask_stays_a_single_json_body():
    runtime = _runtime()
    seen: list = []

    def model_urlopen(request, **kwargs):
        seen.append(json.loads(request.data.decode("utf-8")))
        return _make_resp(json.dumps({
            "choices": [{"message": {"role": "assistant", "content": "blob"}}],
        }).encode("utf-8"))

    with patch("urllib.request.urlopen", side_effect=model_urlopen):
        result = runtime.infer(InferenceRequest(
            model_id="m", messages=[Message(role="user", content="hi")],
        ))

    assert result.success, result.error
    assert result.messages[-1].content == "blob"
    assert seen and seen[0].get("stream") is not True


def test_tool_calls_split_across_chunks_still_reassemble():
    """Every infer() caller -- compression above all -- reads tool calls."""
    runtime = _runtime()
    calls = [
        _sse(
            _chunk(delta={"role": "assistant", "tool_calls": [{
                "index": 0, "id": "call_1", "type": "function",
                "function": {"name": "noop", "arguments": '{"del'}}]}),
            _chunk(delta={"tool_calls": [{
                "index": 0, "function": {"arguments": 'ta": "hello"}'}}]}),
            _chunk(delta={}, finish_reason="tool_calls"),
        ),
        _sse(_chunk(delta={"role": "assistant", "content": "done"},
                    finish_reason="stop")),
    ]

    def model_urlopen(request, **kwargs):
        return _make_resp(calls.pop(0) if calls else _sse(
            _chunk(delta={"content": "?"}, finish_reason="stop")))

    with patch("urllib.request.urlopen", side_effect=model_urlopen):
        result = runtime.infer(InferenceRequest(
            model_id="m", messages=[Message(role="user", content="go")], stream=True,
        ))

    assert result.success, result.error
    assistant = next(
        m for m in result.messages
        if getattr(m, "role", "") == "assistant" and getattr(m, "tool_calls", None)
    )
    # Normalised by the adapter, whichever wire shape it came in on.
    call = assistant.tool_calls[0]
    assert call["id"] == "call_1"
    assert call["name"] == "noop"
    assert json.loads(call["arguments"]) == {"delta": "hello"}
    assert calls == []  # the loop ran a second round and finished


def test_thinking_and_token_stats_survive_the_reassembly():
    runtime = _runtime()

    def model_urlopen(request, **kwargs):
        return _make_resp(_sse(
            _chunk(delta={"reasoning_content": "想 "}),
            _chunk(delta={"reasoning_content": "清楚"}),
            _chunk(delta={"role": "assistant", "content": "答案"}),
            _chunk(),
            {"choices": [], "usage": {
                "prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18}},
            {"choices": []},
        ))

    with patch("urllib.request.urlopen", side_effect=model_urlopen):
        result = runtime.infer(InferenceRequest(
            model_id="m", messages=[Message(role="user", content="hi")], stream=True,
        ))

    assert result.success, result.error
    answer = result.messages[-1]
    assert answer.content == "答案"
    assert answer.thinking == "想 清楚"
    # Collected, but still accounted for: this is what the compression audit
    # shows the model actually read and wrote.
    assert result.stat.prompt_tokens == 11
    assert result.stat.completion_tokens == 7


def test_read_stream_body_joins_the_pieces():
    class _Resp:
        def __iter__(self):
            return iter([b"a", b"b\n", b"c"])

    assert _read_stream_body(_Resp()) == b"ab\nc"


# ---------------------------------------------------------------------------
# The caller this was all for
# ---------------------------------------------------------------------------


def _cm(tmp_path, infer_fn) -> ContextManager:
    return ContextManager(
        infer_fn=infer_fn,
        chats_dir=str(tmp_path),
        recent_turns_k=2,
        summary_model_id="summary",
        max_tokens_in_context=1000,
    )


def test_the_compression_round_streams_its_own_request(tmp_path):
    """The window-sized round is the one that cannot afford a silent socket."""
    asked: list = []

    def infer_fn(request):
        asked.append(request)
        return SimpleNamespace(
            success=True,
            messages=[Message(
                role="assistant",
                content="<summary>\n摘要\n</summary>\n<memory>\n[]\n</memory>",
            )],
        )

    cm = _cm(tmp_path, infer_fn)
    sid = cm.create_session()
    turns = [
        ConversationTurn(role="user", content="一" * 4000,
                         timestamp="2026-01-01T00:00:00"),
        ConversationTurn(role="assistant", content="二" * 4000,
                         timestamp="2026-01-01T00:00:01"),
    ]
    cm.compress_context(sid, turns, last_total_tokens=2000)

    assert len(asked) == 1
    assert asked[0].stream is True


def test_a_failed_compression_round_leaves_the_summary_alone(tmp_path):
    """Streaming must not turn a failed round into model output.

    On failure the runtime hands back the INPUT messages, whose last entry is the
    compression prompt itself -- complete with the <summary>/<memory> format
    example.  Parsing that as output is how template placeholders once got
    written into summary.md.
    """
    def infer_fn(request):
        return SimpleNamespace(
            success=False,
            error="Model API request timed out after 320s",
            messages=list(request.messages),
        )

    cm = _cm(tmp_path, infer_fn)
    sid = cm.create_session()
    turns = [
        ConversationTurn(role="user", content="一" * 4000,
                         timestamp="2026-01-01T00:00:00"),
        ConversationTurn(role="assistant", content="二" * 4000,
                         timestamp="2026-01-01T00:00:01"),
    ]
    cm.compress_context(sid, turns, last_total_tokens=2000)

    summary, _meta = cm.get_summary(sid)
    assert summary == ""


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
