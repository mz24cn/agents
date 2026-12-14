"""``_FileJournalManager`` 的 manifest 登记契约（R1）。

``ensure_baseline`` 与 ``record_after`` 现在共用 ``_with_manifest_entry``（报告
§4 R1）：前置守卫 → ``_ManifestLock`` → 读 manifest → 置 ``status/finalized`` 并清
``finalized_at``/``finalize_errors`` → 取/建 entry → 追加 tool 名 → ``mutate`` →
原子写回。这里钉的是合并部分与两处各自的差异都还在：

  * baseline 只在缺失时写，且**始终是第一份**（同一轮里改多次也回得到第一次之前）；
  * after 每次无条件刷新，缺 baseline 时补 ``{"exists": False}``（这一轮新建的文件）；
  * tool 名去重；
  * 成功返回 ``response_metadata()``；失败返回 ``JournalFailed`` + **各自的原文案**，
    日志文案 ``File journal baseline failed for …`` / ``File journal after snapshot
    failed for …`` 也各自保持；
  * ``DISABLE_FILE_JOURNAL`` / 没有 session_dir 的短路（不碰磁盘）；
  * 工作区外的路径 → ``JournalFailed``（``_validate_path`` 抛的就是这个）；
  * finalize 之后再来一次登记，会重新变回 ``active`` 并清掉 ``finalized_at``；
  * 并发登记在锁下仍然生成合法 JSON、两个文件都在。
"""

import json
import logging
import os
import threading

import pytest

from runtime import builtin_tools_coding as btc
from runtime import file_journal as fj
from runtime.builtin_tools_coding import _FileJournalManager

TS = "2026-01-01T00:00:00"


@pytest.fixture()
def env(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "f.txt").write_text("v1", encoding="utf-8")
    session_dir = tmp_path / "session"
    session_dir.mkdir()
    return ws, session_dir


def _mgr(ws, session_dir, **kwargs) -> _FileJournalManager:
    return _FileJournalManager(
        str(ws),
        session_id="s1",
        user_message_timestamp=TS,
        session_dir=str(session_dir),
        **kwargs,
    )


def _manifest(mgr) -> dict:
    with open(mgr.manifest_path, encoding="utf-8") as fh:
        return json.load(fh)


def _entry(manifest, label="f.txt") -> dict:
    return manifest["files"][label]


class TestRegistrationSkeleton:
    def test_ensure_baseline_creates_the_entry_and_its_bookkeeping(self, env):
        ws, session_dir = env
        mgr = _mgr(ws, session_dir)
        meta = mgr.ensure_baseline("write_file", "f.txt")

        assert meta == mgr.response_metadata()
        manifest = _manifest(mgr)
        assert manifest["status"] == "active"
        assert manifest["finalized"] is False
        assert "finalized_at" not in manifest
        entry = _entry(manifest)
        assert entry["path"] == "f.txt"
        assert entry["tools"] == ["write_file"]
        assert entry["baseline"]["exists"] is True
        assert entry["baseline"]["sha256"]

    def test_the_baseline_is_never_rewritten_by_a_later_registration(self, env):
        """合并掉的那 15 行里最容易写错的就是这句「只在缺失时写」。"""
        ws, session_dir = env
        mgr = _mgr(ws, session_dir)
        mgr.ensure_baseline("write_file", "f.txt")
        first = _manifest(mgr)["files"]["f.txt"]["baseline"]["sha256"]

        (ws / "f.txt").write_text("v2", encoding="utf-8")
        mgr.record_after("write_file", "f.txt")
        mgr.ensure_baseline("edit_file", "f.txt")

        manifest = _manifest(mgr)
        assert manifest["files"]["f.txt"]["baseline"]["sha256"] == first
        assert manifest["files"]["f.txt"]["tools"] == ["write_file", "edit_file"]

    def test_tool_names_are_appended_once(self, env):
        ws, session_dir = env
        mgr = _mgr(ws, session_dir)
        for _ in range(3):
            mgr.ensure_baseline("edit_file", "f.txt")
            mgr.record_after("edit_file", "f.txt")
        assert _entry(_manifest(mgr))["tools"] == ["edit_file"]

    def test_finalize_then_a_new_registration_opens_the_turn_again(self, env):
        """``status/finalized/finalized_at/finalize_errors`` 这一组是合并掉的公共部分，
        finalize 之后再登记必须回到 active。"""
        ws, session_dir = env
        mgr = _mgr(ws, session_dir)
        mgr.ensure_baseline("write_file", "f.txt")
        (ws / "f.txt").write_text("v2", encoding="utf-8")
        mgr.record_after("write_file", "f.txt")
        mgr.finalize()

        manifest = _manifest(mgr)
        assert manifest["status"] == "finalized" and manifest["finalized_at"]

        mgr.ensure_baseline("edit_file", "f.txt")
        manifest = _manifest(mgr)
        assert manifest["status"] == "active"
        assert manifest["finalized"] is False
        assert "finalized_at" not in manifest
        assert "finalize_errors" not in manifest


