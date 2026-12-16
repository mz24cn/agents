"""End-to-end test: assistant replies containing valid @-mentions should
drive round 2+ participation exactly like user messages containing
@-mentions drive round 1.

Scenario:
    user  -> "@SunWuKong 你好"            (mentions SunWuKong)
    round1: SunWuKong replies "@ShaWuJing 你怎么看"   (mentions ShaWuJing)
    round2: ShaWuJing should be triggered and reply
"""

import datetime
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

import pytest

from runtime.common import (
    clear_request_context,
    get_request_context,
    set_request_context,
    _thread_local,
)
from runtime.builtin_tools_agent import TALK_TO_TOOL_CONFIG, _make_talk_to_fn
from runtime.models import Message, InferenceRequest
from runtime.registry import ModelRegistry, ToolRegistry
from runtime.runtime import Runtime
from runtime.group_chat import (
    _build_agent_system_messages,
    build_agents_markdown,
    run_group_chat_stream_gen,
    parse_mentions,
    resolve_mentions,
    route_group_chat_user_message,
)
from runtime.server_state import merge_stream_messages


def _merged_turns(**kwargs) -> list[Message]:
    """Whole-turn view of one group-chat run.

    Drives the production generator and then merges the streamed frames with the
    same ``merge_stream_messages`` the HTTP handler runs before writing
    conversation.json.  These assertions are about complete agent turns, and the
    list-returning entry point that used to hand them over directly is gone.
    """
    turns, _stat = merge_stream_messages(list(run_group_chat_stream_gen(**kwargs)))
    return turns


class FakeTemplate:
    def __init__(self, content: str):
        self.content = content


class FakeTemplateManager:
    def __init__(self, templates: dict[str, str]):
        self.templates = templates

    def get(self, template_id: str):
        content = self.templates.get(template_id)
        return FakeTemplate(content) if content is not None else None


class FakeAgentManager:
    """Minimal agent manager: get() resolves by id or nickname."""

    def __init__(self, agents: list[dict]):
        self._by_id = {a["agent_id"]: a for a in agents}

    def get(self, key: str):
        # nickname first, then id
        for a in self._by_id.values():
            if a.get("nickname") == key:
                return a
        return self._by_id.get(key)


class FakeRuntime:
    """Returns pre-scripted assistant replies per inference call."""

    def __init__(self, replies_by_call: list[str]):
        self.replies_by_call = list(replies_by_call)
        self.call_count = 0
        self.seen_requests: list[InferenceRequest] = []

    def infer_stream(self, request: InferenceRequest, cancel_event=None, on_round_complete=None, on_context_overflow=None):
        self.call_count += 1
        self.seen_requests.append(request)
        idx = self.call_count - 1
        if idx < len(self.replies_by_call):
            content = self.replies_by_call[idx]
        else:
            content = "（无更多回复）"
        yield Message(role="assistant", content=content)


class StartedAtRuntime:
    def infer_stream(self, request: InferenceRequest, cancel_event=None, on_round_complete=None, on_context_overflow=None):
        yield Message(
            role="assistant",
            content="done",
            timestamp="2026-08-29T08:00:02.000000",
            started_at="2026-08-29T08:00:01.123456",
        )
        yield Message(
            role="usage",
            name="round",
            content=(
                '{"request_started_at":"2026-08-29T08:00:01.123456",'
                '"completed_at":"2026-08-29T08:00:02.000000","net_ms":876.544}'
            ),
        )


class QueuedStartedAtRuntime:
    """Records request starts inside infer_stream after pool scheduling."""

    def __init__(self):
        self._lock = threading.Lock()
        self._call_count = 0
        self.first_started = threading.Event()
        self.release_first = threading.Event()

    def infer_stream(self, request: InferenceRequest, cancel_event=None, on_round_complete=None, on_context_overflow=None):
        with self._lock:
            self._call_count += 1
            call_number = self._call_count
        if call_number == 1:
            self.first_started.set()
            assert self.release_first.wait(timeout=5)
        started_at = datetime.datetime.now().isoformat(timespec="microseconds")
        yield Message(
            role="assistant",
            content=f"reply-{call_number}",
            timestamp=datetime.datetime.now().isoformat(timespec="microseconds"),
            started_at=started_at,
        )
        yield Message(
            role="usage",
            name="round",
            content=(
                '{"request_started_at":"' + started_at + '",'
                '"completed_at":"' + datetime.datetime.now().isoformat(timespec="microseconds") + '",'
                '"net_ms":0}'
            ),
        )


class ToolRoundRuntime:
    """One complete assistant(tool_calls) + usage + tool + final reply round."""

    def __init__(self, tool_name: str):
        self.tool_name = tool_name

    def infer_stream(self, request: InferenceRequest, cancel_event=None, on_round_complete=None, on_context_overflow=None):
        yield Message(
            role="assistant",
            tool_calls=[{
                "id": "call_talk_1",
                "name": self.tool_name,
                "arguments": "{}",
            }],
        )
        yield Message(role="usage", name="round", content="{}")
        yield Message(
            role="tool",
            name=self.tool_name,
            tool_id=self.tool_name,
            tool_use_id="call_talk_1",
            content="ShaWuJing replied",
        )
        yield Message(role="assistant", content="done")
        yield Message(role="usage", name="round", content="{}")


