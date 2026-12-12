"""GET /v1/workspace/content 与 /v1/workspace/download 的行为契约（R8）。

两个 endpoint 在 handler 里现在共用 ``_serve_workspace_file``（报告 §4 R8）。
这里钉的是**可观察行为**，不是提取本身 —— 尤其是那两处本来就不一样的地方：

  * ``Content-Disposition``：download 发 ``attachment`` + RFC 5987 文件名，
    content **完全不发**这个头（浏览器才会在原地渲染而不是另存）；
  * 权限来自 **query 的 ``restrict``**（默认受限，``restrict=0`` 放开），
    而 ``RESTRICT_WORKSPACE_IN_BACKEND`` 环境变量**不参与**这两个 endpoint
    （move/copy/search 用的是环境变量，content/download 用的是 query —— 这个
    差别是原有的，别被“顺手统一”掉）；

以及共同的读取/发送链路：200 全量、206 分段（含 416）、``Accept-Ranges``、
缺 ``path``/不是文件/不存在/越界的 400 文案、stat 失败的 500、以及日志里
``content`` / ``download`` 各自的原案。
"""

import json
import logging
import os
import urllib.error
import urllib.parse
import urllib.request
from unittest.mock import patch

import pytest

import runtime.handler_workspace as hw
from runtime.registry import ModelRegistry, ToolRegistry
from runtime.runtime import Runtime
from runtime.server import RuntimeHTTPServer
from runtime.workspace_manager import WorkspaceManager

OUTSIDE_TEXT = "0123456789"


@pytest.fixture()
def ws_root(tmp_path):
    root = tmp_path / "ws"
    (root / "docs").mkdir(parents=True)
    (root / "docs" / "note.txt").write_text(OUTSIDE_TEXT, encoding="utf-8")
    (root / "docs" / "报告.txt").write_text("中文内容", encoding="utf-8")
    (root / "docs" / "sub").mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("outside-the-workspace", encoding="utf-8")
    return root


