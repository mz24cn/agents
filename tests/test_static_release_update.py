# Feature: 在线更新, Scenario: SETUP_SOURCE 指向一个静态发布站（…/releases/latest）
"""公开安装出来的实例，怎么还能「检查更新 → 立即更新」。

公开 release 页面上没有任何东西在跑：那里只有 ``agent-service-setup.sh`` 这样的
文件。而在线更新原本依赖两个动态请求——

    GET <source>/v1/setup?op=hello                       问远端"你现在是什么版本"
    GET <source>/v1/setup?op=delta&frontend_build=…      让远端按本机版本算差量包

把安装脚本里预置的 SETUP_SOURCE 填成 ``https://github.com/<owner>/<repo>/releases/latest``
时，这两个请求都注定失败：没有 ``/v1/setup``，也没有实例能替本机算差量。症状是
「在线更新」按钮对着一个刚装好的实例永远转圈——安装能用，升级却只能重新下载重装。

``runtime.static_release.py`` 把这两个请求换成两个静态文件，其余流程（版本比较 →
overlay 覆盖 → 需要时 execv 重启后端）与动态源完全一致：

    GET <base>/versions.json    ← op=hello 的等价物（JSON 版本快照）
    GET <base>/release.tar.gz   ← op=delta 的等价物（全量、不含配置的 overlay tar）

GitHub Releases 只把 ``/releases/latest/download/<asset>`` 路由到 CDN，所以每个候选
地址都按「字面静态约定 → GitHub asset 路径」各试一次；静态站命中前者，GitHub 命中
后者。这些测试盯着五条边界：

  * 判定只看路径结尾（``/latest``），``/v1/setup`` 那种动态源行为一字不改；
  * 静态请求不带任何凭据：URL 里的 ``?token=`` / ``user:pass@`` 会被剥掉，也不补
    ``Authorization``——把本机服务 token 发给 github.com 纯属泄露；
  * 版本快照里的 ``last_config`` 留空就是「这次发布不带配置」，配置轴不该被误判成
    「有更新」；戳按发布机时区（``tz_offset``）折算，否则 UTC 的 release 会被
    UTC+8 的实例永远读成旧的；
  * 下载回来的东西先整体验证再落盘：坏包、装错 tag 的包（sha256 对不上 manifest）
    必须在覆盖任何文件之前被挡掉；
  * 万一某次发布只挂了 ``agent-service-setup.sh`` 没挂 ``release.tar.gz``，脚本里
    内嵌的 payload 也能拆出来当更新包，更新链不因少一个 asset 就断。
"""

from __future__ import annotations

import contextlib
import datetime
import hashlib
import io
import json
import os
import tarfile
import threading
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

import pytest

from runtime.env_manager import (
    EnvManager,
    compute_setup_versions,
    local_tz_offset_minutes,
)
from runtime.handler_api import HandlerApiMixin
from runtime.static_release import (
    PACKAGE_FILENAME,
    StaticReleaseError,
    fetch_release_package,
    fetch_release_snapshot,
    is_static_release_source,
    package_candidate_urls,
    static_release_base,
    static_update_is_current,
    version_candidate_urls,
)

# 版本快照的契约名。刻意写死字面量而不用 runtime 里的常量：契约就是这个名字，
# 常量被改坏时这里要响（version_candidate_urls 那条测试也在盯同一件事）。
MANIFEST_FILENAME = "versions.json"


# ---------------------------------------------------------------------------
# 一个最小但完整的 Agent Service 源码树（打包器只认这个形状）
# ---------------------------------------------------------------------------

def _make_tree(root: str) -> str:
    os.makedirs(os.path.join(root, "runtime"), exist_ok=True)
    os.makedirs(os.path.join(root, "web", "dist", "assets"), exist_ok=True)
    with open(os.path.join(root, "app.py"), "w", encoding="utf-8") as fh:
        fh.write("# entry\n")
    with open(os.path.join(root, "runtime", "server.py"), "w", encoding="utf-8") as fh:
        fh.write("# server\n")
    with open(os.path.join(root, "runtime", "env_manager.py"), "w", encoding="utf-8") as fh:
        fh.write("# env manager\n")
    with open(os.path.join(root, "web", "dist", "index.html"), "w", encoding="utf-8") as fh:
        fh.write('<!doctype html><script src="/assets/index-abc.js"></script>\n')
    with open(os.path.join(root, "web", "dist", "assets", "index-abc.js"), "w",
              encoding="utf-8") as fh:
        fh.write("console.log('built')\n")
    return root