class NestedStreamingToolRuntime:
    """Emits nested-tool UI frames through the request-context callback."""

    def infer_stream(self, request: InferenceRequest, cancel_event=None, on_round_complete=None, on_context_overflow=None):
        yield Message(
            role="assistant",
            tool_calls=[{
                "id": "call_nested_1",
                "name": "talk_to",
                "arguments": "{}",
            }],
        )
        callback = get_request_context("sse_callback")
        assert callback is not None
        callback({
            "role": "tool",
            "name": "talk_to",
            "tool_use_id": "call_nested_1",
            "streaming": True,
            "delta": "partial",
            "agent_id": "SunWuKong",
            "target_agent_id": "ShaWuJing",
            "target_agent_nickname": "沙和尚",
        })
        callback({
            "role": "tool",
            "name": "talk_to",
            "tool_use_id": "call_nested_1",
            "streaming": False,
            "agent_id": "SunWuKong",
        })
        yield Message(
            role="tool",
            name="talk_to",
            tool_id="talk_to",
            tool_use_id="call_nested_1",
            content="formal result",
        )


class ChunkedRuntime:
    """Simulates REAL streaming: assistant text arrives as token deltas, so
    an @-mention may be split across chunks ("@沙" + "和尚 你怎么看？")."""

    def __init__(self, chunk_sets: list[list[str]]):
        self.chunk_sets = chunk_sets
        self.call_count = 0
        self.seen_requests: list[InferenceRequest] = []

    def infer_stream(self, request: InferenceRequest, cancel_event=None, on_round_complete=None, on_context_overflow=None):
        self.call_count += 1
        self.seen_requests.append(request)
        idx = self.call_count - 1
        if idx < len(self.chunk_sets):
            for c in self.chunk_sets[idx]:
                yield Message(role="assistant", content=c)
        else:
            yield Message(role="assistant", content="（无更多回复）")


AGENTS = [
    {
        "agent_id": "SunWuKong",
        "nickname": "孙悟空",
        "description": "齐天大圣",
        "system_prompt": "你是孙悟空。",
        "model_id": "m1",
        "tool_ids": [],
    },
    {
        "agent_id": "ShaWuJing",
        "nickname": "沙和尚",
        "description": "卷帘大将",
        "system_prompt": "你是沙和尚。",
        "model_id": "m1",
        "tool_ids": [],
    },
    {
        "agent_id": "ZhuBaJie",
        "nickname": "猪八戒",
        "description": "天蓬元帅",
        "system_prompt": "你是猪八戒。",
        "model_id": "m1",
        "tool_ids": [],
    },
]


def test_two_agent_roster_uses_full_group_chat_path_for_single_mention():
    """A two-AI roster remains a real group chat even for one mention.

    The selected agent must receive its own worker context; otherwise a
    talk_to call targeting the other agent can be incorrectly rejected as a
    self-target.
    """
    code_master = {
        **AGENTS[0],
        "agent_id": "CodeMaster_GPT",
        "nickname": "CodeMaster_GPT",
        "tool_ids": [],
    }
    dev_manager = {
        **AGENTS[1],
        "agent_id": "DevManager",
        "nickname": "DevManager",
        "tool_ids": ["talk_to"],
    }
    manager = FakeAgentManager([code_master, dev_manager])

    class RuntimeUnderTest:
        def __init__(self):
            self._tool_registry = {"talk_to": TALK_TO_TOOL_CONFIG}
            self.calls = []
            self.talk_to = _make_talk_to_fn(self, _thread_local)

        def infer_stream(self, request, cancel_event=None, on_round_complete=None, on_context_overflow=None):
            self.calls.append({
                "agent_id": get_request_context("agent_id"),
                "available_tool_ids": get_request_context("available_tool_ids"),
                "tool_scope": get_request_context("tool_scope"),
                "request": request,
            })
            if get_request_context("agent_id") == "DevManager":
                result = self.talk_to(["CodeMaster_GPT"], "please help")
                assert "talk_to cannot target the calling agent itself" not in result
                yield Message(role="assistant", content=result)
            else:
                yield Message(role="assistant", content="CodeMaster reply")

    runtime = RuntimeUnderTest()
    original_tool_scope = [object()]
    set_request_context(
        agent_id="CodeMaster_GPT",
        agent_manager=manager,
        all_agent_ids=["CodeMaster_GPT", "DevManager"],
        available_tool_ids=["parent-tool"],
        tool_scope=original_tool_scope,
        model_id="parent-model",
    )
    try:
        messages = list(run_group_chat_stream_gen(
            runtime=runtime,
            mentioned_agent_ids=["DevManager"],
            all_agent_ids=["CodeMaster_GPT", "DevManager"],
            original_messages=[Message(role="user", content="@DevManager ask")],
            base_request=InferenceRequest(model_id="m1", messages=[]),
            context_manager=None,
            session_id=None,
            agent_manager=manager,
            model_id="m1",
            tool_ids=[],
            max_rounds=1,
        ))
        assert get_request_context("agent_id") == "CodeMaster_GPT"
        assert get_request_context("available_tool_ids") == ["parent-tool"]
        assert get_request_context("tool_scope") is original_tool_scope
        assert get_request_context("model_id") == "parent-model"
    finally:
        clear_request_context(list(_thread_local.__dict__.keys()))

    assert runtime.calls[0]["agent_id"] == "DevManager"
    assert runtime.calls[1]["agent_id"] == "CodeMaster_GPT"
    assert runtime.calls[0]["request"].tool_ids == ["talk_to"]
    assert runtime.calls[0]["available_tool_ids"] == ["talk_to"]
    assert [tool.tool_id for tool in runtime.calls[0]["tool_scope"]] == ["talk_to"]
    assert any(
        msg.role == "assistant" and "CodeMaster reply" in (msg.content or "")
        for msg in messages
    )


