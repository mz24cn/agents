"""R9 regression: delegate and talk_to drain a sub-agent stream identically.

Both tools start a nested agent conversation and then have to do the same
per-message bookkeeping over ``runtime.infer_stream``.  That logic now lives in
``_consume_sub_agent_stream``; the frame shape, the default ``agent_id``, and the
persistence-failure log stay at the call site.  These tests pin both halves:

* what the shared loop guarantees (round boundaries, re-rolled rounds being cut
  out of the result, usage-frame ``model_id`` rewriting, agent attribution,
  round-boundary persistence, a failing SSE writer not aborting the run, and
  exceptions NOT being swallowed),
* what each site must still emit itself (delegate's ``delegate`` delta frame and
  its content-less end frame; talk_to's ``talk_to`` delta frame with the target
  identity, and its per-target error result).
"""

from __future__ import annotations

import inspect
import json
import threading
import types

import pytest

from runtime.builtin_tools import _thread_local
from runtime.builtin_tools_agent import (
    _consume_sub_agent_stream,
    _make_delegate_fn,
    _make_talk_to_fn,
)
from runtime.common import clear_request_context, set_request_context
from runtime.models import Message


class _FakeRuntime:
    """Stands in for Runtime.infer_stream and records how it was hooked up."""

    def __init__(self, msgs=(), error=None):
        self.msgs = list(msgs)
        self.error = error
        self.hooks: dict = {}

    def infer_stream(self, request, cancel_event=None, on_round_complete=None,
                     on_context_overflow=None):
        self.hooks = {
            "cancel_event": cancel_event,
            "on_round_complete": on_round_complete,
            "on_context_overflow": on_context_overflow,
        }
        if self.error is not None:
            raise self.error
        yield from self.msgs


class _FakePersister:
    def __init__(self, err=None):
        self.calls: list[int] = []
        self.err = err

    def persist_completed(self, collected_msgs):
        self.calls.append(len(collected_msgs))
        return self.err


def _msg(role, content="", **attrs):
    m = Message(role=role, content=content)
    for key, value in attrs.items():
        setattr(m, key, value)
    return m


def _usage(content=None):
    if content is None:
        content = json.dumps({"model_id": "parent-model", "prompt_tokens": 3})
    return _msg("usage", content)


def _drain(msgs=(), *, request=None, persister=None, sse_callback=None,
           delta_frame=None, on_persist_error=None, compressor=None,
           agent_id="sub-agent", runtime=None, cancel_event=None):
    """Run the shared loop with the boring arguments pre-filled."""
    chunks: list[str] = []
    collected: list = []
    rt = runtime or _FakeRuntime(msgs)
    _consume_sub_agent_stream(
        rt,
        request or types.SimpleNamespace(model_id="sub-model"),
        cancel_event=cancel_event,
        context_compressor=compressor,
        agent_id=agent_id,
        chunks=chunks,
        collected_msgs=collected,
        persister=persister,
        sse_callback=sse_callback,
        delta_frame=delta_frame or (lambda delta: {"delta": delta}),
        on_persist_error=on_persist_error or (lambda err: None),
    )
    return rt, chunks, collected