def _empty_data_dir(root: str) -> str:
    """一个「什么都没配过」的 DATA_DIR：发布工具就是用这种目录去打公开包的。"""
    path = os.path.join(root, "empty_runtime")
    os.makedirs(path, exist_ok=True)
    return path


def _release_package(tree: str, data_dir: str) -> bytes:
    manager = EnvManager(os.path.join(data_dir, "env.json"))
    package = manager.build_delta_tar(
        project_root=tree,
        data_dir=data_dir,
        frontend_since=0,
        backend_since=0,
        config_since=0,
        include_config=False,
    )
    assert package, "mini 树打不出包，后面的断言就没有意义"
    return package


def _version_file(tree: str, data_dir: str, package: "bytes | None") -> dict:
    """跟 .github/scripts/build_release.py 写出的那份 versions.json 同形状。"""
    stamps = compute_setup_versions(EnvManager(os.path.join(data_dir, "env.json")),
                                    data_dir, tree)
    manifest: dict = {
        "version": "v9.9.9",
        "repo": "mz24cn/agents",
        "frontend_build": stamps["frontend_build"],
        "backend_build": stamps["backend_build"],
        # 公开发布不带配置：留空就是「配置无需更新」，这正是用户要的语义。
        "last_config": "",
        "tz_offset": local_tz_offset_minutes(),
        "config": False,
        "packages": {},
    }
    if package is not None:
        manifest["packages"]["tar.gz"] = {
            "name": PACKAGE_FILENAME,
            "bytes": len(package),
            "sha256": hashlib.sha256(package).hexdigest(),
        }
    return manifest


class _RecordingHandler(SimpleHTTPRequestHandler):
    """静态站，顺手把每个请求记下来（凭据有没有被带出去，就靠这个看）。"""

    seen: "list[tuple[str, str | None]]" = []

    def do_GET(self) -> None:  # noqa: N802 - http.server naming
        type(self).seen.append((self.path, self.headers.get("Authorization")))
        super().do_GET()

    def log_message(self, fmt: str, *args) -> None:
        pass


@contextlib.contextmanager
def _serve(directory: str):
    _RecordingHandler.seen = []
    httpd = ThreadingHTTPServer(("127.0.0.1", 0),
                               partial(_RecordingHandler, directory=str(directory)))
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        # HTTPServer has no .port; the bound address is what tells us the port.
        yield f"http://127.0.0.1:{httpd.server_address[1]}"
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


@contextlib.contextmanager
def _static_site(tmp_path, tree: str, *, package: "bytes | None" = "keep",
                 version_file: "dict | None" = "keep", script_asset: "bytes | None" = None):
    """搭一个 …/releases/latest 形状的目录：asset 挂在 latest/ 下面。"""
    data_dir = _empty_data_dir(str(tmp_path))
    site = tmp_path / "site" / "latest"
    site.mkdir(parents=True, exist_ok=True)

    if package == "keep":
        package = _release_package(tree, data_dir)
    if package:
        with open(site / PACKAGE_FILENAME, "wb") as fh:
            fh.write(package)
    manifest = _version_file(tree, data_dir, package if package else None)
    if version_file == "keep":
        with open(site / MANIFEST_FILENAME, "w", encoding="utf-8") as fh:
            json.dump(manifest, fh)
    elif version_file is not None:
        with open(site / MANIFEST_FILENAME, "w", encoding="utf-8") as fh:
            json.dump(version_file, fh)
    if script_asset:
        with open(site / "agent-service-setup.sh", "wb") as fh:
            fh.write(script_asset)
        manifest.setdefault("packages", {})["sh"] = {
            "name": "agent-service-setup.sh",
            "bytes": len(script_asset),
            "sha256": hashlib.sha256(script_asset).hexdigest(),
        }
        with open(site / MANIFEST_FILENAME, "w", encoding="utf-8") as fh:
            json.dump(manifest, fh)

    with _serve(str(tmp_path / "site")) as origin:
        yield f"{origin}/latest", manifest, package