@pytest.fixture()
def server(tmp_path, ws_root, monkeypatch):
    """真 HTTP server + 真 WorkspaceManager（工作区在 tmp_path，本轮跑在 /dev/shm）。

    ``_get_workspace_manager()`` 缓存在内部的 ``_ThreadingHTTPServer`` 上，所以
    manager 要挂在 ``srv._server`` 上（生产代码也是在那里惰性建的）。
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


def _get(srv, path, headers=None):
    req = urllib.request.Request(
        f"http://127.0.0.1:{srv.port}{path}", headers=headers or {}, method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, dict(resp.headers), resp.read()
    except urllib.error.HTTPError as exc:
        body = exc.read()
        try:
            return exc.code, dict(exc.headers), json.loads(body)
        except ValueError:
            return exc.code, dict(exc.headers), body


def _q(path: str) -> str:
    return urllib.parse.quote(path, safe="")


class TestDispositionIsTheOnlyRealDifference:
    def test_content_sends_no_content_disposition_at_all(self, server, ws_root):
        status, headers, body = _get(
            server, f"/v1/workspace/content?path={_q(str(ws_root / 'docs' / 'note.txt'))}"
        )
        assert status == 200
        assert body == OUTSIDE_TEXT.encode("utf-8")
        assert headers["Content-Type"] == "text/plain"
        # 预览：没有 Content-Disposition，浏览器才会原地渲染
        assert "Content-Disposition" not in headers

    def test_download_sends_attachment_with_rfc5987_name(self, server, ws_root):
        target = ws_root / "docs" / "报告.txt"
        status, headers, body = _get(
            server, f"/v1/workspace/download?path={_q(str(target))}"
        )
        assert status == 200
        assert body == "中文内容".encode("utf-8")
        disposition = headers["Content-Disposition"]
        assert disposition.startswith("attachment;")
        # 非 latin-1 文件名走 RFC 5987 的 filename*，filename= 只是 ASCII 兜底
        assert "filename*=UTF-8''" in disposition
        assert "%E6%8A%A5%E5%91%8A.txt" in disposition

    def test_thumbnail_is_content_not_download(self, server, ws_root):
        """``/v1/workspace/thumbnail`` 转调 content（§5.1 的 TODO 未做），行为跟
        content 一致：没有 attachment 头。"""
        status, headers, body = _get(
            server, f"/v1/workspace/thumbnail?path={_q(str(ws_root / 'docs' / 'note.txt'))}"
        )
        assert status == 200
        assert body == OUTSIDE_TEXT.encode("utf-8")
        assert "Content-Disposition" not in headers


class TestRangeServingOnBothPaths:
    @pytest.mark.parametrize("endpoint,disposition_expected", [
        ("content", False),
        ("download", True),
    ])
    def test_partial_content_is_206_with_ranges(self, server, ws_root, endpoint,
                                                disposition_expected):
        target = ws_root / "docs" / "note.txt"
        status, headers, body = _get(
            server,
            f"/v1/workspace/{endpoint}?path={_q(str(target))}",
            headers={"Range": "bytes=2-4"},
        )
        assert status == 206
        assert body == OUTSIDE_TEXT[2:5].encode("utf-8")
        assert headers["Content-Range"] == f"bytes 2-4/{len(OUTSIDE_TEXT)}"
        assert headers["Content-Length"] == "3"
        assert headers["Accept-Ranges"] == "bytes"
        assert ("Content-Disposition" in headers) is disposition_expected

    @pytest.mark.parametrize("endpoint", ["content", "download"])
    def test_unsatisfiable_range_is_416_not_a_full_body(self, server, ws_root, endpoint):
        target = ws_root / "docs" / "note.txt"
        status, _headers, body = _get(
            server,
            f"/v1/workspace/{endpoint}?path={_q(str(target))}",
            headers={"Range": f"bytes={len(OUTSIDE_TEXT) + 10}-"},
        )
        assert status == 416
        assert body == b"" or isinstance(body, dict)

    @pytest.mark.parametrize("endpoint", ["content", "download"])
    def test_no_range_header_means_a_full_200(self, server, ws_root, endpoint):
        target = ws_root / "docs" / "note.txt"
        status, headers, body = _get(
            server, f"/v1/workspace/{endpoint}?path={_q(str(target))}"
        )
        assert status == 200
        assert headers["Content-Length"] == str(len(OUTSIDE_TEXT))
        assert "Content-Range" not in headers


class TestPermissionComesFromTheQuery:
    """权限差异保留：这两个 endpoint 只认 query 的 ``restrict``。"""

    def test_outside_the_workspace_is_denied_by_default(self, server, tmp_path):
        status, _headers, body = _get(
            server, f"/v1/workspace/content?path={_q(str(tmp_path / 'outside.txt'))}"
        )
        assert status == 400
        assert body["error"] == "Access denied: path is outside workspace"

    def test_restrict_0_opens_it_up_on_both_paths(self, server, tmp_path):
        for endpoint in ("content", "download"):
            status, _headers, body = _get(
                server,
                f"/v1/workspace/{endpoint}?path={_q(str(tmp_path / 'outside.txt'))}&restrict=0",
            )
            assert status == 200, endpoint
            assert body == b"outside-the-workspace"

    def test_the_backend_env_flag_does_not_apply_here(self, server, tmp_path, monkeypatch):
        """``RESTRICT_WORKSPACE_IN_BACKEND`` 管的是 move/copy/search，不是这里：
        query 里 ``restrict=0`` 照样放行（原行为，别被统一成环境变量）。"""
        monkeypatch.setenv("RESTRICT_WORKSPACE_IN_BACKEND", "1")
        status, _headers, body = _get(
            server,
            f"/v1/workspace/content?path={_q(str(tmp_path / 'outside.txt'))}&restrict=0",
        )
        assert status == 200
        assert body == b"outside-the-workspace"


class TestFailurePaths:
    @pytest.mark.parametrize("endpoint", ["content", "download"])
    def test_missing_path_parameter_is_400(self, server, endpoint):
        status, _headers, body = _get(server, f"/v1/workspace/{endpoint}")
        assert status == 400
        assert body["error"] == "Missing 'path' parameter"

    @pytest.mark.parametrize("endpoint", ["content", "download"])
    def test_a_directory_is_not_a_file(self, server, ws_root, endpoint):
        status, _headers, body = _get(
            server, f"/v1/workspace/{endpoint}?path={_q(str(ws_root / 'docs' / 'sub'))}"
        )
        assert status == 400
        assert "File does not exist" in body["error"]

    @pytest.mark.parametrize("endpoint", ["content", "download"])
    def test_manager_value_error_passes_through_verbatim(self, server, ws_root, endpoint):
        missing = ws_root / "docs" / "gone.txt"
        status, _headers, body = _get(
            server, f"/v1/workspace/{endpoint}?path={_q(str(missing))}"
        )
        assert status == 400
        assert body["error"] == f"Path does not exist: {missing}"

    @pytest.mark.parametrize("endpoint", ["content", "download"])
    def test_stat_failure_is_a_500_without_leaking_detail(self, server, ws_root, endpoint,
                                                          monkeypatch):
        """文件在 ``get_file_info`` 之后才“消失”：stat 抛 OSError → 500 固定文案。

        用替身只替换本模块看到的 ``os.stat``（``os.path.isfile`` 保持真实现），
        所以走到的确实是 handler 里那个 ``except OSError`` 分支，而不是前面的
        “不是文件”分支。
        """
        target = ws_root / "docs" / "note.txt"

        class _StatAfterItVanished:
            """``os`` 替身：``path``/``environ`` 原样转发，只有 ``stat`` 失败。"""

            def __init__(self, real):
                self._real = real

            def __getattr__(self, name):
                return getattr(self._real, name)

            def stat(self, *args, **kwargs):
                raise OSError("No such file or directory")

        monkeypatch.setattr(hw, "os", _StatAfterItVanished(os))
        status, _headers, body = _get(
            server, f"/v1/workspace/{endpoint}?path={_q(str(target))}"
        )
        assert status == 500
        assert body["error"] == "Failed to stat file"
        assert "No such file" not in json.dumps(body)

    @pytest.mark.parametrize("endpoint,expected_logger_text", [
        ("content", "Workspace content error: boom"),
        ("download", "Workspace download error: boom"),
    ])
    def test_the_log_line_still_names_the_endpoint(self, server, ws_root, endpoint,
                                                   expected_logger_text, caplog):
        """日志合并成 ``"Workspace %s error: %s"`` 后，落盘的字面文案必须不变。"""

        class _Boom:
            def get_file_info(self, path, restrict_workspace=True):
                raise RuntimeError("boom")

        server._server._workspace_manager = _Boom()
        with caplog.at_level(logging.ERROR, logger="runtime.server"):
            status, _headers, body = _get(server, f"/v1/workspace/{endpoint}?path=x")
        assert status == 500
        assert body["error"] == "Internal server error"
        assert expected_logger_text in caplog.text