def test_template_agents_placeholder_is_always_overwritten_with_dispatch_roster():
    """Regression: template_arguments may contain a stale/literal AGENTS
    value. The current group roster must always win, and the agent itself must
    be excluded from the dispatch table."""
    am = FakeAgentManager(AGENTS)
    all_ids = ["SunWuKong", "ShaWuJing", "ZhuBaJie"]
    full_roster = build_agents_markdown(
        all_ids, am, include_user_row=True,
    )
    dispatch_roster = build_agents_markdown(
        all_ids, am, exclude_agent_id="SunWuKong",
    )
    agent = {
        **AGENTS[0],
        "system_prompt": "",
        "template_id": "manager-template",
        # This was the production failure: truthy literal prevented overwrite.
        "template_arguments": {"AGENTS": "{{AGENTS}}"},
        "tool_ids": ["talk_to"],
    }

    msgs = _build_agent_system_messages(
        agent,
        "SunWuKong",
        full_roster,
        dispatch_roster,
        None,
        "",
        [],
    )
    sys_msg = msgs[0]
    assert sys_msg.prompt_template == "manager-template"
    assert sys_msg.arguments["AGENTS"] == dispatch_roster
    assert "{{AGENTS}}" not in sys_msg.arguments["AGENTS"]
    assert "| 孙悟空 | SunWuKong |" not in sys_msg.arguments["AGENTS"]
    assert "| 沙和尚 | ShaWuJing |" in sys_msg.arguments["AGENTS"]
    assert "| 猪八戒 | ZhuBaJie |" in sys_msg.arguments["AGENTS"]
    # Generic group framing still uses the full participant roster + user row.
    # It no longer rides on a template argument: a renderer only substitutes the
    # placeholders a template *names*, and these templates name only AGENTS --
    # which is exactly how a whole rolling summary once vanished without a trace.
    assert sys_msg.arguments.get("GC_FRAMING") is None
    assert sys_msg.render_suffix
    assert "{{AGENTS}}" not in sys_msg.render_suffix
    assert "| 孙悟空 | SunWuKong |" in sys_msg.render_suffix
    assert "| 用户 | user |" in sys_msg.render_suffix

    # Simulate Runtime._normalize_messages template rendering: the actual
    # outbound model request must contain no literal placeholder, and the
    # framing must survive a template that never mentions it.
    template_text = "可调度目录：\n{{AGENTS}}\n\n{{GC_FRAMING}}"
    rendered = template_text
    for key, value in sys_msg.arguments.items():
        rendered = rendered.replace(f"{{{{{key}}}}}", str(value))
    assert "{{AGENTS}}" not in rendered
    assert dispatch_roster in rendered
    # The full roster no longer travels as an argument, so a template that
    # names only AGENTS shows just the dispatch roster at this stage...
    assert full_roster not in rendered

    # Actual Runtime template rendering path (the exact layer that writes
    # request_*.json) must also contain no literal placeholder.
    runtime = Runtime(
        ModelRegistry(),
        ToolRegistry(),
        prompt_template_manager=FakeTemplateManager({
            "manager-template": template_text,
        }),
    )
    request = InferenceRequest(
        model_id="unused",
        messages=msgs,
        tool_ids=[],
    )
    final_system = runtime._normalize_messages(request)[0].content
    assert "{{AGENTS}}" not in final_system
    assert "{{GC_FRAMING}}" not in final_system  # retired placeholder is erased
    assert dispatch_roster in final_system
    # ...and the real render path appends the framing, full roster included.
    assert full_roster in final_system
    # Normalizing twice (the tool loop re-normalizes on every round) must not
    # duplicate the framing.
    twice = runtime._normalize_messages(request)[0].content
    assert twice == final_system
    assert final_system.count("| 用户 | user |") == 1
    assert full_roster in final_system


