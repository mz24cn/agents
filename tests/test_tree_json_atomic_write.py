"""The one tree.json writer.

tree.json is rewritten by two modules -- ``category_tree_builder`` (rebuild /
refresh) and ``session_manager`` (mount, unmount, terminal-layer edits) -- and
each session_manager edit used to carry its own copy of the staged-write block.
These tests pin what those copies produced, so the shared implementation cannot
drift away from what existing installs already hold on disk:

  * byte-identical output (indent=2, non-ASCII unescaped, trailing newline),
  * the staged ``.tree.*.tmp`` file is never left beside the tree,
  * a write that cannot be published leaves the previous tree readable.
"""

from __future__ import annotations

import json
from unittest.mock import patch

from runtime import common
from runtime.session_manager import SessionManager

DOC = {
    "version": 1,
    "experimental": True,
    "tree": [
        {
            "id": 1,
            "name": "主题",
            "type": "category",
            "children": [
                {
                    "id": 2,
                    "name": "子主题",
                    "type": "category",
                    "children": ["会话甲", "session-b"],
                }
            ],
        }
    ],
}


def test_both_writers_emit_the_same_bytes(tmp_path) -> None:
    """A tree saved through ``SessionManager.save_category_tree`` and one written
    by the shared writer are the same bytes, and those bytes are the format the
    rebuild path has always produced: pretty-printed, non-ASCII unescaped, one
    trailing newline, and no leftover staging file."""
    manager = SessionManager(str(tmp_path))
    assert manager.save_category_tree(DOC) is True
    via_manager = (tmp_path / "tree.json").read_bytes()

    common.atomic_write_tree_json(tmp_path / "other.json", DOC)
    via_shared = (tmp_path / "other.json").read_bytes()

    assert via_manager == via_shared
    assert via_manager == (
        json.dumps(DOC, ensure_ascii=False, indent=2) + "\n"
    ).encode("utf-8")
    assert "主题" in via_manager.decode("utf-8"), "CJK must not be escaped"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["other.json", "tree.json"]


def test_a_write_that_cannot_be_published_keeps_the_previous_tree(tmp_path) -> None:
    """The document is staged and only then moved into place: if the move fails,
    the operation says so, the old tree.json is still the one on disk (not a
    truncated one), and the staged file is cleaned up."""
    manager = SessionManager(str(tmp_path))
    assert manager.save_category_tree(DOC) is True
    before = (tmp_path / "tree.json").read_bytes()

    def refuse(src: str, dst: str) -> None:
        raise OSError("replace refused")

    with patch("runtime.common.os.replace", side_effect=refuse):
        emptied = {"version": 1, "experimental": True, "tree": []}
        assert manager.save_category_tree(emptied) is False

    assert (tmp_path / "tree.json").read_bytes() == before
    assert manager.get_category_tree()["tree"], "the old tree must still be readable"
    # No ".tree.*.tmp" litter next to the tree.
    assert [p.name for p in tmp_path.iterdir()] == ["tree.json"]