def _tar_names(payload: bytes) -> "set[str]":
    with tarfile.open(fileobj=io.BytesIO(payload), mode="r:gz") as tar:
        return {m.name for m in tar.getmembers() if m.isfile()}


# ---------------------------------------------------------------------------
# 判定：什么时候走静态那条路
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("url,expected", [
    ("https://github.com/mz24cn/agents/releases/latest", True),
    ("https://github.com/mz24cn/agents/releases/latest/", True),
    ("https://mirror.example.com/agents/latest", True),
    # 动态源（历史形态）一字不改：/v1/setup 及其 ?token= 形式都还是 op=hello/op=delta。
    ("https://parent.example/v1/setup", False),
    ("https://parent.example/v1/setup?token=abc", False),
    ("https://github.com/mz24cn/agents/releases/tag/v0.1.0", False),
    ("", False),
    ("not a url", False),
])
def test_static_source_is_decided_by_the_latest_suffix(url: str, expected: bool) -> None:
    assert is_static_release_source(url) is expected


def test_static_base_is_the_root_that_static_files_hang_off() -> None:
    assert static_release_base(
        "https://github.com/mz24cn/agents/releases/latest/"
    ) == "https://github.com/mz24cn/agents/releases/latest"
    # 凭据在这里被剥掉：静态 asset 不需要它，带着它去拨公网就是把自己的 token 送出去。
    assert static_release_base(
        "https://as-secret:pw@github.com/mz24cn/agents/releases/latest?token=as-secret"
    ) == "https://github.com/mz24cn/agents/releases/latest"


def test_each_candidate_is_tried_both_as_file_and_as_github_asset() -> None:
    base = "https://github.com/mz24cn/agents/releases/latest"
    assert version_candidate_urls(base) == [
        f"{base}/versions.json",
        f"{base}/download/versions.json",
    ]
    urls = package_candidate_urls(base)
    assert urls[0] == f"{base}/{PACKAGE_FILENAME}"
    assert f"{base}/download/{PACKAGE_FILENAME}" in urls


# ---------------------------------------------------------------------------
# 两个静态文件 == 原来那两个请求
# ---------------------------------------------------------------------------

def test_version_file_answers_what_op_hello_used_to(tmp_path) -> None:
    tree = _make_tree(str(tmp_path / "tree"))
    with _static_site(tmp_path, tree) as (source, manifest, _package):
        snapshot = fetch_release_snapshot(static_release_base(source))
    assert snapshot["frontend_build"] == manifest["frontend_build"]
    assert snapshot["backend_build"] == manifest["backend_build"]
    # 配置轴留空 = 这次发布不带配置，不是"配置丢了"。
    assert snapshot["last_config"] == ""
    assert snapshot["tz_offset"] == manifest["tz_offset"]
    assert snapshot["static_source"] is True


def test_a_site_without_a_version_file_says_which_urls_it_tried(tmp_path) -> None:
    tree = _make_tree(str(tmp_path / "tree"))
    with _static_site(tmp_path, tree, version_file=None, package=None) as (source, _m, _p):
        with pytest.raises(StaticReleaseError) as exc:
            fetch_release_snapshot(static_release_base(source))
    attempted = exc.value.attempted
    assert attempted[0].endswith("/versions.json")
    assert any(url.endswith("/download/versions.json") for url in attempted)
    assert "HTTP 404" in str(exc.value)


def test_release_tar_replaces_the_delta_download(tmp_path) -> None:
    tree = _make_tree(str(tmp_path / "tree"))
    with _static_site(tmp_path, tree) as (source, manifest, package):
        fetched = fetch_release_package(static_release_base(source), manifest)
    names = _tar_names(fetched)
    assert {"app.py", "runtime/server.py", "web/dist/index.html"} <= names
    # 全量包只该有代码：agents_runtime/ 一条都不该出现，否则用户的 models.json 会被盖掉。
    assert not [name for name in names if name.startswith("agents_runtime/")]
    assert names == _tar_names(package)