def test_plain_system_prompt_agents_placeholder_uses_dispatch_roster():
    am = FakeAgentManager(AGENTS)
    all_ids = ["SunWuKong", "ShaWuJing", "ZhuBaJie"]
    full_roster = build_agents_markdown(all_ids, am, include_user_row=True)
    dispatch_roster = build_agents_markdown(
        all_ids, am, exclude_agent_id="SunWuKong",
    )
    agent = {
        **AGENTS[0],
        "system_prompt": "可调度目录：\n{{AGENTS}}",
        "template_id": None,
        "tool_ids": ["talk_to"],
    }

    msgs = _build_agent_system_messages(
        agent,
        "SunWuKong",
        full_roster,
        dispatch_roster,
        None,
        "",
        [],
    )
    content = msgs[0].content
    assert "{{AGENTS}}" not in content
    assert "| 孙悟空 | SunWuKong |" not in content.split("这是一场群聊对话", 1)[0]
    assert "| 沙和尚 | ShaWuJing |" in content.split("这是一场群聊对话", 1)[0]
    assert "| 用户 | user |" in content.split("这是一场群聊对话", 1)[1]


def _make_req(first_user: str, mentioned: list[str]) -> InferenceRequest:
    return InferenceRequest(
        model_id="m1",
        tool_ids=[],
        messages=[Message(role="user", content=first_user, mentions=mentioned)],
        stream=True,
    )


def test_group_chat_retry_targets_only_retry_agent(tmp_path):
    """A retry roster may contain many agents, but only retry_agent_id runs."""
    from runtime.context_manager import ContextManager, ConversationTurn

    cm = ContextManager(infer_fn=lambda req: None, chats_dir=str(tmp_path))
    session_id = cm.create_session()
    cm.save_conversation(session_id, [
        ConversationTurn(
            role="system", content="group", timestamp="t0",
        ),
        ConversationTurn(
            role="user", content="question", timestamp="t1",
        ),
    ])
    runtime = FakeRuntime(["replacement"])
    manager = FakeAgentManager(AGENTS)

    output = list(run_group_chat_stream_gen(
        runtime=runtime,
        mentioned_agent_ids=["ShaWuJing"],
        all_agent_ids=["SunWuKong", "ShaWuJing", "ZhuBaJie"],
        original_messages=[],
        base_request=InferenceRequest(model_id="m1", messages=[]),
        context_manager=cm,
        session_id=session_id,
        agent_manager=manager,
        model_id="m1",
        tool_ids=[],
    ))

    assistant_output = [msg for msg in output if msg.role == "assistant"]
    assert runtime.call_count == 1
    assert assistant_output
    assert {msg.agent_id for msg in assistant_output} == {"ShaWuJing"}


def test_group_chat_preserves_real_model_request_started_at():
    am = FakeAgentManager(AGENTS)

    messages = list(run_group_chat_stream_gen(
        runtime=StartedAtRuntime(),
        mentioned_agent_ids=["SunWuKong"],
        all_agent_ids=["SunWuKong", "ShaWuJing", "ZhuBaJie"],
        original_messages=[Message(role="user", content="@SunWuKong ask")],
        base_request=_make_req("@SunWuKong ask", ["SunWuKong"]),
        cancel_event=None,
        sse_callback=None,
        context_manager=None,
        session_id=None,
        agent_manager=am,
        model_id="m1",
        tool_ids=[],
        max_rounds=1,
    ))

    assistant = next(message for message in messages if message.role == "assistant")
    assert assistant.agent_id == "SunWuKong"
    assert assistant.started_at == "2026-08-29T08:00:01.123456"


def test_group_chat_queued_agent_started_at_excludes_pool_wait(monkeypatch):
    monkeypatch.setenv("MAX_GROUP_CHAT_WORKERS", "1")
    am = FakeAgentManager(AGENTS)
    runtime = QueuedStartedAtRuntime()

    with ThreadPoolExecutor(max_workers=1) as caller_pool:
        future = caller_pool.submit(
            lambda: list(run_group_chat_stream_gen(
                runtime=runtime,
                mentioned_agent_ids=["SunWuKong", "ShaWuJing"],
                all_agent_ids=["SunWuKong", "ShaWuJing", "ZhuBaJie"],
                original_messages=[Message(role="user", content="@all ask")],
                base_request=_make_req("@all ask", ["SunWuKong", "ShaWuJing"]),
                cancel_event=None,
                sse_callback=None,
                context_manager=None,
                session_id=None,
                agent_manager=am,
                model_id="m1",
                tool_ids=[],
                max_rounds=1,
            ))
        )
        assert runtime.first_started.wait(timeout=5)
        release_time = datetime.datetime.now()
        runtime.release_first.set()
        messages = future.result(timeout=5)

    starts = {
        message.agent_id: datetime.datetime.fromisoformat(message.started_at)
        for message in messages
        if message.role == "assistant" and message.started_at
    }
    assert set(starts) == {"SunWuKong", "ShaWuJing"}
    # The second task could not enter the only worker before release_time. Its
    # persisted start therefore proves submit/queue wait is not counted.
    assert starts["ShaWuJing"] >= release_time


