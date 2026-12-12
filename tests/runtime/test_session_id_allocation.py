"""Session-id allocation: one second of resolution must still mean one session.

``session_timestamp()`` names session and sub-session directories, so a repeated
stamp is not a cosmetic problem -- two sub-agents would read and rewrite the same
``conversation.json``.  A fan-out (one ``talk_to`` naming the same target three
times, or two parallel ``delegate`` calls) hits exactly that window, because it
issues several ids inside a single second.
"""

import datetime
import json
import os
import re
import types

import pytest

from runtime import common
from runtime.builtin_tools import _thread_local
from runtime.builtin_tools_agent import (
    _allocate_sub_session_id,
    _make_talk_to_fn,
)
from runtime.common import (
    clear_request_context,
    reset_session_timestamp,
    session_timestamp,
    set_request_context,
)
from runtime.context_manager import ContextManager
from runtime.models import Message

STAMP_RE = re.compile(r"^\d{6}_\d{6}$")


@pytest.fixture(autouse=True)
def _fresh_stamp_counter():
    """Keep the module-level stamp counter from leaking between tests."""
    reset_session_timestamp()
    yield
    reset_session_timestamp()


class FakeAgentManager:
    def __init__(self, agents):
        self.agents = {agent["agent_id"]: agent for agent in agents}

    def get(self, key):
        for agent in self.agents.values():
            if agent.get("nickname") == key:
                return agent
        return self.agents.get(key)


class RecordingRuntime:
    """Answers with a marker naming the sub-session it was asked under.

    Cross-wired persistence shows up as a reply that names a *different*
    session, which is what these tests look for.
    """

    def __init__(self):
        self.session_ids = []

    def infer_stream(self, request, cancel_event=None, on_round_complete=None,
                     on_context_overflow=None):
        session_id = getattr(_thread_local, "session_id", None)
        self.session_ids.append(session_id)
        yield Message(role="assistant", content=f"answer for {session_id}")


def _agent(agent_id, nickname):
    return {
        "agent_id": agent_id,
        "nickname": nickname,
        "model_id": "m",
        "tool_ids": [],
        "system_prompt": "",
    }


# ---------------------------------------------------------------------------
# session_timestamp()
# ---------------------------------------------------------------------------

def test_burst_of_stamps_never_repeats_a_value():
    """30 ids asked for back to back are 30 distinct values."""
    stamps = [session_timestamp() for _ in range(30)]
    assert len(set(stamps)) == 30
    assert all(STAMP_RE.match(stamp) for stamp in stamps)
    assert stamps == sorted(stamps)


def test_concurrent_stamps_never_repeat_a_value():
    """A fan-out allocates ids from several threads at once."""
    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(max_workers=16) as executor:
        futures = [executor.submit(session_timestamp) for _ in range(128)]
        stamps = [future.result() for future in futures]

    assert len(set(stamps)) == len(stamps)
    assert all(STAMP_RE.match(stamp) for stamp in stamps)


def test_stamps_advance_one_second_at_a_time_under_a_frozen_clock(monkeypatch):
    """Same-second calls get consecutive seconds, not a widened name."""
    frozen = datetime.datetime(2026, 12, 1, 17, 37, 13)
    monkeypatch.setattr(
        common, "datetime",
        types.SimpleNamespace(
            datetime=types.SimpleNamespace(now=lambda: frozen),
            timedelta=datetime.timedelta,
        ),
    )
    assert [session_timestamp() for _ in range(3)] == [
        "261201_173713", "261201_173714", "261201_173715",
    ]


def test_drift_is_given_back_once_wall_time_catches_up(monkeypatch):
    """Borrowed future seconds are bounded, not accumulated."""
    moments = [
        datetime.datetime(2026, 12, 1, 12, 0, 0),
        datetime.datetime(2026, 12, 1, 12, 0, 0),   # borrows +1s
        datetime.datetime(2026, 12, 1, 12, 5, 0),   # real clock overtakes
    ]
    cursor = iter(moments)
    monkeypatch.setattr(
        common, "datetime",
        types.SimpleNamespace(
            datetime=types.SimpleNamespace(now=lambda: next(cursor)),
            timedelta=datetime.timedelta,
        ),
    )
    stamps = [session_timestamp() for _ in moments]
    assert stamps == ["261201_120000", "261201_120001", "261201_120500"]


# ---------------------------------------------------------------------------
# Sub-session directory reservation
# ---------------------------------------------------------------------------

def test_allocate_sub_session_id_creates_a_directory_per_call(tmp_path):
    cm = ContextManager(infer_fn=lambda req: None, chats_dir=str(tmp_path))
    parent = cm.create_session()

    ids = [
        _allocate_sub_session_id(
            cm, parent, lambda ts: f"{parent}-sub_{ts}",
        )
        for _ in range(3)
    ]

    assert len(set(ids)) == 3
    for sub_id in ids:
        short = sub_id[len(parent) + 1:]
        assert os.path.isdir(os.path.join(str(tmp_path), parent, short))


