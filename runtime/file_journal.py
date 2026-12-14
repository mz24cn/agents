"""The file journal: what one turn changed, and how to put it back.

Extracted verbatim from ``runtime.context_manager``, whose remaining bulk is
inference context (turn merging, token accounting, compression).  The journal is
a different thing: a per-turn manifest of file changes under
``<session_dir>/file_journals/<turn_key>/``, the before/after blobs (gzipped
files or git refs), and the operations on top of them -- undo one turn, revoke a
whole session's changes, diff a turn, list a session's journals.

It lives on its own because the tool layer owns two of those operations:
``edit_file`` / ``write_file`` record into it, and ``undo`` is a built-in tool.
Importing it used to mean importing the inference context manager (4.4k lines of
session history and compression) into any process that only wants to run tools.

Nothing here imports ``runtime.context_manager``; the session id / session dir /
workspace come in as arguments, so a bare executor process can journal and undo
without a session manager (it only needs ``session_dir`` in its request context).

Importers name this module directly.  ``runtime.context_manager`` imports only the
two helpers its own session-history code calls, so the journal has one home and the
tool layer reaches it without pulling inference-context machinery in.
"""

from __future__ import annotations

import datetime
import difflib
import gzip
import hashlib
import json
import logging
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from typing import Optional

if sys.platform != "win32":
    import fcntl

from runtime.common import (
    SYSTEM_ENCODING,
    atomic_write_json as _journal_atomic_write_json,
    parse_iso_timestamp as _journal_parse_ts,
    safe_rel_path as _journal_safe_rel_path,
    sha256_bytes as _journal_sha256,
    utc_now_iso as _journal_now_iso,
)

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# File journal: manifests, blobs, undo, revoke, diffs
# ---------------------------------------------------------------------------


def _journal_normalize_label(raw: object) -> str:
    """Normalise a manifest path label.

    In addition to workspace-relative labels, absolute labels for the
    permitted ``/tmp`` scratch area are accepted (same rule as
    ``builtin_tools_coding._validate_path``).
    """
    label = str(raw).replace("\\", "/")
    if os.path.isabs(label):
        root = os.path.realpath("/tmp")
        resolved = os.path.realpath(label)
        if not (resolved == root or resolved.startswith(root + os.sep)):
            raise ValueError(f"Unsafe journal path: {label}")
        return label
    return _journal_safe_rel_path(label)


def _journal_resolve_workspace_path(workspace: str, rel_path: str) -> str:
    label = _journal_normalize_label(rel_path)
    if os.path.isabs(label):
        # Absolute labels point at the /tmp scratch area, not the workspace.
        return os.path.realpath(label)
    root = os.path.realpath(workspace)
    resolved = os.path.realpath(os.path.join(root, label))
    if not (resolved == root or resolved.startswith(root + os.sep)):
        raise ValueError(f"Journal path escapes workspace: {label}")
    return resolved


def _read_journal_sidecar(journal_dir: str, blob_ref: dict) -> bytes:
    rel_file = _journal_safe_rel_path(blob_ref.get("file", ""))
    blob_path = os.path.realpath(os.path.join(journal_dir, rel_file))
    root = os.path.realpath(journal_dir)
    if not (blob_path == root or blob_path.startswith(root + os.sep)):
        raise ValueError(f"Journal blob escapes journal directory: {rel_file}")
    with open(blob_path, "rb") as fh:
        raw = gzip.decompress(fh.read())
    expected_sha = blob_ref.get("sha256")
    if expected_sha and _journal_sha256(raw) != expected_sha:
        raise ValueError("Journal sidecar sha256 mismatch")
    return raw


def _read_journal_git_blob(blob_ref: dict, workspace: str) -> bytes:
    oid = blob_ref.get("oid")
    if not oid:
        raise ValueError("Git journal blob is missing oid")
    result = subprocess.run(
        ["git", "cat-file", "-p", oid],
        cwd=workspace,
        capture_output=True,
        text=False,
    )
    if result.returncode != 0:
        raise ValueError((result.stderr or b"").decode("utf-8", errors="replace") or "Could not read git blob")
    raw = result.stdout or b""
    expected_sha = blob_ref.get("sha256")
    if expected_sha and _journal_sha256(raw) != expected_sha:
        raise ValueError("Git journal blob sha256 mismatch")
    return raw


def _read_journal_blob(blob_ref: dict, workspace: str, journal_dir: str) -> bytes:
    store = blob_ref.get("store")
    if store == "sidecar":
        return _read_journal_sidecar(journal_dir, blob_ref)
    if store == "git":
        return _read_journal_git_blob(blob_ref, workspace)
    raise ValueError(f"Unsupported journal blob store: {store}")