@pytest.mark.parametrize("tool_name", ["talk_to", "delegate"])
def test_group_chat_generator_yields_self_streaming_tool_result_with_canonical_id(tool_name):
    am = FakeAgentManager(AGENTS)
    runtime = ToolRoundRuntime(tool_name)

    messages = list(run_group_chat_stream_gen(
        runtime=runtime,
        mentioned_agent_ids=["SunWuKong"],
        all_agent_ids=["SunWuKong", "ShaWuJing", "ZhuBaJie"],
        original_messages=[Message(role="user", content="@SunWuKong ask")],
        base_request=_make_req("@SunWuKong ask", ["SunWuKong"]),
        cancel_event=None,
        sse_callback=None,
        context_manager=None,
        session_id=None,
        agent_manager=am,
        model_id="m1",
        tool_ids=[],
        max_rounds=1,
    ))

    tool_messages = [m for m in messages if m.role == "tool"]
    assert len(tool_messages) == 1
    assert tool_messages[0].name == tool_name
    assert tool_messages[0].tool_id == tool_name
    assert tool_messages[0].tool_use_id == "call_talk_1"


def test_group_chat_nested_stream_frames_are_ordered_and_not_persisted():
    am = FakeAgentManager(AGENTS)
    events = []

    messages = list(run_group_chat_stream_gen(
        runtime=NestedStreamingToolRuntime(),
        mentioned_agent_ids=["SunWuKong"],
        all_agent_ids=["SunWuKong", "ShaWuJing", "ZhuBaJie"],
        original_messages=[Message(role="user", content="@SunWuKong ask")],
        base_request=_make_req("@SunWuKong ask", ["SunWuKong"]),
        cancel_event=None,
        sse_callback=lambda frame: events.append(frame),
        context_manager=None,
        session_id=None,
        agent_manager=am,
        model_id="m1",
        tool_ids=[],
        max_rounds=1,
    ))

    # Ephemeral frames reach the SSE callback in production order.
    assert [event["streaming"] for event in events] == [True, False]
    assert events[0]["target_agent_id"] == "ShaWuJing"
    assert all(event["tool_use_id"] == "call_nested_1" for event in events)

    # They never enter the canonical message stream/history. Only the formal
    # result is yielded and eligible for persistence.
    assert [message.role for message in messages] == ["assistant", "tool"]
    assert messages[0].tool_calls[0]["id"] == "call_nested_1"
    assert messages[1].tool_use_id == "call_nested_1"
    assert messages[1].content == "formal result"


def test_parse_mentions_supports_chinese_nicknames_and_ids():
    assert parse_mentions("@孙悟空 @ShaWuJing 讨论一下") == ["孙悟空", "ShaWuJing"]
    assert parse_mentions("普通文本没有 @") == []


def test_resolve_mentions_by_nickname_and_id():
    am = FakeAgentManager(AGENTS)
    ids = ["SunWuKong", "ShaWuJing", "ZhuBaJie"]
    assert resolve_mentions(["孙悟空"], am, ids) == ["SunWuKong"]
    assert resolve_mentions(["ShaWuJing"], am, ids) == ["ShaWuJing"]
    assert resolve_mentions(["孙悟空", "猪八戒"], am, ids) == ["SunWuKong", "ZhuBaJie"]
    # unknown mention -> dropped
    assert resolve_mentions(["不存在的人"], am, ids) == []


def test_no_mention_routes_to_most_recent_responding_agent():
    am = FakeAgentManager(AGENTS)
    ids = ["SunWuKong", "ShaWuJing", "ZhuBaJie"]
    prior_turns = [
        Message(role="user", content="@all 都说说"),
        Message(role="assistant", content="俺老孙先说", agent_id="SunWuKong"),
        Message(role="assistant", content="我补充一下", agent_id="ShaWuJing"),
    ]

    assert route_group_chat_user_message(
        "继续说", am, ids, prior_turns
    ) == ["ShaWuJing"]


def test_explicit_mention_switches_away_from_previous_agent():
    am = FakeAgentManager(AGENTS)
    ids = ["SunWuKong", "ShaWuJing", "ZhuBaJie"]
    prior_turns = [
        Message(role="assistant", content="我在回答", agent_id="ShaWuJing"),
    ]

    assert route_group_chat_user_message(
        "@猪八戒 你来回答", am, ids, prior_turns
    ) == ["ZhuBaJie"]


def test_first_no_mention_routes_only_to_all_leaders():
    agents = [dict(agent) for agent in AGENTS]
    agents[0]["labels"] = ["leader"]
    agents[1]["labels"] = ["reviewer", "leader"]
    agents[2]["labels"] = []
    am = FakeAgentManager(agents)
    ids = ["SunWuKong", "ShaWuJing", "ZhuBaJie"]

    assert route_group_chat_user_message(
        "大家好", am, ids, []
    ) == ["SunWuKong", "ShaWuJing"]


def test_first_no_mention_without_leader_falls_back_to_all_agents():
    am = FakeAgentManager(AGENTS)
    ids = ["SunWuKong", "ShaWuJing", "ZhuBaJie"]

    assert route_group_chat_user_message(
        "大家好", am, ids, []
    ) == ids


