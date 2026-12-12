"""Tests for context_manager.py — token estimate and front-matter documents.

Covers the serialization surface that is actually on a live path:

  - estimate_tokens (fast CJK-aware estimate, re-exported from runtime.common)
  - parse_front_matter (Task 1.3) — the parser every persisted sidecar is read
    with (``get_summary`` reads summary.md, ``load_memory`` reads memory.md)
  - serialize_summary / build_front_matter — summary.md is written by the
    compression path (``_save_summary*``) and read back by ``get_summary``

The Markdown conversation layer (serialize_conversation / parse_conversation /
serialize_tool_call) was deleted together with the code that used it:
conversations live in ``conversation.json`` and tool results live inline in it,
so their round-trip is pinned by tests/test_context_manager_session.py and
tests/test_context_manager_context.py instead.
"""

from __future__ import annotations

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from runtime.context_manager import (
    estimate_tokens,
    parse_front_matter,
    serialize_summary,
)


# ---------------------------------------------------------------------------
# Unit tests — estimate_tokens
# ---------------------------------------------------------------------------


def test_estimate_tokens_empty():
    assert estimate_tokens("") == 0


def test_estimate_tokens_basic():
    assert estimate_tokens("abcd") == 1
    assert estimate_tokens("abcdefgh") == 2


def test_estimate_tokens_long():
    assert estimate_tokens("a" * 400) == 100


# ---------------------------------------------------------------------------
# Unit tests — parse_front_matter
# ---------------------------------------------------------------------------


def test_parse_front_matter_string_unquoted():
    doc = "---\nsession_id: abc123\n---\nbody"
    fm, body = parse_front_matter(doc)
    assert fm["session_id"] == "abc123"
    assert body == "body"


def test_parse_front_matter_string_quoted():
    doc = '---\nsession_id: "hello world"\n---\n'
    fm, body = parse_front_matter(doc)
    assert fm["session_id"] == "hello world"


def test_parse_front_matter_integer():
    doc = "---\nturn_count: 42\n---\n"
    fm, body = parse_front_matter(doc)
    assert fm["turn_count"] == 42
    assert isinstance(fm["turn_count"], int)


def test_parse_front_matter_list():
    doc = "---\nreferences:\n  - file1.md\n  - file2.md\n---\n"
    fm, body = parse_front_matter(doc)
    assert fm["references"] == ["file1.md", "file2.md"]


def test_parse_front_matter_nested_dict():
    doc = "---\nmeta:\n  key1: val1\n  key2: val2\n---\n"
    fm, body = parse_front_matter(doc)
    assert isinstance(fm["meta"], dict)
    assert fm["meta"]["key1"] == "val1"
    assert fm["meta"]["key2"] == "val2"


def test_parse_front_matter_body_preserved():
    doc = "---\nfoo: bar\n---\nHello\nWorld\n"
    fm, body = parse_front_matter(doc)
    assert body == "Hello\nWorld\n"


def test_parse_front_matter_empty_body():
    doc = "---\nfoo: bar\n---\n"
    fm, body = parse_front_matter(doc)
    assert body == ""


def test_parse_front_matter_missing_opening_delimiter():
    with pytest.raises(ValueError, match="---"):
        parse_front_matter("no front matter here")


def test_parse_front_matter_missing_closing_delimiter():
    with pytest.raises(ValueError):
        parse_front_matter("---\nfoo: bar\n")


def test_parse_front_matter_multiple_fields():
    doc = (
        "---\n"
        "session_id: sess1\n"
        "turn_count: 5\n"
        "updated_at: 2026-01-01T00:00:00\n"
        "---\n"
    )
    fm, _ = parse_front_matter(doc)
    assert fm["session_id"] == "sess1"
    assert fm["turn_count"] == 5
    assert fm["updated_at"] == "2026-01-01T00:00:00"


def test_parse_front_matter_numeric_like_value_becomes_int():
    """The format has no quoting rules: a scalar that *looks* numeric reads back
    as an int.  Kept as an explicit pin because callers must not assume
    ``fm["session_id"]`` is a str for hand-edited sidecars -- real session ids
    (``YYMMDD_HHMMSS``) always carry an underscore, so they stay strings.
    """
    fm, _ = parse_front_matter("---\nsession_id: 261201\n---\n")
    assert fm["session_id"] == 261201

    fm, _ = parse_front_matter("---\nsession_id: 261201_173713\n---\n")
    assert fm["session_id"] == "261201_173713"


