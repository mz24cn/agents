"""POST /v1/workspace/move 与 /v1/workspace/copy 的行为契约。

两个 endpoint 在 handler 里现在共用 ``_workspace_transfer``（真正的 manager 调用由各
自的 handler 传进去，不用字符串查方法名）。这里锁的是**可观察行为**，而不是提取本身：

  * 校验顺序与文案：paths 先（非空 list），再 dest_dir；
  * manager 收到的参数：``overwrite`` 原样透传，``restrict_workspace`` 是**每次请求
    现取** ``RESTRICT_WORKSPACE_IN_BACKEND``（不是启动时算一次）；
  * move 真的搬走、copy 真的留下原件；
  * 错误映射：manager 抛 ValueError → 400 **原文透传**（中文文案不翻译）；
    其它异常 → 500 ``Internal server error``（不把内部细节漏给客户端）。
"""

import json
import os
import urllib.error
import urllib.request
from unittest.mock import patch

import pytest

from runtime.registry import ModelRegistry, ToolRegistry
from runtime.runtime import Runtime
from runtime.server import RuntimeHTTPServer
from runtime.workspace_manager import WorkspaceManager


@pytest.fixture()
def ws_root(tmp_path):
    root = tmp_path / "ws"
    (root / "src").mkdir(parents=True)
    (root / "dst").mkdir(parents=True)
    (root / "src" / "note.txt").write_text("hello", encoding="utf-8")
    (root / "dst" / "keep.txt").write_text("keep", encoding="utf-8")
    return root


@pytest.fixture()
def server(tmp_path, ws_root, monkeypatch):
    """真 HTTP server + 真 WorkspaceManager（工作区在 tmp_path，本次跑在 /dev/shm）。

    handler 里的 ``self.server`` 是内部的 ``_ThreadingHTTPServer``，不是
    ``RuntimeHTTPServer``——``_get_workspace_manager()`` 缓存的宿主是那个对象，所以
    替换 manager 必须打在 ``srv._server`` 上（生产代码也是在那上面惰性建的）。
    """
    monkeypatch.delenv("RESTRICT_WORKSPACE_IN_BACKEND", raising=False)
    runtime = Runtime(ModelRegistry(), ToolRegistry())
    with patch("runtime.server._MODELS_PATH", str(tmp_path / "models.json")), \
         patch("runtime.server._TOOLS_PATH", str(tmp_path / "tools.json")), \
         patch("runtime.server._PROMPT_TEMPLATES_PATH", str(tmp_path / "pt.json")), \
         patch("runtime.server._DATA_DIR", str(tmp_path)):
        srv = RuntimeHTTPServer(runtime)
        srv.start_background(host="127.0.0.1", port=0)
        srv._server._workspace_manager = WorkspaceManager(str(ws_root))
        yield srv
        srv.stop()


def _use_manager(srv, mgr) -> None:
    """把 handler 惰性缓存的 workspace manager 换成桩。"""
    srv._server._workspace_manager = mgr


def _post(srv, path, data):
    req = urllib.request.Request(
        f"http://127.0.0.1:{srv.port}{path}",
        data=json.dumps(data).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read())


class TestRealMoveAndCopy:
    def test_move_moves_the_file_and_copy_keeps_the_source(self, server, ws_root):
        src = str(ws_root / "src" / "note.txt")
        dest = str(ws_root / "dst")

        status, body = _post(server, "/v1/workspace/move", {"paths": [src], "dest_dir": dest})
        assert status == 200
        assert body["errors"] == []
        assert [i["name"] for i in body["moved"]] == ["note.txt"]
        assert not os.path.exists(src)
        assert (ws_root / "dst" / "note.txt").read_text(encoding="utf-8") == "hello"

        status, body = _post(server, "/v1/workspace/copy", {
            "paths": [str(ws_root / "dst" / "keep.txt")], "dest_dir": str(ws_root / "src"),
        })
        assert status == 200
        assert body["errors"] == []
        assert [i["name"] for i in body["copied"]] == ["keep.txt"]
        assert (ws_root / "dst" / "keep.txt").exists()  # copy 不动源头
        assert (ws_root / "src" / "keep.txt").read_text(encoding="utf-8") == "keep"

    def test_conflict_without_overwrite_is_reported_per_path_not_as_http_error(
        self, server, ws_root
    ):
        """冲突走的是 per-path errors（200），只有 manager 抛 ValueError 才是 400。"""
        src = str(ws_root / "src" / "note.txt")
        dest = str(ws_root / "dst")
        _post(server, "/v1/workspace/copy", {"paths": [src], "dest_dir": dest})

        status, body = _post(server, "/v1/workspace/move", {"paths": [src], "dest_dir": dest})
        assert status == 200
        assert body["moved"] == []
        assert body["errors"] and body["errors"][0]["conflict"] is True

        status, body = _post(server, "/v1/workspace/copy", {
            "paths": [src], "dest_dir": dest, "overwrite": True,
        })
        assert status == 200
        assert body["errors"] == []  # overwrite=True 走覆盖路径

    def test_value_error_from_the_manager_passes_through_verbatim(self, server, ws_root):
        status, body = _post(server, "/v1/workspace/move", {
            "paths": [str(ws_root / "src" / "note.txt")],
            "dest_dir": str(ws_root / "nope"),
        })
        assert status == 400
        assert body["error"] == f"Destination is not a directory: {ws_root / 'nope'}"