def test_round2_with_persisted_conversation_turns_does_not_assume_dict(tmp_path):
    """Persisted history is loaded as ConversationTurn objects.

    When a round-1 assistant reply @-mentions another agent, round 2 excludes
    that trigger reply from replayed history.  The filtering path must support
    ConversationTurn objects as well as the dicts appended during this run.
    """
    from runtime.context_manager import ContextManager, ConversationTurn

    cm = ContextManager(infer_fn=lambda req: None, chats_dir=str(tmp_path))
    session_id = cm.create_session()
    cm.save_conversation(session_id, [
        ConversationTurn(role="system", content="group", timestamp="t0"),
        ConversationTurn(
            role="user",
            content="@SunWuKong 你好",
            timestamp="t1",
            mentions=["SunWuKong"],
        ),
    ])
    am = FakeAgentManager(AGENTS)
    runtime = FakeRuntime([
        "@ShaWuJing 你怎么看？",
        "我觉得有道理。",
    ])

    collected = _merged_turns(
        runtime=runtime,
        mentioned_agent_ids=["SunWuKong"],
        all_agent_ids=["SunWuKong", "ShaWuJing", "ZhuBaJie"],
        original_messages=[Message(role="user", content="@SunWuKong 你好")],
        base_request=_make_req("@SunWuKong 你好", ["SunWuKong"]),
        cancel_event=None,
        sse_callback=None,
        context_manager=cm,
        session_id=session_id,
        agent_manager=am,
        model_id="m1",
        tool_ids=[],
        max_rounds=5,
    )

    assistant_msgs = [m for m in collected if m.role == "assistant"]
    assert [m.agent_id for m in assistant_msgs] == ["SunWuKong", "ShaWuJing"]
    assert runtime.call_count == 2


def test_assistant_mention_triggers_round2():
    am = FakeAgentManager(AGENTS)
    runtime = FakeRuntime([
        "@ShaWuJing 你怎么看？",   # SunWuKong's round-1 reply mentions ShaWuJing
        "我觉得有道理。",          # ShaWuJing's round-2 reply
    ])

    collected = _merged_turns(
        runtime=runtime,
        mentioned_agent_ids=["SunWuKong"],
        all_agent_ids=["SunWuKong", "ShaWuJing", "ZhuBaJie"],
        original_messages=[Message(role="user", content="@SunWuKong 你好")],
        base_request=_make_req("@SunWuKong 你好", ["SunWuKong"]),
        cancel_event=None,
        sse_callback=None,
        context_manager=None,
        session_id=None,
        agent_manager=am,
        model_id="m1",
        tool_ids=[],
        max_rounds=5,
    )

    assistant_msgs = [m for m in collected if m.role == "assistant"]
    agents_that_replied = [getattr(m, "agent_id", None) for m in assistant_msgs]
    assert agents_that_replied == ["SunWuKong", "ShaWuJing"], agents_that_replied
    # ShaWuJing's context (2nd request) should contain SunWuKong's @-reply
    # as the final user-visible message.
    req2 = runtime.seen_requests[1]
    assert req2.messages[-1].role == "user"
    assert "@ShaWuJing" in req2.messages[-1].content


def test_invalid_mention_in_assistant_reply_does_not_trigger():
    am = FakeAgentManager(AGENTS)
    runtime = FakeRuntime([
        "没有 @ 任何人的普通回复",
    ])

    collected = _merged_turns(
        runtime=runtime,
        mentioned_agent_ids=["SunWuKong"],
        all_agent_ids=["SunWuKong", "ShaWuJing", "ZhuBaJie"],
        original_messages=[Message(role="user", content="@SunWuKong 你好")],
        base_request=_make_req("@SunWuKong 你好", ["SunWuKong"]),
        cancel_event=None,
        sse_callback=None,
        context_manager=None,
        session_id=None,
        agent_manager=am,
        model_id="m1",
        tool_ids=[],
        max_rounds=5,
    )

    assistant_msgs = [m for m in collected if m.role == "assistant"]
    agents_that_replied = [getattr(m, "agent_id", None) for m in assistant_msgs]
    assert agents_that_replied == ["SunWuKong"], agents_that_replied


def test_round2_trigger_message_has_identity_prefix_not_user_prefix():
    """The @-trigger message presented to ShaWuJing must carry the
    *mentioning agent's* identity (**孙悟空** (SunWuKong): ...), NOT the
    **用户** (user): prefix that real user speech gets."""
    am = FakeAgentManager(AGENTS)
    runtime = FakeRuntime([
        "@ShaWuJing 你怎么看？",
        "好的，我明白了。",
    ])

    collected = _merged_turns(
        runtime=runtime,
        mentioned_agent_ids=["SunWuKong"],
        all_agent_ids=["SunWuKong", "ShaWuJing", "ZhuBaJie"],
        original_messages=[Message(role="user", content="@SunWuKong 你好")],
        base_request=_make_req("@SunWuKong 你好", ["SunWuKong"]),
        cancel_event=None,
        sse_callback=None,
        context_manager=None,
        session_id=None,
        agent_manager=am,
        model_id="m1",
        tool_ids=[],
        max_rounds=5,
    )

    req2 = runtime.seen_requests[1]
    last = req2.messages[-1]
    assert "**孙悟空** (SunWuKong):" in last.content
    assert "**用户** (user):" not in last.content