def test_declared_digest_has_to_match_the_bytes(tmp_path) -> None:
    """manifest 声明过 sha256 就要核：这是"装错 tag / 下到一半"唯一的发现点。"""
    tree = _make_tree(str(tmp_path / "tree"))
    package = _release_package(tree, _empty_data_dir(str(tmp_path / "empty")))
    tampered = dict(_version_file(tree, _empty_data_dir(str(tmp_path / "empty2")), package))
    tampered["packages"]["tar.gz"]["sha256"] = hashlib.sha256(b"something else").hexdigest()
    with _static_site(tmp_path, tree, package=package,
                      version_file=tampered) as (source, _m, _p):
        with pytest.raises(StaticReleaseError) as exc:
            fetch_release_package(static_release_base(source), tampered)
    assert "sha256" in str(exc.value)


def test_junk_is_refused_before_anything_is_overwritten(tmp_path) -> None:
    tree = _make_tree(str(tmp_path / "tree"))
    with _static_site(tmp_path, tree, package=b"\x1f\x8bnot really a package",
                      version_file=None) as (source, _m, _p):
        with pytest.raises(StaticReleaseError) as exc:
            fetch_release_package(static_release_base(source))
    assert "tar.gz" in str(exc.value)


def test_a_setup_script_asset_can_stand_in_for_the_package(tmp_path) -> None:
    """只挂了安装脚本的那次 release，也还能升级——脚本本身就是全量包。"""
    tree = _make_tree(str(tmp_path / "tree"))
    data_dir = _empty_data_dir(str(tmp_path / "empty"))
    script = EnvManager(os.path.join(data_dir, "env.json")).build_setup_script(
        project_root=tree,
        data_dir=data_dir,
        runtime=None,
        include_project=True,
        include_env=False,
        include_config=False,
        script_format="sh",
    )
    with _static_site(tmp_path, tree, package=None, version_file=None,
                      script_asset=script) as (source, _m, _p):
        manifest = {"packages": {"sh": {"name": "agent-service-setup.sh"}}}
        package = fetch_release_package(static_release_base(source), manifest)
    names = _tar_names(package)
    # setup payload 是 app/… + agents_runtime/… + manifest.json 的形状；overlay 要的是
    # project_root 相对路径，所以 app/ 前缀必须被去掉、manifest.json 必须被丢掉。
    assert {"app.py", "runtime/server.py", "web/dist/index.html"} <= names
    assert not [name for name in names if name.startswith("app/")]
    assert "manifest.json" not in names


def test_static_requests_never_carry_this_host_credentials(tmp_path) -> None:
    tree = _make_tree(str(tmp_path / "tree"))
    with _static_site(tmp_path, tree) as (source, _manifest, _package):
        dirty = source.replace("127.0.0.1", "as-tokenvalue@127.0.0.1") + "?token=as-tokenvalue"
        assert is_static_release_source(dirty)
        fetch_release_snapshot(static_release_base(dirty))
        seen = list(_RecordingHandler.seen)
    assert seen, "没有请求就没有意义"
    for path, authorization in seen:
        assert "as-tokenvalue" not in path
        assert authorization is None


# ---------------------------------------------------------------------------
# 版本比较：静态站上没有服务端可问，只能本地比
# ---------------------------------------------------------------------------

def test_already_current_is_decided_locally_across_timezones() -> None:
    def stamp(minutes_from_now: int) -> str:
        return (datetime.datetime.now() + datetime.timedelta(minutes=minutes_from_now)
                ).strftime("%y%m%d_%H%M%S")

    # 发布机的戳是它自己时区的挂钟时间：先按 tz_offset 折回本机时区再比，否则 UTC 的
    # release 在 UTC+8 的实例上永远"更新"，每次检查都白下一遍全量包。
    utc_now = datetime.datetime.now(datetime.timezone.utc).strftime("%y%m%d_%H%M%S")
    snapshot = {"frontend_build": utc_now, "backend_build": utc_now,
                "last_config": "", "tz_offset": 0}
    local_later = stamp(600)                     # 本机比发布机新
    assert static_update_is_current(snapshot, frontend_build=local_later,
                                    backend_build=local_later) is True
    local_older = stamp(-600)
    assert static_update_is_current(snapshot, frontend_build=local_older,
                                    backend_build=local_older) is False
    # 配置轴为空不单独构成"有更新"：公开发布永远不带配置。
    assert static_update_is_current({"frontend_build": "", "backend_build": "",
                                     "last_config": "", "tz_offset": 0},
                                    frontend_build=local_older, backend_build=local_older,
                                    last_config="") is True
    # 没给本机基线（调用方明确要拉包）时不拦。
    assert static_update_is_current(snapshot) is False