class TestWhatEachSiteStillOwns:
    def test_record_after_creates_a_missing_baseline_for_a_new_file(self, env):
        ws, session_dir = env
        mgr = _mgr(ws, session_dir)
        (ws / "brand-new.txt").write_text("fresh", encoding="utf-8")
        mgr.record_after("write_file", "brand-new.txt")

        entry = _entry(_manifest(mgr), "brand-new.txt")
        assert entry["baseline"] == {"exists": False}
        assert entry["after"]["exists"] is True
        blob = os.path.join(mgr.journal_dir, entry["after"]["file"])
        assert os.path.isfile(blob)
        assert fj._read_gzip_blob(blob, entry["after"]["sha256"]) == b"fresh"

    def test_record_after_always_refreshes_the_after_snapshot(self, env):
        ws, session_dir = env
        mgr = _mgr(ws, session_dir)
        mgr.ensure_baseline("edit_file", "f.txt")
        mgr.record_after("edit_file", "f.txt")
        first = _entry(_manifest(mgr))["after"]["sha256"]

        (ws / "f.txt").write_text("v3", encoding="utf-8")
        mgr.record_after("edit_file", "f.txt")
        second = _entry(_manifest(mgr))["after"]["sha256"]

        assert first != second
        blob = os.path.join(mgr.journal_dir, _entry(_manifest(mgr))["after"]["file"])
        assert fj._read_gzip_blob(blob, second) == b"v3"

    def test_baseline_for_a_file_that_does_not_exist_yet(self, env):
        ws, session_dir = env
        mgr = _mgr(ws, session_dir)
        mgr.ensure_baseline("write_file", "will-be-created.txt")
        assert _entry(_manifest(mgr), "will-be-created.txt")["baseline"] == {"exists": False}