class TestSharedLoopContract:
    def test_a_rerolled_round_is_cut_out_without_losing_earlier_rounds(self):
        msgs = [
            _msg("assistant", "A"),
            _usage(),
            _msg("assistant", "B", discard_stream_output=True),
            _usage(),
            _msg("assistant", "C"),
        ]
        _, chunks, collected = _drain(msgs)
        assert "".join(chunks) == "AC"
        # B still belongs to the sub-agent's own history -- only its streamed
        # contribution is retracted.
        assert len(collected) == 5

    def test_a_tool_frame_closes_a_round_too(self):
        msgs = [
            _msg("assistant", "A"),
            _msg("tool", "tool result"),
            _msg("assistant", "B", discard_stream_output=True),
            _msg("assistant", "C"),
        ]
        _, chunks, _ = _drain(msgs)
        assert "".join(chunks) == "AC"

    def test_a_discarded_round_never_reaches_the_delta_callback(self):
        frames = []
        msgs = [_msg("assistant", "keep"),
                _msg("assistant", "drop", discard_stream_output=True)]
        _drain(msgs, sse_callback=frames.append,
               delta_frame=lambda d: {"streaming": True, "delta": d})
        assert [f["delta"] for f in frames] == ["keep"]

    def test_usage_frame_names_the_model_that_actually_ran(self):
        usage = _usage()
        _drain([usage], request=types.SimpleNamespace(model_id="sub-model"))
        assert json.loads(usage.content) == {
            "model_id": "sub-model", "prompt_tokens": 3,
        }

    def test_a_usage_frame_that_is_not_json_is_left_untouched(self):
        usage = _usage("not json at all")
        _, _, collected = _drain([usage])
        assert usage.content == "not json at all"
        assert collected == [usage]

    def test_agent_attribution_does_not_overwrite_an_existing_agent(self):
        first = _msg("assistant", "x")
        second = _msg("assistant", "y", agent_id="someone-else")
        _drain([first, second], agent_id="sub-agent")
        assert first.agent_id == "sub-agent"
        assert second.agent_id == "someone-else"

    def test_empty_assistant_delta_is_collected_but_not_streamed(self):
        frames = []
        msgs = [_msg("assistant", "")]
        _, chunks, collected = _drain(msgs, sse_callback=frames.append)
        assert chunks == []
        assert frames == []
        assert len(collected) == 1

    def test_persistence_happens_at_round_boundaries_only(self):
        persister = _FakePersister()
        msgs = [_msg("assistant", "A"), _usage(), _msg("assistant", "B"),
                _msg("tool", "r"), _msg("assistant", "C")]
        _drain(msgs, persister=persister)
        assert persister.calls == [2, 4]

    def test_a_persistence_failure_is_reported_but_does_not_stop_the_run(self):
        persister = _FakePersister(err="disk gone")
        seen = []
        msgs = [_usage(), _msg("assistant", "still running")]
        _, chunks, _ = _drain(msgs, persister=persister,
                              on_persist_error=seen.append)
        assert seen == ["disk gone"]
        assert "".join(chunks) == "still running"

    def test_no_persistence_call_without_a_persister(self):
        _, chunks, _ = _drain([_usage(), _msg("assistant", "x")], persister=None)
        assert "".join(chunks) == "x"

    def test_a_failing_delta_writer_does_not_abort_the_run(self):
        def angry(frame):
            raise OSError("client hung up")

        _, chunks, collected = _drain([_msg("assistant", "A"),
                                      _msg("assistant", "B")],
                                     sse_callback=angry)
        assert "".join(chunks) == "AB"
        assert len(collected) == 2

    def test_the_compressor_is_hooked_up_the_same_way_for_both_tools(self):
        class Compressor:
            def __call__(self):
                return None

            def ensure_within_budget(self):
                return None

        comp = Compressor()
        runtime = _FakeRuntime([_msg("assistant", "A")])
        _drain(runtime=runtime, compressor=comp)
        assert runtime.hooks["on_round_complete"] is comp
        assert runtime.hooks["on_context_overflow"] == comp.ensure_within_budget

    def test_no_compressor_means_no_overflow_hook(self):
        runtime = _FakeRuntime([_msg("assistant", "A")])
        _drain(runtime=runtime, compressor=None)
        assert runtime.hooks["on_round_complete"] is None
        assert runtime.hooks["on_context_overflow"] is None

    def test_the_cancel_event_is_passed_through(self):
        event = threading.Event()
        runtime = _FakeRuntime([_msg("assistant", "A")])
        _drain(runtime=runtime, cancel_event=event)
        assert runtime.hooks["cancel_event"] is event

    def test_an_inference_failure_is_not_swallowed(self):
        runtime = _FakeRuntime(error=RuntimeError("model exploded"))
        with pytest.raises(RuntimeError, match="model exploded"):
            _drain(runtime=runtime)


class TestDelegateSite:
    def _delegate(self, msgs, *, depth=2):
        thread_local = threading.local()
        thread_local.depth = depth
        thread_local.session_id = None
        thread_local.chats_dir = None
        thread_local.context_manager = None
        thread_local.tool_use_id = "call_del"
        thread_local.agent_id = "parent-agent"
        frames: list[dict] = []
        thread_local.sse_callback = frames.append
        runtime = _FakeRuntime(msgs)
        result = _make_delegate_fn(runtime, thread_local)(
            model_id="sub-model", tools=[], task="do it")
        return result, frames, thread_local

    def test_delta_frame_shape_is_unchanged(self):
        result, frames, _ = self._delegate([_msg("assistant", "hello")])
        streaming = [f for f in frames if f.get("streaming") is True]
        assert len(streaming) == 1
        frame = streaming[0]
        # The key ORDER is part of the wire contract (JSON keeps insertion
        # order), so the frame builder must not be re-assembled from a base dict.
        assert list(frame) == ["role", "name", "tool_use_id", "streaming",
                               "delta", "depth"]
        assert frame["role"] == "tool" and frame["name"] == "delegate"
        assert frame["tool_use_id"] == "call_del"
        assert frame["delta"] == "hello" and frame["depth"] == 3
        assert "target_agent_id" not in frame
        assert result == "hello"

    def test_the_end_frame_carries_no_content_field(self):
        _result, frames, _ = self._delegate([_msg("assistant", "hello")])
        end = [f for f in frames if f.get("streaming") is False]
        assert len(end) == 1
        assert "content" not in end[0]
        assert "delta" not in end[0]
        assert end[0]["name"] == "delegate"

    def test_a_rerolled_round_reaches_neither_the_parent_nor_the_frames(self):
        usage = _usage()
        result, frames, _ = self._delegate([
            _msg("assistant", "keep-1"),
            usage,
            _msg("assistant", "dropped", discard_stream_output=True),
            _msg("assistant", "keep-2"),
        ])
        assert result == "keep-1keep-2"
        deltas = [f["delta"] for f in frames if f.get("streaming") is True]
        assert deltas == ["keep-1", "keep-2"]

    def test_the_usage_frame_names_the_delegate_model(self):
        usage = _usage()
        self._delegate([usage])
        assert json.loads(usage.content)["model_id"] == "sub-model"

    def test_messages_are_attributed_to_the_calling_agent(self):
        first = _msg("assistant", "a")
        _result, _frames, _ = self._delegate([first])
        assert first.agent_id == "parent-agent"

    def test_depth_is_restored_after_the_run(self):
        _result, _frames, thread_local = self._delegate(
            [_msg("assistant", "a")], depth=4)
        assert thread_local.depth == 4

    def test_an_inference_failure_still_becomes_a_string(self):
        result, frames, _ = self._delegate([])
        assert result == "" and frames  # the end frame is still emitted