# ---------------------------------------------------------------------------
# 接回 /v1/setup 那两个 op：handler 层的分支
# ---------------------------------------------------------------------------

class _StubServer:
    """够 handler 用的最小 server：一个真 EnvManager + 更新槽。"""

    def __init__(self, data_dir: str) -> None:
        self.data_dir = data_dir
        self.env_manager = EnvManager(os.path.join(data_dir, "env.json"))
        self.inference_update_lock = threading.Lock()
        self.update_in_progress = False
        self.active_infers: dict = {}
        self.active_inference_count = 0


class _Probe(HandlerApiMixin):
    """不经过 socket 的 handler：把 query 喂进去，把响应收集起来。"""

    def __init__(self, server: _StubServer, query: "dict[str, str]", command: str = "GET") -> None:
        self.server = server
        self.command = command
        self._query = dict(query)
        self.responses: "list[tuple[int, dict]]" = []

    def _get_query_param(self, key: str, default: str = "") -> str:
        return self._query.get(key, default)

    def _send_json_response(self, status: int, payload: dict) -> None:
        self.responses.append((status, payload))

    def _send_json_error(self, status: int, message: str) -> None:
        self.responses.append((status, {"error": message}))


def test_source_hello_returns_the_static_snapshot(tmp_path) -> None:
    tree = _make_tree(str(tmp_path / "tree"))
    with _static_site(tmp_path, tree) as (source, manifest, _package):
        probe = _Probe(_StubServer(_empty_data_dir(str(tmp_path / "rt"))), {"source": source})
        probe._handle_setup_source_hello()
    status, body = probe.responses[-1]
    assert status == 200
    assert body["remote"]["frontend_build"] == manifest["frontend_build"]
    assert body["remote"]["backend_build"] == manifest["backend_build"]
    assert body["remote"]["last_config"] == ""
    # local 还在：前端拿它跟 remote 并排显示，这条链没有因为换成静态源而变形。
    assert "frontend_build" in body["local"]


def test_source_hello_on_a_site_without_version_is_a_clean_502(tmp_path) -> None:
    tree = _make_tree(str(tmp_path / "tree"))
    with _static_site(tmp_path, tree, version_file=None, package=None) as (source, _m, _p):
        probe = _Probe(_StubServer(_empty_data_dir(str(tmp_path / "rt"))), {"source": source})
        probe._handle_setup_source_hello()
    status, body = probe.responses[-1]
    assert status == 502
    assert body["error"] == "source_unreachable"
    # 静态站不会拒绝授权，所以不该出现动态源那个 source_auth 分支。
    assert body["error"] != "source_auth"


def test_update_hands_the_downloaded_package_to_the_normal_overlay_step(tmp_path) -> None:
    """验证到「包已取到并整体校验过」为止。

    再往后的 overlay 覆盖会写本进程的 project_root，测试里没有"另一份本机"可以去覆盖，
    所以这一步把 _apply_setup_delta 拦下来看它收到什么：一个含代码、不含配置的 tar。
    """
    tree = _make_tree(str(tmp_path / "tree"))
    with _static_site(tmp_path, tree) as (source, manifest, package):
        applied: "list[bytes]" = []

        def capture(self, tar_data: bytes, update_lock) -> None:
            applied.append(tar_data)
            self._send_json_response(200, {"updated": True, "restart_backend": False})
            # 交还是 overlay 这一步的职责（它会一直握着槽，直到重启或覆盖完成）；
            # 这里照它的契约放开，好让下面那条"槽没有卡住"的断言有意义。
            with update_lock:
                self.server.update_in_progress = False

        probe = _Probe(_StubServer(_empty_data_dir(str(tmp_path / "rt"))), {
            "source": source,
            "frontend_build": "000101_000000",     # 本机很旧：该更新
            "backend_build": "000101_000000",
            "last_config": "",
        })
        original = HandlerApiMixin._apply_setup_delta
        HandlerApiMixin._apply_setup_delta = capture
        try:
            probe._handle_setup_update()
        finally:
            HandlerApiMixin._apply_setup_delta = original

    status, body = probe.responses[-1]
    assert status == 200 and body.get("updated") is True
    assert len(applied) == 1
    names = _tar_names(applied[0])
    assert {"app.py", "runtime/server.py", "web/dist/index.html"} <= names
    assert not [name for name in names if name.startswith("agents_runtime/")]
    assert applied[0] == package
    # 更新槽必须交还：卡在"正在更新"里，之后每次检查都会被 409 拒掉。
    assert probe.server.update_in_progress is False