class TestFailurePaths:
    @pytest.mark.parametrize("verb,expected_message,expected_log", [
        ("ensure_baseline", "Could not save baseline before modifying file",
         "File journal baseline failed for"),
        ("record_after", "Could not save after snapshot",
         "File journal after snapshot failed for"),
    ])
    def test_a_write_failure_becomes_journal_failed_with_its_own_text(
        self, env, verb, expected_message, expected_log, monkeypatch, caplog
    ):
        """两个站点的失败文案与日志前缀各自保留（合并的只是骨架）。"""
        ws, session_dir = env

        def boom(path, data):
            raise OSError("disk full")

        # the manager writes its manifest through file_journal now
        monkeypatch.setattr(fj, "_journal_atomic_write_json", boom)
        mgr = _mgr(ws, session_dir)
        with caplog.at_level(logging.WARNING, logger="runtime.builtin_tools"):
            out = getattr(mgr, verb)("write_file", "f.txt")

        assert out == {"error": "JournalFailed", "message": expected_message}
        assert expected_log in caplog.text
        assert "disk full" in caplog.text

    @pytest.mark.parametrize("verb", ["ensure_baseline", "record_after"])
    def test_a_path_outside_the_workspace_is_journal_failed(self, env, verb, tmp_path,
                                                            monkeypatch):
        # ``_validate_path`` 故意把 /tmp 整块放行（scratch 数据交换），而 pytest 的
        # tmp_path 就在 /tmp 下 —— 不挪走这个例外，"越界" 根本越不出去。
        monkeypatch.setattr(btc, "_REAL_TMP", "/__nonexistent_tmp_bypass__")
        ws, session_dir = env
        outside = tmp_path.parent / "definitely-outside.txt"
        outside.write_text("nope", encoding="utf-8")
        mgr = _mgr(ws, session_dir)
        out = getattr(mgr, verb)("write_file", str(outside))
        assert out["error"] == "JournalFailed"
        assert out["message"] == (
            "Could not save baseline before modifying file"
            if verb == "ensure_baseline" else "Could not save after snapshot"
        )
        # 越界发生在加锁/读 manifest **之前**：连 manifest 都不会被建出来。
        assert not os.path.exists(mgr.manifest_path)

    @pytest.mark.parametrize("verb", ["ensure_baseline", "record_after"])
    def test_tmp_outside_the_workspace_is_journalled_by_absolute_path(
        self, env, verb, tmp_path
    ):
        """The ``/tmp`` carve-out is a yes, not a no: it is journalled.

        ``_validate_path`` lets anything under ``/tmp`` through regardless of the
        workspace, and ``_journal_path_label`` keys those files by absolute path so
        undo can find them again.  Pinned next to the case above because that one
        has to *remove* the exemption to be a boundary case at all, which makes it
        easy to read as "/tmp is refused too".
        """
        ws, session_dir = env
        scratch = tmp_path.parent / "scratch-outside-ws.txt"
        scratch.write_text("outside the workspace, inside /tmp", encoding="utf-8")
        mgr = _mgr(ws, session_dir)
        out = getattr(mgr, verb)("write_file", str(scratch))
        assert "error" not in out, out
        assert out["journal_id"] == mgr.journal_id
        label = os.path.realpath(str(scratch)).replace(os.sep, "/")
        assert label in _manifest(mgr)["files"]

    def test_guards_short_circuit_without_touching_the_disk(self, env, monkeypatch):
        ws, session_dir = env
        monkeypatch.setenv("DISABLE_FILE_JOURNAL", "true")
        mgr = _mgr(ws, session_dir)
        assert mgr.ensure_baseline("write_file", "f.txt") == {
            "skipped": True, "reason": "disabled",
            "turn_key": mgr.turn_key, "journal_id": mgr.journal_id,
        }
        assert mgr.record_after("write_file", "f.txt")["reason"] == "disabled"
        assert not (session_dir / "file_journals").exists()

    def test_no_session_dir_skips_on_both_sites(self, env):
        ws, _session_dir = env
        mgr = _FileJournalManager(str(ws), session_id="s1", user_message_timestamp=TS)
        for verb in ("ensure_baseline", "record_after"):
            out = getattr(mgr, verb)("write_file", "f.txt")
            assert out["skipped"] is True and out["reason"] == "no_session_dir"
        assert mgr.manifest_path is None


class TestLockIsStillTheSerializationPoint:
    def test_concurrent_registrations_leave_a_valid_manifest(self, env):
        """``_ManifestLock`` 仍然是唯一的写盘点：并发登记后 manifest 必须是合法
        JSON，且两个文件都在。"""
        ws, session_dir = env
        (ws / "g.txt").write_text("g1", encoding="utf-8")
        mgr = _mgr(ws, session_dir)

        errors: list = []

        def worker(name: str) -> None:
            try:
                for _ in range(6):
                    mgr.ensure_baseline(name, f"{name}.txt")
                    (ws / f"{name}.txt").write_text(name * 3, encoding="utf-8")
                    mgr.record_after(name, f"{name}.txt")
            except Exception as exc:  # pragma: no cover - 只在真出问题时命中
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(n,)) for n in ("f", "g")]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert errors == []
        manifest = _manifest(mgr)
        assert sorted(manifest["files"]) == ["f.txt", "g.txt"]
        assert manifest["files"]["f.txt"]["tools"] == ["f"]
        assert manifest["files"]["g.txt"]["after"]["exists"] is True