class TestTransferContract:
    """manager 用桩：钉参数传递、校验顺序、以及异常→状态码的映射。"""

    class _Spy:
        def __init__(self, exc=None):
            self.calls = []
            self.exc = exc

        def move_files(self, paths, dest_dir, restrict_workspace=True, overwrite=False):
            self.calls.append(("move", list(paths), dest_dir, restrict_workspace, overwrite))
            if self.exc:
                raise self.exc
            return {"moved": [], "errors": []}

        def copy_files(self, paths, dest_dir, restrict_workspace=True, overwrite=False):
            self.calls.append(("copy", list(paths), dest_dir, restrict_workspace, overwrite))
            if self.exc:
                raise self.exc
            return {"copied": [], "errors": []}

    def test_manager_gets_paths_dest_and_overwrite_verbatim(self, server):
        spy = self._Spy()
        _use_manager(server, spy)
        status, _ = _post(server, "/v1/workspace/copy", {
            "paths": ["/a", "/b"], "dest_dir": "/dst", "overwrite": True,
        })
        assert status == 200
        assert spy.calls == [("copy", ["/a", "/b"], "/dst", False, True)]

    def test_restrict_flag_is_read_at_call_time_not_cached(self, server, monkeypatch):
        spy = self._Spy()
        _use_manager(server, spy)
        one = "/x"

        _post(server, "/v1/workspace/move", {"paths": [one], "dest_dir": one})
        monkeypatch.setenv("RESTRICT_WORKSPACE_IN_BACKEND", "1")
        _post(server, "/v1/workspace/move", {"paths": [one], "dest_dir": one})
        monkeypatch.setenv("RESTRICT_WORKSPACE_IN_BACKEND", "off")
        _post(server, "/v1/workspace/move", {"paths": [one], "dest_dir": one})

        assert [c[3] for c in spy.calls] == [False, True, False]

    @pytest.mark.parametrize("payload, expected", [
        ({}, "paths"),
        ({"paths": []}, "paths"),
        ({"paths": "not-a-list"}, "array"),
        ({"paths": ["x"]}, "dest_dir"),
    ])
    def test_validation_order_and_messages_survive_the_merge(self, server, payload, expected):
        spy = self._Spy()
        _use_manager(server, spy)
        status, body = _post(server, "/v1/workspace/move", payload)
        assert status == 400
        assert expected in body["error"]
        assert spy.calls == []  # 校验失败时 manager 根本没被调用

    def test_unexpected_manager_error_becomes_a_bare_500(self, server):
        _use_manager(server, self._Spy(exc=RuntimeError("disk on fire")))
        status, body = _post(server, "/v1/workspace/copy", {
            "paths": ["/a"], "dest_dir": "/dst",
        })
        assert status == 500
        assert body["error"] == "Internal server error"
        assert "disk on fire" not in json.dumps(body)

    def test_value_error_from_the_manager_becomes_a_400_with_the_message(self, server):
        _use_manager(server, self._Spy(exc=ValueError("不能移到工作区外")))
        status, body = _post(server, "/v1/workspace/move", {
            "paths": ["/a"], "dest_dir": "/dst",
        })
        assert status == 400
        assert body["error"] == "不能移到工作区外"