def materialize_blob(blob_ref: dict, target_path: str, workspace: str, journal_dir: str) -> None:
    parent = os.path.dirname(target_path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    try:
        os.unlink(target_path)
    except FileNotFoundError:
        pass
    if not blob_ref.get("exists"):
        return
    raw = _read_journal_blob(blob_ref, workspace, journal_dir)
    if blob_ref.get("is_symlink"):
        os.symlink(raw.decode("utf-8", errors="surrogateescape"), target_path)
        uid, gid = blob_ref.get("uid"), blob_ref.get("gid")
        if uid is not None and gid is not None:
            try:
                os.lchown(target_path, uid, gid)
            except (OSError, AttributeError):
                pass
        return
    fd, tmp_path = tempfile.mkstemp(dir=parent or None)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(raw)
        os.replace(tmp_path, target_path)
        tmp_path = ""
        file_mode = blob_ref.get("file_mode")
        if file_mode is None:
            file_mode = 0o755 if blob_ref.get("mode") == "100755" else 0o644
        os.chmod(target_path, file_mode)
        uid, gid = blob_ref.get("uid"), blob_ref.get("gid")
        if uid is not None and gid is not None:
            try:
                os.chown(target_path, uid, gid)
            except (OSError, AttributeError):
                pass
    finally:
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except FileNotFoundError:
                pass


def _current_file_matches(path: str, expected: dict) -> bool:
    if not expected.get("exists"):
        return not os.path.exists(path) and not os.path.islink(path)
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return False
    if bool(expected.get("is_symlink")) != stat.S_ISLNK(st.st_mode):
        return False
    if expected.get("is_symlink"):
        try:
            raw = os.readlink(path).encode("utf-8", errors="surrogateescape")
        except OSError:
            return False
    else:
        try:
            with open(path, "rb") as fh:
                raw = fh.read()
        except OSError:
            return False
    expected_sha = expected.get("sha256")
    return not expected_sha or _journal_sha256(raw) == expected_sha


def _restore_journal_baseline(path: str, baseline: dict, workspace: str, journal_dir: str) -> None:
    if not baseline.get("exists"):
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass
        return
    materialize_blob(baseline, path, workspace, journal_dir)


def _journal_manifest_sort_key(item: tuple[str, dict]) -> datetime.datetime:
    manifest = item[1]
    parsed = _journal_parse_ts(manifest.get("timestamp"))
    if parsed is not None:
        return parsed
    turn_key = str(manifest.get("turn_key", ""))
    try:
        return datetime.datetime.strptime(turn_key, "%y%m%d_%H%M%S")
    except ValueError:
        return datetime.datetime.min


def _iter_journal_manifests(session_dir: str) -> list[tuple[str, dict]]:
    root = Path(session_dir)
    if not root.exists():
        return []
    manifests: list[tuple[str, dict]] = []
    for path in root.glob("**/file_journals/*/manifest.json"):
        try:
            with open(path, "r", encoding="utf-8") as fh:
                manifest = json.load(fh)
            manifests.append((str(path), manifest))
        except (OSError, ValueError):
            continue
    manifests.sort(key=_journal_manifest_sort_key)
    return manifests


def _manifest_belongs_to_session(manifest: dict, session_id: Optional[str]) -> bool:
    if not session_id:
        return True
    manifest_session = str(manifest.get("session_id") or "")
    return manifest_session == session_id or manifest_session.startswith(f"{session_id}-sub_")


def _manifest_has_file_changes(manifest: dict) -> bool:
    files = manifest.get("files")
    if not isinstance(files, dict):
        return False
    return any(isinstance(entry, dict) and "baseline" in entry and "after" in entry for entry in files.values())


def _manifest_workspace(manifest: dict, fallback: str) -> str:
    """Workspace root a journal turn was taken in.

    The manifest is authoritative: it was written by the process that made the
    change, bound to the workspace that request was running in.  *fallback*
    (session meta, or the process default) is only consulted for manifests
    written before the field existed -- reading it first is what sent an
    unrelated-workspace session's revoke into the process default root.
    """
    recorded = str((manifest or {}).get("workspace") or "").strip()
    if not recorded:
        return str(fallback or "")
    return os.path.realpath(recorded)


def _recorded_workspace_in_data(data: dict, timestamp: Optional[str] = None) -> str:
    """Workspace recorded inside a parsed ``conversation.json`` payload.

    Prefers the request-context snapshot on the user turn *timestamp* (a
    session can switch workspace between turns), then the session-level
    ``meta.workspace``.  Returns "" when neither records one.
    """
    if not isinstance(data, dict):
        return ""
    if timestamp:
        for msg in data.get("messages") or []:
            if not isinstance(msg, dict) or msg.get("role") != "user":
                continue
            if msg.get("timestamp") != timestamp:
                continue
            turn_meta = msg.get("meta")
            if isinstance(turn_meta, dict) and turn_meta.get("workspace"):
                return str(turn_meta["workspace"])
    meta = data.get("meta")
    if isinstance(meta, dict) and meta.get("workspace"):
        return str(meta["workspace"])
    return ""


def session_recorded_workspace(session_dir: str, timestamp: Optional[str] = None) -> str:
    """Workspace a session recorded for itself, read from its own session dir.

    Used by API paths that never bind a workspace to the request thread (a
    revoke carries no workspace of its own), so the session's on-disk record
    beats the process default.  Returns "" when the session records none.
    """
    conv_path = os.path.join(session_dir, "conversation.json")
    try:
        with open(conv_path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return ""
    return _recorded_workspace_in_data(data, timestamp)


def _restore_file_plan(
    workspace: str,
    restore_plan: "dict[tuple[str, str], dict]",
    force: bool = False,
) -> dict:
    """Restore every entry of *restore_plan*, which may span several roots.

    *restore_plan* is keyed by ``(workspace_root, path_label)``: one revoke can
    cover turns taken in different workspaces (a session may switch workspace
    mid-session), and the same label under two roots names two different files.
    Each entry's ``"workspace"`` is the root to write to; *workspace* is only
    the fallback for entries built from legacy manifests without one.

    Refuses with ``JournalWorkspaceMismatch`` -- regardless of *force* -- when a
    root the plan needs is not a directory here.  Forcing that would create the
    missing tree and drop the session's files into an unrelated location, and
    the very next revoke would no longer find them.
    """
    needed_roots: list[str] = []
    for (root, rel_path), item in restore_plan.items():
        item_root = str(item.get("workspace") or root or workspace or "")
        if os.path.isabs(_journal_normalize_label(rel_path)):
            # Absolute labels point at the /tmp scratch area, not the root.
            continue
        if item_root and item_root not in needed_roots:
            needed_roots.append(item_root)
    missing_roots = [root for root in needed_roots if not os.path.isdir(root)]
    if missing_roots:
        unreadable = [
            rel_path
            for (root, rel_path), item in restore_plan.items()
            if str(item.get("workspace") or root or workspace or "") in missing_roots
        ]
        return {
            "error": "JournalWorkspaceMismatch",
            "message": (
                "Journal workspace is not available on this server: "
                + ", ".join(missing_roots)
            ),
            "workspaces": missing_roots,
            "checked_workspaces": needed_roots,
            "files": unreadable,
            "can_force": False,
        }

    conflicts: list[str] = []
    for (root, rel_path), item in restore_plan.items():
        item_root = str(item.get("workspace") or root or workspace or "")
        target_path = _journal_resolve_workspace_path(item_root, rel_path)
        if not _current_file_matches(target_path, item["expected_current"]):
            if rel_path not in conflicts:
                conflicts.append(rel_path)
    if conflicts and not force:
        return {
            "error": "JournalConflict",
            "message": "Current files do not match journal after-state",
            "files": conflicts,
            "checked_workspaces": needed_roots,
        }

    restored_files: list[str] = []
    for (root, rel_path), item in restore_plan.items():
        item_root = str(item.get("workspace") or root or workspace or "")
        target_path = _journal_resolve_workspace_path(item_root, rel_path)
        _restore_journal_baseline(target_path, item["baseline"], item_root, item["journal_dir"])
        restored_files.append(rel_path)
    return {"restored_files": restored_files}


def _move_journal_files_dir_to_undone(journal_dir: str) -> None:
    """Move a turn journal's sidecar blobs from files/ to undone_files/.

    The blobs are intentionally kept for inspection, but moving the directory
    makes it explicit that the corresponding workspace changes have already
    been reverted.
    """
    src_dir = os.path.join(journal_dir, "files")
    dst_dir = os.path.join(journal_dir, "undone_files")
    if not os.path.isdir(src_dir):
        return

    if not os.path.exists(dst_dir):
        os.replace(src_dir, dst_dir)
        return

    os.makedirs(dst_dir, exist_ok=True)
    for root, dirs, files in os.walk(src_dir, topdown=False):
        rel_root = os.path.relpath(root, src_dir)
        target_root = dst_dir if rel_root == "." else os.path.join(dst_dir, rel_root)
        os.makedirs(target_root, exist_ok=True)
        for name in files:
            os.replace(os.path.join(root, name), os.path.join(target_root, name))
        for name in dirs:
            try:
                os.rmdir(os.path.join(root, name))
            except OSError:
                pass
    try:
        os.rmdir(src_dir)
    except OSError:
        pass


def _rewrite_blob_refs_to_undone_files(value):
    if isinstance(value, dict):
        if value.get("store") == "sidecar" and isinstance(value.get("file"), str):
            file_ref = value["file"]
            if file_ref == "files" or file_ref.startswith("files/"):
                value["file"] = "undone_files" + file_ref[len("files"):]
        for child in value.values():
            _rewrite_blob_refs_to_undone_files(child)
    elif isinstance(value, list):
        for child in value:
            _rewrite_blob_refs_to_undone_files(child)


def _mark_manifest_file_changes_undone(manifest_path: str, manifest: dict) -> None:
    """Move active file-change records/blobs to undone markers.

    This is used after a journaled change is actually restored, whether via the
    explicit undo tool or via revoking a user message. keep_files revokes do not
    call this helper because no file restoration took place.
    """
    files = manifest.pop("files", None)
    if isinstance(files, dict):
        _rewrite_blob_refs_to_undone_files(files)
        manifest["undone_files"] = files
    _move_journal_files_dir_to_undone(os.path.dirname(manifest_path))


def undo_latest_file_journal_turn(
    workspace: str,
    session_dir: str,
    session_id: Optional[str] = None,
    force: bool = False,
) -> dict:
    manifests = [
        item for item in _iter_journal_manifests(session_dir)
        if _manifest_belongs_to_session(item[1], session_id)
        and not item[1].get("revoked")
        and not item[1].get("undone")
        and _manifest_has_file_changes(item[1])
    ]
    if not manifests:
        return {"error": "NoJournalToUndo", "message": "No file journal turn is available to undo"}

    manifest_path, manifest = manifests[-1]
    journal_dir = os.path.dirname(manifest_path)
    # Anchor to the workspace this turn was journaled in; the caller's
    # *workspace* only backs up manifests that predate the manifest field.
    manifest_ws = _manifest_workspace(manifest, workspace)
    if manifest_ws and workspace and manifest_ws != os.path.realpath(workspace or ""):
        logger.info(
            "undo: journal turn %s was taken in %s, not the caller's %s -- restoring there",
            manifest.get("turn_key"), manifest_ws, workspace,
        )
    restore_plan: "dict[tuple[str, str], dict]" = {}
    for rel_path, entry in manifest.get("files", {}).items():
        if not isinstance(entry, dict) or "baseline" not in entry or "after" not in entry:
            continue
        safe_rel = _journal_normalize_label(entry.get("path") or rel_path)
        restore_plan[(manifest_ws, safe_rel)] = {
            "baseline": entry["baseline"],
            "expected_current": entry["after"],
            "journal_dir": journal_dir,
            "workspace": manifest_ws,
        }
    if not restore_plan:
        return {"error": "NoJournalToUndo", "message": "No file changes were found in the latest journal turn"}

    result = _restore_file_plan(workspace, restore_plan, force=force)
    if result.get("error"):
        return result

    now = _journal_now_iso()
    manifest["undone"] = True
    manifest["undone_at"] = now
    _mark_manifest_file_changes_undone(manifest_path, manifest)
    manifest["updated_at"] = now
    _journal_atomic_write_json(manifest_path, manifest)
    return {
        "turn_key": manifest.get("turn_key"),
        "restored_files": result["restored_files"],
        "undone": True,
    }


def revoke_session_file_changes(
    workspace: str,
    session_dir: str,
    session_id: str,
    timestamp: str,
    force: bool = False,
    keep_files: bool = False,
) -> dict:
    threshold = _journal_parse_ts(timestamp)
    if threshold is None:
        return {"error": "InvalidTimestamp", "message": f"Invalid revoke timestamp: {timestamp}"}

    selected: list[tuple[str, dict]] = []
    for manifest_path, manifest in _iter_journal_manifests(session_dir):
        if manifest.get("revoked") or not _manifest_belongs_to_session(manifest, session_id):
            continue
        manifest_ts = _journal_parse_ts(manifest.get("timestamp"))
        if manifest_ts is None:
            continue
        if manifest_ts >= threshold and _manifest_has_file_changes(manifest):
            selected.append((manifest_path, manifest))

    if not selected:
        return {"skipped": True, "reason": "no_matching_file_journals", "restored_files": []}

    restore_plan: "dict[tuple[str, str], dict]" = {}
    for manifest_path, manifest in selected:
        journal_dir = os.path.dirname(manifest_path)
        # Each turn restores to the workspace it was taken in.  A session can
        # switch workspace mid-session, so one revoke legitimately spans
        # several roots -- and the process default is none of them.
        manifest_ws = _manifest_workspace(manifest, workspace)
        if manifest_ws and workspace and manifest_ws != os.path.realpath(workspace or ""):
            logger.info(
                "revoke: journal turn %s was taken in %s, not the caller's %s -- restoring there",
                manifest.get("turn_key"), manifest_ws, workspace,
            )
        for rel_path, entry in manifest.get("files", {}).items():
            if not isinstance(entry, dict) or "baseline" not in entry or "after" not in entry:
                continue
            safe_rel = _journal_normalize_label(entry.get("path") or rel_path)
            key = (manifest_ws, safe_rel)
            if key not in restore_plan:
                restore_plan[key] = {
                    "baseline": entry["baseline"],
                    "expected_current": entry["after"],
                    "journal_dir": journal_dir,
                    "workspace": manifest_ws,
                }
            else:
                restore_plan[key]["expected_current"] = entry["after"]

    if not restore_plan:
        return {"skipped": True, "reason": "no_file_changes", "restored_files": []}

    if keep_files:
        now = _journal_now_iso()
        revoked_turns: list[str] = []
        for manifest_path, manifest in selected:
            manifest["revoked"] = True
            manifest["revoked_at"] = now
            manifest["kept_files"] = True
            manifest["updated_at"] = now
            _journal_atomic_write_json(manifest_path, manifest)
            revoked_turns.append(str(manifest.get("turn_key")))
        return {
            "revoked": True,
            "revoked_turns": revoked_turns,
            "restored_files": [],
            "kept_files": True,
        }

    result = _restore_file_plan(workspace, restore_plan, force=force)
    if result.get("error"):
        return result

    now = _journal_now_iso()
    revoked_turns: list[str] = []
    for manifest_path, manifest in selected:
        manifest["revoked"] = True
        manifest["revoked_at"] = now
        _mark_manifest_file_changes_undone(manifest_path, manifest)
        manifest["updated_at"] = now
        _journal_atomic_write_json(manifest_path, manifest)
        revoked_turns.append(str(manifest.get("turn_key")))

    return {
        "revoked": True,
        "revoked_turns": revoked_turns,
        "restored_files": result["restored_files"],
    }


def _diff_bytes(before: bytes, after: bytes, before_name: str, after_name: str) -> str:
    before_lines = before.decode("utf-8", errors="replace").splitlines(keepends=True)
    after_lines = after.decode("utf-8", errors="replace").splitlines(keepends=True)
    return "".join(difflib.unified_diff(before_lines, after_lines, fromfile=before_name, tofile=after_name))


def _journal_dirs(session_dir: str) -> list[str]:
    """Return ``file_journals`` directory paths for *session_dir* and its sub-sessions."""
    dirs: list[str] = []
    parent = os.path.join(session_dir, "file_journals")
    if os.path.isdir(parent):
        dirs.append(parent)
    try:
        for entry in os.listdir(session_dir):
            # ``delegate`` uses sub_* and ``talk_to`` uses talk_* child
            # conversation directories.  New code journals nested changes on
            # the parent turn, but scan both forms for backward compatibility.
            if (entry.startswith(("sub_", "talk_"))
                    and os.path.isdir(os.path.join(session_dir, entry))):
                sub = os.path.join(session_dir, entry, "file_journals")
                if os.path.isdir(sub):
                    dirs.append(sub)
    except OSError:
        pass
    return dirs


def diff_journal_turn(session_dir: str, turn_key: str) -> str:
    # Search parent and sub-session directories for the journal turn
    manifest_path = None
    for journals_dir in _journal_dirs(session_dir):
        candidate = os.path.join(journals_dir, turn_key, "manifest.json")
        if os.path.isfile(candidate):
            manifest_path = candidate
            break
    if manifest_path is None:
        # Legacy fallback
        manifest_path = os.path.join(session_dir, "file_journals", turn_key, "manifest.json")
    if not os.path.isfile(manifest_path):
        return ""
    with open(manifest_path, "r", encoding="utf-8") as fh:
        manifest = json.load(fh)
    journal_dir = os.path.dirname(manifest_path)
    workspace = manifest.get("workspace") or os.getcwd()
    chunks: list[str] = []
    for rel_path, entry in manifest.get("files", {}).items():
        if not isinstance(entry, dict) or "baseline" not in entry or "after" not in entry:
            continue
        before = b"" if not entry["baseline"].get("exists") else _read_journal_blob(entry["baseline"], workspace, journal_dir)
        after = b"" if not entry["after"].get("exists") else _read_journal_blob(entry["after"], workspace, journal_dir)
        chunks.append(_diff_bytes(before, after, f"a/{rel_path}", f"b/{rel_path}"))
    return "".join(chunks)


def diff_journal_session(session_dir: str) -> str:
    chunks: list[str] = []
    for _manifest_path, manifest in _iter_journal_manifests(session_dir):
        turn_key = manifest.get("turn_key")
        if turn_key:
            chunks.append(diff_journal_turn(session_dir, str(turn_key)))
    return "".join(chunks)


def get_file_journals_list(session_dir: str) -> list[str]:
    """Return ISO timestamps of turns that have a file journal manifest.

    Only returns timestamps whose manifest is not revoked and contains at least
    one file entry with both baseline and after.

    Also scans legacy nested-session directories (``sub_*`` / ``talk_*``) so
    delegate and talk_to changes remain visible alongside the parent session.
    """
    journals_dirs = _journal_dirs(session_dir)
    if not journals_dirs:
        return []

    seen: set[str] = set()
    timestamps: list[str] = []
    for journals_dir in journals_dirs:
        for entry in sorted(os.listdir(journals_dir)):
            manifest_path = os.path.join(journals_dir, entry, "manifest.json")
            if not os.path.isfile(manifest_path):
                continue
            try:
                with open(manifest_path, "r", encoding="utf-8") as fh:
                    manifest = json.load(fh)
            except (OSError, ValueError):
                continue
            if manifest.get("revoked"):
                continue
            if not isinstance(manifest.get("files"), dict) or not manifest["files"]:
                continue
            has_changes = False
            for _rel, entry_data in manifest["files"].items():
                if isinstance(entry_data, dict) and "baseline" in entry_data and "after" in entry_data:
                    has_changes = True
                    break
            if not has_changes:
                continue
            # Use the ISO timestamp from the manifest (matches msg.timestamp).
            ts = manifest.get("timestamp")
            if ts and ts not in seen:
                seen.add(ts)
                timestamps.append(ts)
    return timestamps


def _find_journal_turn_dir(session_dir: str, timestamp: str) -> Optional[str]:
    """Find the journal turn directory whose manifest has the given timestamp.

    Also searches legacy nested-session directories (``sub_*`` / ``talk_*``)
    so delegate and talk_to diffs can be retrieved.
    """
    for journals_dir in _journal_dirs(session_dir):
        for entry in os.listdir(journals_dir):
            manifest_path = os.path.join(journals_dir, entry, "manifest.json")
            if not os.path.isfile(manifest_path):
                continue
            try:
                with open(manifest_path, "r", encoding="utf-8") as fh:
                    manifest = json.load(fh)
            except (OSError, ValueError):
                continue
            if manifest.get("timestamp") == timestamp:
                return os.path.join(journals_dir, entry)
    return None


def get_file_journal_diff(session_dir: str, timestamp: str) -> dict:
    """Return structured per-file diff data for a single file-journal turn.

    *timestamp* is the ISO-format timestamp that appears on the user message
    (matches ``manifest[\"timestamp\"]``).

    Returns:
        A dict with ``turn_key`` and ``files`` (list of per-file objects).
        Each file object contains: path, change_type, baseline, after, diff.
    """
    turn_dir = _find_journal_turn_dir(session_dir, timestamp)
    if turn_dir is None:
        return {"turn_key": timestamp, "files": [], "error": "not_found"}

    manifest_path = os.path.join(turn_dir, "manifest.json")
    with open(manifest_path, "r", encoding="utf-8") as fh:
        manifest = json.load(fh)

    turn_key = manifest.get("turn_key", os.path.basename(turn_dir))
    journal_dir = turn_dir
    workspace = manifest.get("workspace") or os.getcwd()
    files: list[dict] = []

    for rel_path, entry in manifest.get("files", {}).items():
        rel_path = rel_path.replace("\\", "/")
        if not isinstance(entry, dict) or "baseline" not in entry or "after" not in entry:
            continue
        baseline_blob = entry["baseline"]
        after_blob = entry["after"]
        baseline_exists = bool(baseline_blob.get("exists"))
        after_exists = bool(after_blob.get("exists"))

        if baseline_exists and after_exists:
            change_type = "modified"
        elif after_exists and not baseline_exists:
            change_type = "added"
        elif baseline_exists and not after_exists:
            change_type = "deleted"
        else:
            continue

        before = b""
        after = b""
        try:
            if baseline_exists:
                before = _read_journal_blob(baseline_blob, workspace, journal_dir)
        except Exception:
            before = b"<read error>"
        try:
            if after_exists:
                after = _read_journal_blob(after_blob, workspace, journal_dir)
        except Exception:
            after = b"<read error>"

        # Metadata shown in the file-change list. Prefer the current workspace
        # stat for modification time and size, while retaining the journal size
        # as a fallback for files that have since been deleted.
        modified: Optional[int] = None
        size = after_blob.get("size") if after_exists else baseline_blob.get("size")
        workspace_path = os.path.realpath(os.path.join(workspace, rel_path))
        workspace_root = os.path.realpath(workspace)
        try:
            if os.path.commonpath([workspace_root, workspace_path]) == workspace_root:
                workspace_stat = os.lstat(workspace_path)
                modified = int(workspace_stat.st_mtime * 1000)
                size = workspace_stat.st_size
        except (FileNotFoundError, OSError, ValueError):
            pass

        file_obj: dict = {
            "path": rel_path,
            "change_type": change_type,
            "modified": modified,
            "size": size,
            "baseline": before.decode("utf-8", errors="replace"),
            "after": after.decode("utf-8", errors="replace"),
        }
        a_label = f"a/{rel_path}" if baseline_exists else "/dev/null"
        b_label = f"b/{rel_path}" if after_exists else "/dev/null"
        before_lines = file_obj["baseline"].splitlines(keepends=True)
        after_lines = file_obj["after"].splitlines(keepends=True)
        file_obj["diff"] = "".join(difflib.unified_diff(
            before_lines, after_lines,
            fromfile=a_label, tofile=b_label,
        ))
        files.append(file_obj)

    return {"turn_key": turn_key, "files": files}


def _tool_path_policy():
    """The module that owns path-boundary policy: the file tools.

    Whether a path may be touched at all - the workspace root and the ``/tmp`` scratch
    allow-list - is the tool layer's call. The journal has to label and resolve paths the
    same way, and importing the tool module here would cycle (the tools import this
    module), so the lookup is deferred to each call. That also keeps a patched
    ``_validate_path`` / ``_REAL_TMP`` live for the journal's readers.
    """
    from runtime import builtin_tools_coding as _tools

    return _tools


# --------------------------------------------------------------------------------------
# The journal's own machinery: file-state capture, gzip sidecar blobs, the manifest lock
# and the per-turn manager. It used to live in the tool module, which left the journal
# split across two homes - the read/undo/diff side in this module, the write side next to
# the tools that call it - and put ~580 lines of storage code inside a 2,900-line tool
# file. Path-boundary policy stays with the tools; it is reached through
# ``_FileJournalManager._validate``.
# --------------------------------------------------------------------------------------

class _FileJournalManagerHolder:
    """Request-scoped, thread-safe owner of file journal managers.

    ``threading.local`` contexts are copied into function-tool workers. The
    holder itself is intentionally shared by those shallow copies, so every
    worker participating in one request resolves the same manager for a given
    workspace/session/turn instead of creating a manager with a fresh fallback
    timestamp. It also gives the request thread a stable object to finalize
    after workers have cleared their own thread-local state.
    """

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._managers: dict[tuple, '_FileJournalManager'] = {}

    def get_or_create(
        self,
        workspace: str,
        session_id: Optional[str],
        user_message_timestamp: Optional[str],
        session_dir: Optional[str],
        *,
        timestamp_fallback_used: bool = False,
    ) -> '_FileJournalManager':
        key = (
            os.path.realpath(workspace),
            session_id,
            session_dir,
            user_message_timestamp,
            bool(timestamp_fallback_used),
        )
        with self._lock:
            manager = self._managers.get(key)
            if manager is None:
                manager = _FileJournalManager(
                    workspace,
                    session_id=session_id,
                    user_message_timestamp=user_message_timestamp,
                    session_dir=session_dir,
                    timestamp_fallback_used=timestamp_fallback_used,
                )
                manager.request_holder_managed = True
                self._managers[key] = manager
            return manager

    def managers(self) -> list['_FileJournalManager']:
        with self._lock:
            return list(self._managers.values())

    def flush(self) -> None:
        """Finalize every journal touched by this request."""
        for manager in self.managers():
            manager.finalize(cleanup_empty=True)


def _journal_path_label(workspace: str, resolved_path: str) -> str:
    """Return the manifest path label for a resolved file path.

    Files inside the workspace are keyed by their workspace-relative path.
    Files outside the workspace — only ``/tmp`` is permitted by
    :func:`_validate_path` — are keyed by their absolute path so the journal
    can track, snapshot and restore them as well.
    """
    workspace = os.path.realpath(workspace)
    resolved_path = os.path.realpath(resolved_path)
    ws_prefix = workspace + os.sep
    if resolved_path == workspace or resolved_path.startswith(ws_prefix):
        return _journal_safe_rel_path(os.path.relpath(resolved_path, workspace))
    if resolved_path == _tool_path_policy()._REAL_TMP or resolved_path.startswith(_tool_path_policy()._REAL_TMP + os.sep):
        return resolved_path.replace(os.sep, "/")
    raise ValueError(f"Journal path outside workspace: {resolved_path}")


def _journal_turn_key(value: Optional[str]) -> tuple[str, str, bool]:
    dt = _journal_parse_ts(value)
    if dt is None:
        # Directory keys represent the local user-facing turn time. Keep the
        # emergency fallback in the same local-wall-clock domain rather than
        # mixing UTC into otherwise local, timezone-less directory names.
        dt = datetime.datetime.now()
        timestamp = dt.replace(microsecond=0).isoformat()
        return dt.strftime("%y%m%d_%H%M%S"), timestamp, True
    return dt.strftime("%y%m%d_%H%M%S"), value or dt.isoformat(), False


def _flatten_journal_path(rel_path: str, role: str) -> str:
    # Accepts both workspace-relative labels and absolute /tmp labels.
    # Absolute labels originate from :func:`_journal_path_label` (already
    # validated), so no traversal check is needed here.
    normalized = str(rel_path).replace("\\", "/")
    flat = re.sub(r"[\\/]+", "-", normalized.lstrip("/"))
    flat = re.sub(r"[^A-Za-z0-9._-]", "_", flat) or "file"
    short_hash = hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:8]
    return f"{flat}.{short_hash}.{role}.gz"


def _file_mode(path: str) -> str:
    mode = os.lstat(path).st_mode
    return "100755" if mode & stat.S_IXUSR else "100644"


def _apply_file_metadata(
    path: str,
    mode: Optional[int] = None,
    uid: Optional[int] = None,
    gid: Optional[int] = None,
) -> None:
    """Best-effort restoration of the mode/ownership of *path*.

    Atomic-replace writes (mkstemp + os.replace / shutil.move, or the
    external ``patch`` command) install the temp file's inode.  That inode
    is owned by the agent process and, for mkstemp, has mode 0o600.  When
    the agent runs as root this silently converts project files into
    root-only files that no other user can read or execute.  Callers pass
    the pre-write stat values so the original metadata can be reapplied.

    Failures are swallowed on purpose: metadata restoration must never turn
    a successful write into an error.  chown is not available to
    non-root callers anyway, and on Windows ``os.chown`` does not exist at
    all (accessing it raises ``AttributeError``).
    """
    try:
        if mode is not None:
            os.chmod(path, mode)
        if uid is not None and gid is not None:
            os.chown(path, uid, gid)
    except (OSError, AttributeError) as exc:
        logger.debug("Could not restore metadata for %s: %s", path, exc)


def _capture_file_state(path: str) -> dict:
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return {"exists": False}
    is_symlink = stat.S_ISLNK(st.st_mode)
    if is_symlink:
        data = os.readlink(path).encode("utf-8", errors="surrogateescape")
    else:
        with open(path, "rb") as fh:
            data = fh.read()
    return {
        "exists": True,
        "data": data,
        "mode": "100755" if st.st_mode & stat.S_IXUSR else "100644",
        "is_symlink": is_symlink,
        "file_mode": stat.S_IMODE(st.st_mode),
        "uid": st.st_uid,
        "gid": st.st_gid,
    }


def _journal_ref_matches_state(blob_ref: object, state: dict) -> bool:
    """Return whether a journal reference describes *state* exactly."""
    if not isinstance(blob_ref, dict):
        return False
    ref_exists = bool(blob_ref.get("exists"))
    state_exists = bool(state.get("exists"))
    if ref_exists != state_exists:
        return False
    if not state_exists:
        return True
    data = state.get("data", b"")
    return (
        blob_ref.get("sha256") == _journal_sha256(data)
        and blob_ref.get("size") == len(data)
        and blob_ref.get("mode", "100644") == state.get("mode", "100644")
        and bool(blob_ref.get("is_symlink")) == bool(state.get("is_symlink"))
    )


def _journal_refs_equal(left: object, right: object) -> bool:
    """Compare two journal references without reading their backing blobs."""
    if not isinstance(left, dict) or not isinstance(right, dict):
        return False
    left_exists = bool(left.get("exists"))
    right_exists = bool(right.get("exists"))
    if left_exists != right_exists:
        return False
    if not left_exists:
        return True
    return (
        left.get("sha256") == right.get("sha256")
        and left.get("size") == right.get("size")
        and left.get("mode", "100644") == right.get("mode", "100644")
        and bool(left.get("is_symlink")) == bool(right.get("is_symlink"))
    )


def _restore_file_state(path: str, state: dict) -> None:
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass
    if not state.get("exists"):
        return
    data = state.get("data", b"")
    if state.get("is_symlink"):
        target = data.decode("utf-8", errors="surrogateescape")
        os.symlink(target, path)
        uid, gid = state.get("uid"), state.get("gid")
        if uid is not None and gid is not None:
            try:
                os.lchown(path, uid, gid)
            except (OSError, AttributeError):
                pass
        return
    fd, tmp_path = tempfile.mkstemp(dir=parent or None)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        os.replace(tmp_path, path)
        tmp_path = None
        file_mode = state.get("file_mode")
        if file_mode is None:
            file_mode = 0o755 if state.get("mode") == "100755" else 0o644
        _apply_file_metadata(
            path, mode=file_mode, uid=state.get("uid"), gid=state.get("gid")
        )
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except FileNotFoundError:
                pass


def _blob_ref_from_state(state: dict, journal_dir: str, rel_path: str, role: str) -> dict:
    if not state.get("exists"):
        return {"exists": False}
    data = state.get("data", b"")
    blob_name = _flatten_journal_path(rel_path, role)
    blob_rel = os.path.join("files", blob_name)
    blob_path = os.path.join(journal_dir, blob_rel)
    _write_gzip_blob(blob_path, data)
    return {
        "exists": True,
        "store": "sidecar",
        "file": blob_rel.replace(os.sep, "/"),
        "sha256": _journal_sha256(data),
        "size": len(data),
        "compression": "gzip",
        "mode": state.get("mode", "100644"),
        "is_symlink": bool(state.get("is_symlink")),
        "file_mode": state.get("file_mode"),
        "uid": state.get("uid"),
        "gid": state.get("gid"),
    }


def _write_gzip_blob(path: str, raw: bytes) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    compressed = gzip.compress(raw, compresslevel=6)
    fd, tmp_path = tempfile.mkstemp(dir=os.path.dirname(path))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(compressed)
        os.replace(tmp_path, path)
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except FileNotFoundError:
                pass


def _read_gzip_blob(path: str, expected_sha256: Optional[str] = None) -> bytes:
    with open(path, "rb") as fh:
        raw = gzip.decompress(fh.read())
    if expected_sha256 and _journal_sha256(raw) != expected_sha256:
        raise ValueError("Sidecar blob sha256 mismatch")
    return raw


class _ManifestLock:
    def __init__(self, path: str) -> None:
        self.path = path
        self._fh = None

    def __enter__(self):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        self._fh = open(self.path, "w")
        if sys.platform != "win32":
            fcntl.flock(self._fh.fileno(), fcntl.LOCK_EX)
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        if self._fh is not None:
            if sys.platform != "win32":
                fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
            self._fh.close()


class _FileJournalManager:
    def __init__(
        self,
        workspace: str,
        session_id: Optional[str] = None,
        user_message_timestamp: Optional[str] = None,
        session_dir: Optional[str] = None,
        *,
        timestamp_fallback_used: bool = False,
    ) -> None:
        self.workspace = os.path.realpath(workspace)
        self.session_id = session_id
        self.user_message_timestamp = user_message_timestamp
        self.session_dir = session_dir
        self.request_holder_managed = False
        self.disabled = os.environ.get("DISABLE_FILE_JOURNAL", "false").lower() == "true"
        self.turn_key, self.timestamp, parsed_fallback_used = _journal_turn_key(user_message_timestamp)
        self.timestamp_fallback_used = bool(timestamp_fallback_used or parsed_fallback_used)
        self.journal_id = f"{session_id or 'stateless'}/{self.turn_key}"
        if session_dir:
            self.journal_dir = os.path.join(session_dir, "file_journals", self.turn_key)
            self.manifest_path = os.path.join(self.journal_dir, "manifest.json")
            self.lock_path = self.manifest_path + ".lock"
        else:
            self.journal_dir = None
            self.manifest_path = None
            self.lock_path = None

    def _skipped(self, reason: str) -> dict:
        return {"skipped": True, "reason": reason, "turn_key": self.turn_key, "journal_id": self.journal_id}

    def response_metadata(self) -> dict:
        if self.disabled:
            return self._skipped("disabled")
        if not self.session_dir:
            return self._skipped("no_session_dir")
        return {"journal_id": self.journal_id, "turn_key": self.turn_key, "session_id": self.session_id}

    def _with_manifest_entry(self, tool_name: str, file_path: str, mutate,
                             log_label: str, failure_message: str) -> dict:
        """把同一个文件条目登记/刷新进 manifest，并原子写回（报告 §4 R1）。

        ``ensure_baseline`` 与 ``record_after`` 原本各自把「前置守卫 → 加锁 → 读
        manifest → 置 ``status/finalized``、清 ``finalized_at/finalize_errors`` →
        取/建 entry → 追加 tool 名 → 写回」逐字写了一遍（约 15 行 × 2），只有最后
        「这一站对 entry 做什么」和失败文案不同。所以共同部分留在这里，差异留在各
        自的 ``mutate(entry, resolved_path, rel_path)`` 里：

          * baseline：只在 ``baseline`` 缺失时写 ``self._baseline_ref(...)``（已
            有过 baseline 就不覆盖 —— 一个文件在同一轮里被改多次，基线始终是
            第一次那份）；
          * after：``baseline`` 缺失时补一个 ``{"exists": False}``（文件是这一轮
            里新建的），然后**无条件**刷新 ``entry["after"]``（快照 = 当前状态）。

        两处原本等价但写法不同的一点：baseline 侧用 ``files.get`` + ``if None:
        建`` ，after 侧用 ``files.setdefault`` —— 语义相同（只在缺失时建），合并成
        ``setdefault``。守卫顺序、锁、异常→日志→``JournalFailed`` 的映射（以及两
        个各自的原文案）都不变；成功时返回的都是 ``response_metadata()``。
        """
        if self.disabled:
            return self._skipped("disabled")
        if not self.session_dir or not self.manifest_path or not self.journal_dir or not self.lock_path:
            return self._skipped("no_session_dir")
        try:
            resolved_path = self._validate(file_path)
            rel_path = _journal_path_label(self.workspace, resolved_path)
            with _ManifestLock(self.lock_path):
                manifest = self._load_manifest()
                manifest["status"] = "active"
                manifest["finalized"] = False
                manifest.pop("finalized_at", None)
                manifest.pop("finalize_errors", None)
                files = manifest.setdefault("files", {})
                entry = files.setdefault(rel_path, {"path": rel_path, "tools": []})
                if tool_name not in entry.setdefault("tools", []):
                    entry["tools"].append(tool_name)
                mutate(entry, resolved_path, rel_path)
                self._save_manifest(manifest)
            return self.response_metadata()
        except Exception as exc:
            logger.warning("File journal %s failed for %s: %s", log_label, file_path, exc)
            return {"error": "JournalFailed", "message": failure_message}

    def ensure_baseline(self, tool_name: str, file_path: str) -> dict:
        def mutate(entry: dict, resolved_path: str, rel_path: str) -> None:
            if "baseline" not in entry:
                entry["baseline"] = self._baseline_ref(resolved_path, rel_path)

        return self._with_manifest_entry(
            tool_name,
            file_path,
            mutate,
            log_label="baseline",
            failure_message="Could not save baseline before modifying file",
        )

    def record_after(self, tool_name: str, file_path: str) -> dict:
        def mutate(entry: dict, resolved_path: str, rel_path: str) -> None:
            if "baseline" not in entry:
                entry["baseline"] = {"exists": False}
            entry["after"] = _blob_ref_from_state(_capture_file_state(resolved_path), self.journal_dir, rel_path, "after")

        return self._with_manifest_entry(
            tool_name,
            file_path,
            mutate,
            log_label="after snapshot",
            failure_message="Could not save after snapshot",
        )

    def finalize(self, *, cleanup_empty: bool = False) -> dict:
        """Reconcile all registered files with their final workspace state.

        Tool-level snapshots remain useful for live inspection, but arbitrary
        shell commands may modify a registered file afterwards.  Finalization
        is the turn-level consistency barrier: missing or stale ``after``
        snapshots are refreshed, and entries whose final state equals their
        baseline are removed as no-ops.  The operation is idempotent.
        """
        if self.disabled:
            return self._skipped("disabled")
        if not self.session_dir or not self.manifest_path or not self.journal_dir or not self.lock_path:
            return self._skipped("no_session_dir")
        if not os.path.isfile(self.manifest_path):
            return self.response_metadata()

        refreshed: list[str] = []
        removed: list[str] = []
        errors: list[dict] = []
        with _ManifestLock(self.lock_path):
            manifest = self._load_manifest()
            files = manifest.setdefault("files", {})
            if not isinstance(files, dict):
                files = {}
                manifest["files"] = files

            for rel_path, entry in list(files.items()):
                if not isinstance(entry, dict) or not isinstance(entry.get("baseline"), dict):
                    errors.append({"path": rel_path, "error": "missing_baseline"})
                    continue
                try:
                    label = str(rel_path)
                    resolved_path = self._resolve_journal_label(label)
                    current_state = _capture_file_state(resolved_path)
                    if not _journal_ref_matches_state(entry.get("after"), current_state):
                        entry["after"] = _blob_ref_from_state(
                            current_state, self.journal_dir, label, "after"
                        )
                        refreshed.append(label)
                    if _journal_refs_equal(entry["baseline"], entry["after"]):
                        files.pop(rel_path, None)
                        removed.append(label)
                except Exception as exc:
                    logger.warning("File journal finalize failed for %s: %s", rel_path, exc)
                    errors.append({"path": str(rel_path), "error": str(exc)})

            manifest["status"] = "finalized" if not errors else "finalize_failed"
            manifest["finalized"] = not errors
            manifest["finalized_at"] = _journal_now_iso()
            if errors:
                manifest["finalize_errors"] = errors
            else:
                manifest.pop("finalize_errors", None)
            self._save_manifest(manifest)

        cleaned_empty = False
        if cleanup_empty and not errors and not files:
            cleaned_empty = self._cleanup_empty_journal_dir()

        return {
            **self.response_metadata(),
            "finalized": not errors,
            "refreshed_files": refreshed,
            "removed_files": removed,
            "errors": errors,
            "cleaned_empty": cleaned_empty,
        }

    def _cleanup_empty_journal_dir(self) -> bool:
        """Remove a finalized request journal that contains no real changes."""
        if not self.journal_dir or not os.path.isdir(self.journal_dir):
            return False
        try:
            shutil.rmtree(self.journal_dir)
            parent = os.path.dirname(self.journal_dir)
            try:
                os.rmdir(parent)
            except OSError:
                pass
            return True
        except OSError as exc:
            logger.warning("Failed to remove empty file journal %s: %s", self.journal_dir, exc)
            return False

    def flush(self) -> None:
        # Holder-managed managers may be flushed by nested/group workers before
        # sibling workers finish. Only the request holder performs final empty
        # directory cleanup after the whole turn has joined.
        self.finalize(cleanup_empty=not self.request_holder_managed)

    def _load_manifest(self) -> dict:
        if self.manifest_path and os.path.isfile(self.manifest_path):
            with open(self.manifest_path, "r", encoding="utf-8") as fh:
                return json.load(fh)
        now = _journal_now_iso()
        return {
            "version": 1,
            "session_id": self.session_id,
            "timestamp": self.timestamp,
            "timestamp_fallback_used": self.timestamp_fallback_used,
            "turn_key": self.turn_key,
            "workspace": self.workspace,
            "created_at": now,
            "updated_at": now,
            "status": "active",
            "finalized": False,
            "files": {},
        }

    def _save_manifest(self, manifest: dict) -> None:
        manifest["updated_at"] = _journal_now_iso()
        _journal_atomic_write_json(self.manifest_path, manifest)  # type: ignore[arg-type]

    def _resolve_journal_label(self, label: str) -> str:
        """Map a manifest path label back to a filesystem path.

        Relative labels stay inside the workspace; absolute labels are only
        accepted for the ``/tmp`` scratch area (same rule as
        :func:`_validate_path`).
        """
        label = str(label).replace("\\", "/")
        if os.path.isabs(label):
            return self._validate(label)
        return self._validate(_journal_safe_rel_path(label))

    def _baseline_ref(self, resolved_path: str, rel_path: str) -> dict:
        state = _capture_file_state(resolved_path)
        if not state.get("exists"):
            return {"exists": False}
        # Git baselines only make sense for files inside the workspace.
        git_ref = None if os.path.isabs(rel_path) else self._git_baseline_ref(rel_path, state)
        if git_ref is not None:
            # Git stores content only; keep the on-disk ownership so undo can
            # restore a root-written file to its original owner.
            git_ref["uid"] = state.get("uid")
            git_ref["gid"] = state.get("gid")
            return git_ref
        return _blob_ref_from_state(state, self.journal_dir or "", rel_path, "baseline")

    def _git(self, args: list[str]) -> subprocess.CompletedProcess:
        return subprocess.run(["git"] + args, cwd=self.workspace, capture_output=True, text=False)

    def _git_text(self, args: list[str]) -> subprocess.CompletedProcess:
        return subprocess.run(["git"] + args, cwd=self.workspace, capture_output=True, text=True,
                              encoding=SYSTEM_ENCODING, errors='replace')

    def _git_baseline_ref(self, rel_path: str, state: dict) -> Optional[dict]:
        if state.get("is_symlink") or not os.path.isdir(os.path.join(self.workspace, ".git")):
            return None
        status = self._git_text(["status", "--porcelain", "--", rel_path])
        if status.returncode != 0 or (status.stdout or "").strip():
            return None
        oid_result = self._git_text(["rev-parse", f"HEAD:{rel_path}"])
        if oid_result.returncode != 0:
            return None
        commit_result = self._git_text(["rev-parse", "HEAD"])
        cat_result = self._git(["cat-file", "-p", (oid_result.stdout or "").strip()])
        if commit_result.returncode != 0 or cat_result.returncode != 0:
            return None
        ls_result = self._git_text(["ls-tree", "HEAD", "--", rel_path])
        mode = state.get("mode", "100644")
        if ls_result.returncode == 0 and (ls_result.stdout or "").strip():
            mode = (ls_result.stdout or "").split()[0]
        raw = cat_result.stdout or ""
        return {
            "exists": True,
            "store": "git",
            "oid": (oid_result.stdout or "").strip(),
            "git_object_format": "sha1",
            "git_commit": (commit_result.stdout or "").strip(),
            "git_path": rel_path,
            "sha256": _journal_sha256(raw),
            "size": len(raw),
            "mode": mode,
            "is_symlink": False,
        }

    def _validate(self, raw_path: str) -> str:
        """Apply the file tools' path-boundary policy to a journal label.

        The boundary belongs to the tool layer; the journal that records the tools'
        changes belongs here. A module-level import of the tool module would make the
        two halves of the journal cycle on each other, so the policy is reached through
        ``_tool_path_policy`` - which also keeps a patched ``_validate_path`` live.
        """
        return _tool_path_policy()._validate_path(self.workspace, raw_path)