class TestUndoThroughTheToolInterface:
    """隔离环境下的真实接口集成：工具写 → 记账 → ``undo`` 工具回滚。

    走的是 agent 面对的那两个接口（``write_file``/``edit_file`` 与 ``undo``），
    不是直接调 ``_FileJournalManager``。全部落在 pytest 的 tmp 目录里（``--basetemp``
    指到 /dev/shm），不碰任何运行中的服务或真实会话数据。
    """

    @pytest.fixture()
    def tool_env(self, tmp_path, monkeypatch):
        from runtime.builtin_tools import _thread_local

        ws = tmp_path / "ws"
        ws.mkdir()
        (ws / "old.txt").write_text("original\n", encoding="utf-8")
        session_dir = tmp_path / "chat_data" / "s1"
        session_dir.mkdir(parents=True)

        monkeypatch.setenv("AGENTS_WORKSPACE", str(ws))
        for name, value in (
            ("session_id", "s1"),
            ("session_dir", str(session_dir)),
            ("user_message_timestamp", TS),
            ("file_journal_manager", None),
        ):
            monkeypatch.setattr(_thread_local, name, value, raising=False)
        yield ws, session_dir
        monkeypatch.setattr(_thread_local, "file_journal_manager", None,
                            raising=False)

    @staticmethod
    def _manifests(session_dir):
        return [
            json.loads(p.read_text(encoding="utf-8"))
            for p in sorted((session_dir / "file_journals").glob("*/manifest.json"))
        ]

    def test_a_written_and_edited_turn_is_restored_by_the_undo_tool(self, tool_env):
        ws, session_dir = tool_env
        new_file = ws / "new.txt"
        old_file = ws / "old.txt"

        assert "error" not in json.loads(btc._write_file(str(new_file), "created\n"))
        assert "error" not in json.loads(btc._edit_file(
            path=str(old_file), mode="search_replace",
            old_str="original", new_str="rewritten",
        ))
        assert new_file.read_text(encoding="utf-8") == "created\n"
        assert old_file.read_text(encoding="utf-8") == "rewritten\n"

        payloads = self._manifests(session_dir)
        assert len(payloads) == 1
        assert sorted(payloads[0]["files"]) == ["new.txt", "old.txt"]
        # 新建的文件 baseline 只能是「不存在」，否则 undo 会把一个凭空文件还原成空文件。
        assert payloads[0]["files"]["new.txt"]["baseline"] == {"exists": False}

        result = json.loads(btc._undo())
        assert "error" not in result, result
        assert result["undone"] is True
        assert sorted(result["restored_files"]) == ["new.txt", "old.txt"]
        assert not new_file.exists()
        assert old_file.read_text(encoding="utf-8") == "original\n"

        manifest = self._manifests(session_dir)[0]
        assert manifest["undone"] is True and manifest["undone_at"]

    def test_the_same_turn_is_never_undone_twice(self, tool_env):
        ws, _session_dir = tool_env
        assert "error" not in json.loads(btc._write_file(str(ws / "x.txt"), "x\n"))
        first = json.loads(btc._undo())
        assert "error" not in first, first

        second = json.loads(btc._undo())
        assert second["error"] == "NoJournalToUndo"
        # The already-restored file must not be touched by the second call.
        assert not (ws / "x.txt").exists()

    def test_a_second_turn_gets_its_own_journal_and_is_undone_separately(
            self, tool_env, monkeypatch):
        """一轮用户消息 = 一个 journal turn（turn_key 来自用户消息时间戳）。

        换一个时间戳就是新一轮：它有自己的 manifest，undo 只回滚它自己。
        """
        from runtime.builtin_tools import _thread_local

        ws, session_dir = tool_env
        target = ws / "seq.txt"
        assert "error" not in json.loads(btc._write_file(str(target), "one\n"))
        first = json.loads(btc._undo())
        assert "error" not in first, first
        assert not target.exists()

        monkeypatch.setattr(_thread_local, "user_message_timestamp",
                            "2026-01-01T00:05:00", raising=False)
        assert "error" not in json.loads(btc._write_file(str(target), "two\n"))
        second = json.loads(btc._undo())
        assert "error" not in second, second
        assert not target.exists()

        manifests = self._manifests(session_dir)
        assert len(manifests) == 2
        assert all(m["undone"] is True for m in manifests)