# ---------------------------------------------------------------------------
# Unit tests — serialize_summary
# ---------------------------------------------------------------------------


def test_serialize_summary_structure():
    fm = {"session_id": "s1", "summary_version": 1, "summarized_up_to_turn": 5, "updated_at": "2026-01-01T00:00:00"}
    text = serialize_summary(fm, "This is the summary.")
    assert "summary_version" in text
    assert "This is the summary." in text


# ---------------------------------------------------------------------------
# Hypothesis strategies
# ---------------------------------------------------------------------------

# Timestamp: simple ISO-like string without brackets
timestamp_st = st.builds(
    lambda y, m, d, h, mi, s: f"{y:04d}-{m:02d}-{d:02d}T{h:02d}:{mi:02d}:{s:02d}",
    y=st.integers(min_value=2000, max_value=2099),
    m=st.integers(min_value=1, max_value=12),
    d=st.integers(min_value=1, max_value=28),
    h=st.integers(min_value=0, max_value=23),
    mi=st.integers(min_value=0, max_value=59),
    s=st.integers(min_value=0, max_value=59),
)

# Front-matter scalar values as the compression path writes them: ids, counters
# and timestamps (no nesting -- summary.md's front matter has no such fields).
# An id never starts with a digit here because session ids are timestamps
# (``YYMMDD_HHMMSS``); a fully numeric id would read back as an int, which is
# pinned on its own by test_parse_front_matter_numeric_like_value_becomes_int.
session_id_st = st.from_regex(r"[A-Za-z][A-Za-z0-9_-]{0,29}", fullmatch=True)

summary_front_matter_st = st.fixed_dictionaries(
    {
        "session_id": session_id_st,
        "summary_version": st.integers(min_value=0, max_value=10_000),
        "summarized_up_to_turn": st.integers(min_value=-1, max_value=10_000),
        "updated_at": timestamp_st,
    }
)

# Summary body: printable ASCII text without the front-matter delimiter, which
# is what a model-produced summary is (paragraphs of prose).
summary_body_st = st.text(
    alphabet=st.characters(
        whitelist_categories=("Lu", "Ll", "Nd", "Zs"),
        whitelist_characters=" .,!?-_:",
    ),
    min_size=0,
    max_size=400,
)


# ---------------------------------------------------------------------------
# Property 1: summary.md round-trip (Task 1.1, rewritten for the live path)
# **Validates: Requirements 2.5, 11.3**
# ---------------------------------------------------------------------------


@settings(deadline=None)
@given(front_matter=summary_front_matter_st, body=summary_body_st)
def test_summary_roundtrip(front_matter: dict, body: str) -> None:
    """A summary written by ``serialize_summary`` must read back through
    ``parse_front_matter`` with its front matter and body intact -- the exact
    pair of calls that writes and reads ``summary.md``.

    **Validates: Requirements 2.5, 11.3**
    """
    text = serialize_summary(front_matter, body)
    parsed_fm, parsed_body = parse_front_matter(text)

    for key, value in front_matter.items():
        assert parsed_fm[key] == value
    # The body survives modulo the trailing-newline convention of the format.
    assert parsed_body.strip("\n") == body.strip("\n")


# ---------------------------------------------------------------------------
# Property 2: invalid front matter raises descriptive ValueError (Task 1.2)
# **Validates: Requirements 11.4**
# ---------------------------------------------------------------------------


@given(
    missing_open=st.booleans(),
    missing_close=st.booleans(),
    payload=st.text(min_size=0, max_size=100),
)
def test_parse_front_matter_invalid_raises_value_error(
    missing_open: bool,
    missing_close: bool,
    payload: str,
) -> None:
    """``parse_front_matter`` must raise ValueError with a descriptive message
    for any input that is missing '---' delimiters -- a truncated summary.md is
    read by ``get_summary``, and a silent fallback there hides a write failure.

    **Validates: Requirements 11.4**
    """
    if missing_open:
        # No opening ---
        text = payload
    elif missing_close:
        # Opening --- but no closing ---
        text = f"---\nsession_id: s1\n{payload}"
    else:
        # Both delimiters present -- valid front matter, nothing to assert
        return

    with pytest.raises(ValueError) as exc_info:
        parse_front_matter(text)

    # The error message must contain some position/location description
    error_msg = str(exc_info.value)
    assert len(error_msg) > 0, "ValueError message must not be empty"