def test_allocate_sub_session_id_retries_onto_the_next_second(tmp_path, monkeypatch):
    """A directory that is already taken is stepped over, never reused."""
    cm = ContextManager(infer_fn=lambda req: None, chats_dir=str(tmp_path))
    parent = cm.create_session()
    os.makedirs(os.path.join(str(tmp_path), parent, "sub_261201_120000"))

    stamps = iter(["261201_120000", "261201_120001"])
    monkeypatch.setattr(
        "runtime.builtin_tools_agent.session_timestamp", lambda: next(stamps),
    )
    sub_id = _allocate_sub_session_id(cm, parent, lambda ts: f"{parent}-sub_{ts}")

    assert sub_id == f"{parent}-sub_261201_120001"
    assert os.path.isdir(os.path.join(str(tmp_path), parent, "sub_261201_120001"))


def test_allocate_sub_session_id_refuses_to_share_a_directory(tmp_path, monkeypatch):
    """Giving up out loud beats sharing a conversation with someone else."""
    cm = ContextManager(infer_fn=lambda req: None, chats_dir=str(tmp_path))
    parent = cm.create_session()
    os.makedirs(os.path.join(str(tmp_path), parent, "sub_261201_120000"))
    monkeypatch.setattr(
        "runtime.builtin_tools_agent.session_timestamp", lambda: "261201_120000",
    )

    with pytest.raises(OSError):
        _allocate_sub_session_id(cm, parent, lambda ts: f"{parent}-sub_{ts}")


def test_allocate_sub_session_id_keeps_nested_parents_nested(tmp_path):
    """A nested parent roots its children below itself, as persistence does."""
    cm = ContextManager(infer_fn=lambda req: None, chats_dir=str(tmp_path))
    parent = cm.create_session()
    nested = f"{parent}-talk_261201_120000_coder"

    sub_id = _allocate_sub_session_id(
        cm, nested, lambda ts: f"{nested}-talk_{ts}_reviewer",
    )

    short = sub_id[len(nested) + 1:]
    assert os.path.isdir(os.path.join(
        str(tmp_path), parent, "talk_261201_120000_coder", short,
    ))


# ---------------------------------------------------------------------------
# talk_to fan-out: the regression this all exists for
# ---------------------------------------------------------------------------

def _talk_to_setup(tmp_path, runtime):
    cm = ContextManager(infer_fn=lambda req: None, chats_dir=str(tmp_path))
    parent = cm.create_session()
    set_request_context(
        agent_manager=FakeAgentManager([_agent("coder", "Coder")]),
        agent_id="caller",
        context_manager=cm,
        session_id=parent,
    )
    return cm, parent


def _read_turns(tmp_path, parent, short):
    path = os.path.join(str(tmp_path), parent, short, "conversation.json")
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)["messages"]


def test_same_target_named_three_times_gets_three_conversations(tmp_path):
    runtime = RecordingRuntime()
    _cm, parent = _talk_to_setup(tmp_path, runtime)
    talk_to = _make_talk_to_fn(runtime, _thread_local)
    try:
        output = talk_to(["Coder", "Coder", "Coder"], "same question")
    finally:
        clear_request_context(list(_thread_local.__dict__.keys()))

    # Three sub-agents, three distinct sessions.
    assert len(runtime.session_ids) == 3
    assert len(set(runtime.session_ids)) == 3

    # Three results in the reply, none of them a copy of another.
    lines = [line for line in output.splitlines() if line.strip()]
    assert len(lines) == 3
    answers = [line.split("answer for ")[1] for line in lines]
    assert len(set(answers)) == 3
    assert set(answers) == set(runtime.session_ids)

    # Each sub-session's file holds only its own turns: the marker inside every
    # assistant turn names the session that file belongs to, and no other.
    shorts = [sid[len(parent) + 1:] for sid in runtime.session_ids]
    assert sorted(shorts) == sorted(
        name for name in os.listdir(os.path.join(str(tmp_path), parent))
        if name.startswith("talk_")
    )
    for short in shorts:
        full = f"{parent}-{short}"
        turns = _read_turns(tmp_path, parent, short)
        assistant = [t for t in turns if t.get("role") == "assistant"]
        assert assistant, f"no assistant turn persisted in {short}"
        for turn in assistant:
            text = json.dumps(turn, ensure_ascii=False)
            assert full in text
            for other in runtime.session_ids:
                if other != full:
                    assert other not in text


def test_results_stay_in_argument_position_when_one_target_is_missing(tmp_path):
    """Ordering is per argument slot, so a duplicate target cannot displace it."""
    runtime = RecordingRuntime()
    _cm, _parent = _talk_to_setup(tmp_path, runtime)
    talk_to = _make_talk_to_fn(runtime, _thread_local)
    try:
        output = talk_to(["Coder", "Ghost", "Coder"], "question")
    finally:
        clear_request_context(list(_thread_local.__dict__.keys()))

    lines = [line for line in output.splitlines() if line.strip()]
    assert len(lines) == 3
    assert "does not exist" in lines[1]
    assert lines[0].startswith("**Coder**") and lines[2].startswith("**Coder**")
    assert lines[0] != lines[2]