def test_streamed_chunks_aggregated_before_mention_scan():
    """Real streaming splits text into deltas — an @-mention can span chunks
    ('@沙' + '和尚 你怎么看？'). The aggregated reply must still trigger the
    mentioned agent, and the round-2 context must contain FULL text (no
    token fragments like '@沙')."""
    am = FakeAgentManager(AGENTS)
    runtime = ChunkedRuntime([
        ["我觉得", "@沙", "和尚 你怎么看？", "（完）"],   # SunWuKong round 1
        ["有道理", "，我听你的。"],                      # ShaWuJing round 2
    ])

    collected = _merged_turns(
        runtime=runtime,
        mentioned_agent_ids=["SunWuKong"],
        all_agent_ids=["SunWuKong", "ShaWuJing", "ZhuBaJie"],
        original_messages=[Message(role="user", content="@SunWuKong 你好")],
        base_request=_make_req("@SunWuKong 你好", ["SunWuKong"]),
        cancel_event=None,
        sse_callback=None,
        context_manager=None,
        session_id=None,
        agent_manager=am,
        model_id="m1",
        tool_ids=[],
        max_rounds=5,
    )

    # Both agents replied (mention survived chunk boundaries)
    assistant_msgs = [m for m in collected if m.role == "assistant"]
    agents_that_replied = [getattr(m, "agent_id", None) for m in assistant_msgs]
    assert agents_that_replied == ["SunWuKong", "ShaWuJing"], agents_that_replied

    # The aggregated SunWuKong reply carries mentions
    swk = assistant_msgs[0]
    assert swk.mentions == ["ShaWuJing"], swk.mentions
    assert swk.content == "我觉得@沙和尚 你怎么看？（完）", repr(swk.content)

    # Round-2 context: full text, no token fragments, trigger present once
    req2 = runtime.seen_requests[1]
    joined = "\n".join(m.content or "" for m in req2.messages)
    assert "@沙和尚 你怎么看？" in joined
    assert "@沙" not in joined.replace("@沙和尚", "")
    assert joined.count("**孙悟空** (SunWuKong): 我觉得@沙和尚 你怎么看？（完）") == 1


def test_chain_trigger_across_three_rounds():
    """Chain: user @A → A replies @B → B replies @C → C participates.
    Verifies trigger_msgs rebuilds each round and round 3 gets B's reply as
    its current message."""
    am = FakeAgentManager(AGENTS)
    runtime = FakeRuntime([
        "@ShaWuJing 你先说",            # SunWuKong r1
        "@ZhuBaJie 八戒你觉得呢",        # ShaWuJing r2
        "俺老猪觉得可以。",              # ZhuBaJie r3
    ])

    collected = _merged_turns(
        runtime=runtime,
        mentioned_agent_ids=["SunWuKong"],
        all_agent_ids=["SunWuKong", "ShaWuJing", "ZhuBaJie"],
        original_messages=[Message(role="user", content="@SunWuKong 开会")],
        base_request=_make_req("@SunWuKong 开会", ["SunWuKong"]),
        cancel_event=None,
        sse_callback=None,
        context_manager=None,
        session_id=None,
        agent_manager=am,
        model_id="m1",
        tool_ids=[],
        max_rounds=5,
    )

    assistant_msgs = [m for m in collected if m.role == "assistant"]
    replied = [getattr(m, "agent_id", None) for m in assistant_msgs]
    assert replied == ["SunWuKong", "ShaWuJing", "ZhuBaJie"], replied

    # 3 inference calls happened
    assert runtime.call_count == 3

    # Round 3 (ZhuBaJie) sees ShaWuJing's @-reply as its current message,
    # with ShaWuJing's identity — not the user's.
    req3 = runtime.seen_requests[2]
    last = req3.messages[-1]
    assert "**沙和尚** (ShaWuJing): @ZhuBaJie 八戒你觉得呢" in last.content
    assert "**用户** (user):" not in last.content.split(
        "**沙和尚** (ShaWuJing): @ZhuBaJie 八戒你觉得呢")[0]


def test_round2_mention_of_already_processed_agent_no_loop():
    """A mentions B; B replies back @A (already processed in round 1).
    A must NOT be pulled into round 3 — prevents infinite ping-pong."""
    am = FakeAgentManager(AGENTS)
    runtime = FakeRuntime([
        "@ShaWuJing 你怎么看？",
        "@SunWuKong 我觉得不错。",
    ])

    collected = _merged_turns(
        runtime=runtime,
        mentioned_agent_ids=["SunWuKong"],
        all_agent_ids=["SunWuKong", "ShaWuJing", "ZhuBaJie"],
        original_messages=[Message(role="user", content="@SunWuKong 你好")],
        base_request=_make_req("@SunWuKong 你好", ["SunWuKong"]),
        cancel_event=None,
        sse_callback=None,
        context_manager=None,
        session_id=None,
        agent_manager=am,
        model_id="m1",
        tool_ids=[],
        max_rounds=5,
    )

    assistant_msgs = [m for m in collected if m.role == "assistant"]
    replied = [getattr(m, "agent_id", None) for m in assistant_msgs]
    assert replied == ["SunWuKong", "ShaWuJing"], replied
    assert runtime.call_count == 2


