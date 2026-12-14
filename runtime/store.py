"""The mechanics that the JSON-document stores kept re-implementing.

Two shapes were copied around the package:

  - a document store's file access - "one JSON object per file": read it back
    tolerantly, write it atomically, remove it idempotently. ``label_store`` and
    ``workspace_store`` each carried a byte-identical copy of all three;
  - the label inverted index (``label -> {item_id: None}``) that the four labelled
    stores (models, tools, agents, prompt templates) each maintained with their own
    copy of the same three methods.

Only the mechanics live here. The file layout, the key encoding, the document schema
and the ownership of the index stay with whichever store owns them: nothing in this
module knows what a label means or where any store keeps its files.
"""

from __future__ import annotations

import json
import logging
import os
from typing import Iterator, Optional

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# One JSON object per file
# ---------------------------------------------------------------------------


def read_json_object(path: str) -> Optional[dict]:
    """Return the JSON object stored at *path*, or None when there isn't one.

    A missing, unreadable or non-object document is an ordinary state here - another
    process may have removed it, or it was written by an older release - so it degrades
    to None instead of raising into the caller's request.
    """
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def write_json_object(path: str, doc: dict) -> str:
    """Write *doc* to *path* through one ``.tmp`` hop and return the path.

    ``os.replace`` is the point: a concurrent reader sees either the previous document
    or the new one, never a half-written file.
    """
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(doc, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
    os.replace(tmp, path)
    return path


def delete_json_object(path: str) -> bool:
    """Remove the document at *path*. A missing file counts as done (idempotent)."""
    try:
        os.remove(path)
        return True
    except FileNotFoundError:
        return False
    except OSError as exc:
        logger.warning("failed to delete %s: %s", path, exc)
        return False


# ---------------------------------------------------------------------------
# The label index every labelled store keeps
# ---------------------------------------------------------------------------


class LabelIndexMixin:
    """Keep a store's ``label -> {item_id: None}`` index in step with its items.

    The model, tool, agent and prompt-template stores each carried their own copy of
    these three methods. A store keeps its own ``_labels_index`` dict - callers and
    tests that read it directly are unaffected - and supplies ``_labelled_items()``;
    the rules for keeping the index consistent exist once, here.

    The value is a dict rather than a set on purpose: its insertion order is what makes
    "the first item carrying this label" deterministic.
    """

    def _index_labels(self, item_id: str, labels: list) -> None:
        """Add an item's labels to the index."""
        for label in labels:
            if label not in self._labels_index:
                self._labels_index[label] = {}
            self._labels_index[label][item_id] = None

    def _unindex_labels(self, item_id: str, labels: list) -> None:
        """Remove an item's labels from the index."""
        for label in labels:
            ids = self._labels_index.get(label)
            if ids is not None:
                ids.pop(item_id, None)
                if not ids:
                    del self._labels_index[label]

    def _rebuild_labels_index(self) -> None:
        """Rebuild the entire labels index from current items."""
        self._labels_index.clear()
        for item_id, labels in self._labelled_items():
            self._index_labels(item_id, labels)

    def _labelled_items(self) -> Iterator[tuple]:
        """Yield ``(item_id, labels)`` for every item this store holds."""
        raise NotImplementedError