def test_update_on_a_site_without_a_package_releases_the_update_slot(tmp_path) -> None:
    """取不到 version 时，静态分支自己要把更新槽还回去。

    ``_acquire_update_slot`` 已经把 ``update_in_progress`` 置真；这条分支既不交给
    overlay 步骤，也没有别的收尾点，忘了放开就会永久停在「正在更新」里，之后每次
    检查都被 409 拒掉——而用户看到的是按钮再也不亮。
    """
    tree = _make_tree(str(tmp_path / "tree"))
    with _static_site(tmp_path, tree, version_file=None, package=None) as (source, _m, _p):
        stub = _StubServer(_empty_data_dir(str(tmp_path / "rt")))
        probe = _Probe(stub, {"source": source, "frontend_build": "", "backend_build": "",
                              "last_config": ""})
        probe._handle_setup_update()
    status, body = probe.responses[-1]
    assert status == 502
    assert body["error"] == "source_unreachable"
    assert stub.update_in_progress is False
    assert stub.inference_update_lock.acquire(blocking=False) is True
    stub.inference_update_lock.release()


def test_update_on_an_up_to_date_source_downloads_nothing(tmp_path) -> None:
    tree = _make_tree(str(tmp_path / "tree"))
    data_dir = _empty_data_dir(str(tmp_path / "empty"))
    stamps = compute_setup_versions(EnvManager(os.path.join(data_dir, "env.json")),
                                    data_dir, tree)
    with _static_site(tmp_path, tree) as (source, _manifest, _package):
        probe = _Probe(_StubServer(_empty_data_dir(str(tmp_path / "rt"))), {
            "source": source,
            "frontend_build": stamps["frontend_build"],
            "backend_build": stamps["backend_build"],
            "last_config": stamps["last_config"],
        })
        probe._handle_setup_update()
    status, body = probe.responses[-1]
    assert status == 200
    assert body.get("updated") is False
    assert body.get("reason") == "already_latest"
    # 没请求过 release.tar.gz：省掉那 2 MB 才是"检查更新"能天天点的前提。
    assert not [path for path, _auth in _RecordingHandler.seen if PACKAGE_FILENAME in path]


def test_a_static_source_cannot_be_dialled_as_a_parent(tmp_path) -> None:
    """隧道复用的也是 SETUP_SOURCE：静态发布源后面没有母环境，得当场拒绝。

    公开安装出来的实例，env.json 里就是 ``…/releases/latest``。放任它去拨
    github.com 的 ``/v1/tunnel/ws``，用户看到的只是一条永远不会成功的重试循环，
    而且每次还把本机 token 往 GitHub 上送。
    """
    from runtime.tunnel_client import TunnelClient

    class _Env:
        def __init__(self, values: dict) -> None:
            self._values = values

        def read(self) -> dict:
            return dict(self._values)

    class _Srv:
        def __init__(self, values: dict) -> None:
            self._env_manager = _Env(values)

    def config_for(source: str):
        client = TunnelClient(_Srv({"TUNNEL_ENABLED": "1", "SETUP_SOURCE": source}),
                              str(tmp_path))
        return client._read_config()

    enabled, base, _token, _basic, err = config_for(
        "https://github.com/mz24cn/agents/releases/latest")
    assert enabled is True
    assert base == ""
    assert "静态发布源" in err

    # 在线母环境照旧：base / token 都正常解出来。
    _enabled, base, token, _basic, err = config_for("http://127.0.0.1:7988/v1/setup?token=t")
    assert err == "" and base == "http://127.0.0.1:7988" and token == "t"