class HungRuntime:
    """Simulates an agent whose model backend never returns (hangs inside
    infer_stream), while other agents reply normally.

    The agent is identified by its per-agent system prompt marker, so the
    runtime knows which thread it is serving."""
    def __init__(self, hang_marker: str):
        self.hang_marker = hang_marker
        self.calls: list[str] = []

    def infer_stream(self, request: InferenceRequest, cancel_event=None, on_round_complete=None, on_context_overflow=None):
        system = ""
        for m in request.messages:
            if m.role == "system":
                system = m.content or ""
                break
        self.calls.append(system)
        if self.hang_marker in system:
            while True:
                time.sleep(0.05)
                if cancel_event is not None and cancel_event.is_set():
                    yield Message(role="assistant",
                                  content="Error: user interrupted.")
                    return
        yield Message(role="assistant", content="\u6211\u8fd9\u8fb9\u4e00\u5207\u6b63\u5e38\u3002")


class SlowRuntime:
    """Simulates a slow agent that eventually completes."""

    def __init__(self, sleep_s: float):
        self.sleep_s = sleep_s

    def infer_stream(self, request: InferenceRequest, cancel_event=None, on_round_complete=None, on_context_overflow=None):
        time.sleep(self.sleep_s)
        yield Message(role="assistant", content="\u7ec8\u4e8e\u5b8c\u6210\u4e86\u3002")


def test_group_chat_waits_for_slow_agents_without_infer_round_deadline():
    """Group chat has no independent model-inference wall-clock deadline."""
    import threading

    am = FakeAgentManager(AGENTS)
    runtime = SlowRuntime(sleep_s=0.15)

    start = time.monotonic()
    collected = _merged_turns(
        runtime=runtime,
        mentioned_agent_ids=["SunWuKong", "ShaWuJing"],
        all_agent_ids=["SunWuKong", "ShaWuJing", "ZhuBaJie"],  # N = 3
        original_messages=[
            Message(role="user", content="@SunWuKong @ShaWuJing \u4f60\u4eec\u597d")],
        base_request=_make_req("@SunWuKong @ShaWuJing \u4f60\u4eec\u597d",
                               ["SunWuKong", "ShaWuJing"]),
        cancel_event=threading.Event(),
        sse_callback=None,
        context_manager=None,
        session_id=None,
        agent_manager=am,
        model_id="m1",
        tool_ids=[],
        max_rounds=5,
    )
    elapsed = time.monotonic() - start

    assert 0.1 <= elapsed < 3.0, f"elapsed={elapsed:.2f}s"

    by_agent = {
        getattr(m, "agent_id", None): (m.content or "")
        for m in collected if m.role == "assistant"
    }
    assert "\u7ec8\u4e8e\u5b8c\u6210" in by_agent.get("SunWuKong", ""), by_agent
    assert "\u7ec8\u4e8e\u5b8c\u6210" in by_agent.get("ShaWuJing", ""), by_agent
    assert not any("timed out" in (c or "") for c in by_agent.values()), by_agent


def test_group_chat_sse_heartbeat_during_long_wait(monkeypatch):
    """Slow agents still produce keep-alives while group chat waits."""
    import threading

    monkeypatch.setattr(
        "runtime.group_chat._GROUP_CHAT_HEARTBEAT_INTERVAL", 0.05)
    am = FakeAgentManager(AGENTS)
    runtime = SlowRuntime(sleep_s=0.2)
    heartbeats: list[float] = []

    collected = _merged_turns(
        runtime=runtime,
        mentioned_agent_ids=["SunWuKong", "ShaWuJing"],
        all_agent_ids=["SunWuKong", "ShaWuJing", "ZhuBaJie"],  # N = 3
        original_messages=[
            Message(role="user", content="@SunWuKong @ShaWuJing \u4f60\u4eec\u597d")],
        base_request=_make_req("@SunWuKong @ShaWuJing \u4f60\u4eec\u597d",
                               ["SunWuKong", "ShaWuJing"]),
        cancel_event=threading.Event(),
        sse_callback=None,
        sse_heartbeat=lambda: heartbeats.append(time.monotonic()),
        context_manager=None,
        session_id=None,
        agent_manager=am,
        model_id="m1",
        tool_ids=[],
        max_rounds=5,
    )
    assert len(heartbeats) >= 2, f"only {len(heartbeats)} heartbeats"

    by_agent = {
        getattr(m, "agent_id", None): (m.content or "")
        for m in collected if m.role == "assistant"
    }
    assert "\u7ec8\u4e8e\u5b8c\u6210" in by_agent.get("SunWuKong", ""), by_agent


def test_model_api_timeout_default(monkeypatch):
    """MODEL_API_TIMEOUT is the model-call timeout; no round timeout remains.

    It is the FLOOR of that timeout: what a request pays on top of it is its own
    prompt's prefill (Runtime._model_api_timeout_for), so a one-line question
    that goes nowhere stops costing the same patience as a full-window one.
    """
    from runtime.runtime import _get_model_api_timeout

    monkeypatch.delenv("MODEL_API_TIMEOUT", raising=False)
    assert _get_model_api_timeout() == 120