class TestTalkToSite:
    class _Agents:
        def __init__(self, agents):
            self.agents = {a["agent_id"]: a for a in agents}

        def get(self, key):
            for agent in self.agents.values():
                if agent.get("nickname") == key:
                    return agent
            return self.agents.get(key)

    def _talk_to(self, msgs, *, error=None):
        frames: list[dict] = []
        set_request_context(
            agent_manager=self._Agents([
                {"agent_id": "boss", "nickname": "Boss", "model_id": "m",
                 "tool_ids": [], "system_prompt": ""},
                {"agent_id": "coder", "nickname": "Coder", "model_id": "coder-model",
                 "tool_ids": [], "system_prompt": ""},
            ]),
            agent_id="boss",
            all_agent_ids=["boss", "coder"],
            session_id=None,
            chats_dir=None,
            context_manager=None,
            depth=1,
            sse_callback=frames.append,
            tool_use_id="call_talk",
        )
        runtime = _FakeRuntime(msgs, error=error)
        try:
            results = _make_talk_to_fn(runtime, _thread_local)(["coder"], "help")
        finally:
            clear_request_context(list(_thread_local.__dict__.keys()))
        return results, frames

    def test_delta_frame_keeps_its_target_identity(self):
        text, frames = self._talk_to([_msg("assistant", "fixed")])
        assert text == "**Coder** (coder): fixed"
        streaming = [f for f in frames if f.get("streaming") is True]
        assert len(streaming) == 1
        frame = streaming[0]
        assert list(frame) == ["role", "name", "tool_use_id", "streaming",
                               "delta", "depth", "agent_id", "target_agent_id",
                               "target_agent_nickname"]
        assert frame["name"] == "talk_to"
        assert frame["tool_use_id"] == "call_talk"
        assert frame["delta"] == "fixed"
        assert frame["depth"] == 2
        assert frame["agent_id"] == "boss"
        assert frame["target_agent_id"] == "coder"
        assert frame["target_agent_nickname"] == "Coder"

    def test_the_end_frame_names_only_the_calling_agent(self):
        # talk_to's completion frame is not delegate's: it carries the caller's
        # agent_id and no target identity, and no content/delta field.
        _text, frames = self._talk_to([_msg("assistant", "fixed")])
        end = [f for f in frames if f.get("streaming") is False]
        assert len(end) == 1
        assert list(end[0]) == ["role", "name", "tool_use_id", "streaming",
                                "agent_id"]
        assert end[0]["name"] == "talk_to" and end[0]["agent_id"] == "boss"
        assert "target_agent_id" not in end[0]
        assert "content" not in end[0] and "delta" not in end[0]

    def test_a_failing_run_becomes_an_error_result_for_that_target(self):
        text, frames = self._talk_to([], error=RuntimeError("model exploded"))
        assert text == "**Coder** (coder): Error: model exploded"
        assert [f for f in frames if f.get("streaming") is True] == []
        # The completion frame is still sent: the tool call itself ended.
        assert [f for f in frames if f.get("streaming") is False]

    def test_the_usage_frame_names_the_target_agent_model(self):
        usage = _usage()
        self._talk_to([usage])
        assert json.loads(usage.content)["model_id"] == "coder-model"

    def test_messages_are_attributed_to_the_target_agent(self):
        msg = _msg("assistant", "fixed")
        self._talk_to([msg])
        assert msg.agent_id == "coder"


class TestExtractionIsReal:
    def test_both_tools_delegate_the_loop(self):
        from runtime import builtin_tools_agent as mod

        src = inspect.getsource(mod)
        assert src.count("for msg in runtime.infer_stream(") == 1  # the helper
        assert src.count('getattr(msg, "discard_stream_output", False)') == 1
        assert src.count('usage_stat["model_id"] = request.model_id') == 1
        assert src.count("_consume_sub_agent_stream(") == 3  # def + 2 sites
