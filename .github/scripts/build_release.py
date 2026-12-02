#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Build the public, config-free self-extracting installer of the Agent Service.

产物与运行中实例的 ``GET /v1/setup`` 只有一处结构差别，另有两条硬性保证：

  * **不带任何配置**：payload 里 ``agents_runtime/`` 完全为空——models / tools /
    mcp_servers / prompt_templates / agents / env.json / auth_token.json 一个都不打。
    这不是"清空配置"而是"什么都不带"，所以在一个已装好的机器上重跑安装脚本
    只会升级代码，不会把用户的 ``~/.agents_runtime`` 覆盖成空表
    （见 ``EnvManager._write_runtime_configs`` 的 ``include_config=False``）。
  * **SETUP_SOURCE 预置成本仓库的 releases/latest**：默认写
    ``https://github.com/<repo>/releases/latest``。以 ``/latest`` 结尾的源会被判成
    ``runtime/static_release.py`` 那套「静态发布源」，它把原来两次 ``/v1/setup``
    请求换成本 release 里的两个静态文件，于是从公开下载站装出来的实例照样能在线
    更新（``--no-source`` 可关掉，留空等于「本机没有更新源」）。
  * **web/dist 必须是完整构建**：仓库里 ``web/dist`` 被 gitignore，CI 的
    checkout 里没有它；缺失时这里会先尝试 ``npm run build``，仍不完整就直接失败，
    而不是打出一个没有 Web UI 的安装包（``frontend_build_version`` 正是
    在线更新用来判断"前端构建是否完整"的那道闸，这里复用它）。

同一个 release 必须带齐四样东西，少一样「在线更新」就断在半路：

  * ``agent-service-setup.sh`` / ``.ps1``：装新机器用（自解压，含代码不含配置）。
  * ``release.tar.gz``：已装实例升级用的**全量无配置代码包**。静态站上没有实例在
    跑、做不出差量包，所以 ``op=delta`` 在这里等价于「取最新全量包」。
  * ``version``：等效于 ``op=hello`` 的静态版本快照（``frontend_build`` /
    ``backend_build`` 填真值，``last_config`` 留空表示「配置无需更新」）。
  * ``versions.json``：``version`` 的同内容别名，为的是浏览器点开就是可读 JSON。

用法::

    python3 .github/scripts/build_release.py                   # 版本号取 git tag
    python3 .github/scripts/build_release.py --version v0.1.0
    python3 .github/scripts/build_release.py --formats sh ps1  # 顺便出 Windows 版
    python3 .github/scripts/build_release.py --no-source       # 不预置更新源

``--smoke``（默认开）会把生成的脚本真正跑一遍：在临时目录里解压安装，检查
``app/app.py`` 与 ``web/dist/index.html`` 都到位、payload 里没有配置文件，并且
预置的 models.json 在连装两遍后原封不动；另外核一遍 ``version`` 与
``release.tar.gz`` 这对静态文件确实是被认得出的更新源、且包能解开。
"""

from __future__ import annotations

import argparse
import base64
import datetime
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile

# 这个脚本住在 ``.github/scripts/``，所以上三级才是仓库根。放这儿是有意的：
# ``_copy_project`` 的 should_exclude_dir 跳过所有点开头目录，于是它既不会被
# 打进发给用户的安装包，改动它也不会 bump backend_build 版本号。
PROJECT_ROOT = os.path.dirname(os.path.dirname(
    os.path.dirname(os.path.abspath(__file__))))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from runtime.env_manager import (  # noqa: E402
    EnvManager,
    compute_setup_versions,
    frontend_build_version,
)
from runtime.static_release import (  # noqa: E402
    is_static_release_source,
    static_release_base,
)

SOURCE_URL_PLACEHOLDER = b"__SETUP_SOURCE_URL__"
PAYLOAD_HEREDOC = "__AGENTS_TAR_GZ_BASE64__"
# 一次公开发布只需要这几个稳定文件名：GitHub Releases 的
# .../releases/latest/download/<name> 会永远指向最新一次 release 的同名 asset。
ASSET_NAMES = {"sh": "agent-service-setup.sh", "ps1": "agent-service-setup.ps1"}
# 已装实例在线更新要取的那个包：op=delta 的静态等价物（全量、无配置）。
PKG_NAME = "release.tar.gz"
# 版本快照的真名与别名。GitHub 没法给 asset 声明 Content-Type，点开 asset 只会触发
# 下载，所以同一份内容挂两个名字：`version` 给程序读，`versions.json` 给人看。
VERSION_NAME = "version"
MANIFEST_NAME = "versions.json"
# 安装脚本里 SETUP_SOURCE 的预置值。以 `/latest` 结尾就是在声明「这是个纯静态发布
# 站、上面没有实例在线」（见 runtime/static_release.py）；GitHub 会把
# /releases/latest/<X> 重定向到最新的非 draft、非 prerelease release，所以这个地址
# 不会因为版本迭代而过期，也不会把任何本地 token 带到公网。
SOURCE_URL_TMPL = "https://github.com/{slug}/releases/latest"


def fail(message: str) -> "SystemExit":
    raise SystemExit("build_release: " + message)


def run(cmd: list, cwd: str | None = None) -> None:
    print("  $ " + " ".join(cmd), flush=True)
    subprocess.run(cmd, cwd=cwd, check=True)


def resolve_version(cli_version: str) -> str:
    """Tag name for this artifact: CLI > CI env > newest reachable tag."""
    for candidate in (cli_version,
                      os.environ.get("RELEASE_VERSION", ""),
                      os.environ.get("GITHUB_REF_NAME", "")):
        candidate = (candidate or "").strip()
        if candidate:
            return candidate
    try:
        out = subprocess.run(["git", "describe", "--tags", "--abbrev=0"],
                             cwd=PROJECT_ROOT, capture_output=True, check=True)
        tag = out.stdout.decode("utf-8", "replace").strip()
        if tag:
            return tag
    except Exception:
        pass
    return "dev"


def repo_slug() -> str:
    """owner/repo from ``git remote get-url origin``, falling back to the known slug."""
    try:
        out = subprocess.run(["git", "remote", "get-url", "origin"],
                             cwd=PROJECT_ROOT, capture_output=True, check=True)
        url = out.stdout.decode("utf-8", "replace").strip()
        match = re.search(r"[/:]([^/:]+)/([^/:]+?)(?:\.git)?/?$", url)
        if match:
            return match.group(1) + "/" + match.group(2)
    except Exception:
        pass
    return "mz24cn/agents"


def ensure_frontend(build: bool) -> str:
    """Return the frontend build stamp, or "" when web/dist is absent/incomplete.

    ``frontend_build_version`` is the same gate the online updater uses: it
    requires index.html plus every asset that index.html references to exist,
    so it tells a complete build from a partial one (a failed vite build leaves
    a stale half-tree behind).
    """
    version = frontend_build_version(PROJECT_ROOT)
    if version:
        return version
    web_dir = os.path.join(PROJECT_ROOT, "web")
    if not build:
        fail("web/dist 缺失或不完整，且 --no-build 禁用了自动构建。"
             " 先在 web/ 下执行 npm ci && npm run build。")
    npm = shutil.which("npm")
    if not npm:
        fail("web/dist 缺失或不完整，且 PATH 里没有 npm 可以构建。")
    print("web/dist 缺失或不完整，构建前端 ...")
    run([npm, "ci"] if os.path.isfile(os.path.join(web_dir, "package-lock.json")) else [npm, "install"],
        cwd=web_dir)
    run([npm, "run", "build"], cwd=web_dir)
    version = frontend_build_version(PROJECT_ROOT)
    if not version:
        fail("npm run build 之后 web/dist 仍然不完整（index.html 或其引用的资源缺失）。")
    return version


def build_script(empty_data_dir: str, script_format: str, source_url: str) -> bytes:
    """Render the self-extracting installer with no configuration whatsoever.

    ``source_url`` is what the installed instance records in env.json as
    SETUP_SOURCE.  It has to be a *static release* URL (ending in ``/latest``):
    a public download site has no live instance, so ``op=hello`` / ``op=push``
    are not there, and ``runtime/static_release.py`` reads this release's
    ``version`` / ``release.tar.gz`` instead.  Passing "" on purpose leaves the
    instance with no update source at all (``--no-source``).
    """
    manager = EnvManager(os.path.join(empty_data_dir, "env.json"))
    script = manager.build_setup_script(
        project_root=PROJECT_ROOT,
        data_dir=empty_data_dir,
        runtime=None,
        prompt_template_manager=None,
        agent_manager=None,
        include_project=True,
        include_env=False,
        include_config=False,
        script_format=script_format,
    )
    if SOURCE_URL_PLACEHOLDER not in script:
        fail("生成的脚本里没有 SETUP_SOURCE 占位符，渲染器可能已改动，请核对 _render_setup_script_*")
    if source_url:
        # The placeholder sits inside single quotes in the .sh renderer and inside
        # a PowerShell single-quoted string, so a quote would end the literal and
        # run whatever follows.  A release URL never needs one of these.
        for bad in ("'", '"', "`", "$", "\n", "\r", " ", "\t"):
            if bad in source_url:
                fail(f"SETUP_SOURCE 预置值含非法字符 {bad!r}：它会被塞进安装脚本的引号里")
    return script.replace(SOURCE_URL_PLACEHOLDER, source_url.encode("utf-8"))


def payload_from_script(script: bytes, script_format: str = "sh") -> bytes:
    """Pull the embedded tar.gz back out of the generated script (verify the real artifact)."""
    text = script.decode("utf-8", "replace")
    if script_format == "sh":
        # base64 -d > "$TMPDIR/payload.tar.gz" <<'__AGENTS_TAR_GZ_BASE64__' ... heredoc term
        pattern = r"<<'" + PAYLOAD_HEREDOC + r"'\n(.*?)\n" + PAYLOAD_HEREDOC + r"\n"
    else:
        # PowerShell carries it in a single-quoted here-string; anchoring on the
        # assignment keeps the start/stop .bat here-strings out of the match.
        pattern = r"\$b64 = @'\n(.*?)\n'@"
    match = re.search(pattern, text, re.S)
    if not match:
        fail("无法从生成的脚本里取回 base64 payload。")
    return base64.b64decode(match.group(1))


def verify_payload(payload: bytes) -> "tuple[set, int]":
    """Assert the shipped tree is code+frontend only, and that no config leaked in."""
    with tarfile.open(fileobj=io.BytesIO(payload), mode="r:gz") as tar:
        names = {m.name.lstrip("./") for m in tar.getmembers() if m.isfile()}

    required = ["app/app.py", "app/runtime/server.py", "app/runtime/env_manager.py",
                "app/web/dist/index.html", "app/tui.py"]
    missing = [name for name in required if name not in names]
    if missing:
        fail("payload 缺少必要文件: " + ", ".join(missing))

    shipped_config = sorted(n for n in names if n.startswith("agents_runtime/") and n != "manifest.json")
    if shipped_config:
        fail("payload 不应带任何配置文件，却找到: " + ", ".join(shipped_config[:10]))

    for forbidden in ("app/tests/", "app/docs/", "app/examples/", "app/.git/"):
        if any(n.startswith(forbidden) for n in names):
            fail("payload 不应包含开发目录 " + forbidden)
    return names, len(names)


def build_package(empty_data_dir: str) -> bytes:
    """Full config-free code package — the static stand-in for ``op=delta``.

    Built by the very same :meth:`EnvManager.build_delta_tar` an online parent
    uses, with every lower bound at 0 (a static site has no instance to compute a
    per-client diff for, so "everything newer than nothing" is the honest
    translation) and ``include_config=False`` — an upgrade must never write the
    user's models.json, and must certainly not ship this build host's.
    """
    manager = EnvManager(os.path.join(empty_data_dir, "env.json"))
    package = manager.build_delta_tar(
        project_root=PROJECT_ROOT,
        data_dir=empty_data_dir,
        frontend_since=0,
        backend_since=0,
        config_since=0,
        include_config=False,
    )
    if not package:
        fail("release.tar.gz 是空的：没有任何可部署文件被收进包。")
    return package


def verify_package(package: bytes) -> "tuple[set, int]":
    """The update package must unpack to the same tree the installer installs."""
    with tarfile.open(fileobj=io.BytesIO(package), mode="r:gz") as tar:
        names = {m.name.lstrip("./") for m in tar.getmembers() if m.isfile()}

    required = ["app.py", "runtime/server.py", "runtime/env_manager.py",
                "web/dist/index.html", "tui.py"]
    missing = [name for name in required if name not in names]
    if missing:
        fail("release.tar.gz 缺少必要文件: " + ", ".join(missing))

    leaked = sorted(n for n in names if "agents_runtime/" in n)
    if leaked:
        fail("release.tar.gz 不该带任何配置文件，却找到: " + ", ".join(leaked[:10]))

    for forbidden in ("tests/", "docs/", "examples/", ".git/"):
        if any(n.startswith(forbidden) for n in names):
            fail("release.tar.gz 不应包含开发目录 " + forbidden)
    return names, len(names)


def _package_refs(artifacts: "list") -> "dict":
    """version 文件里的 ``packages``：哪些 asset 可以当更新包，按更新器的尝试顺序排。

    ``release.tar.gz`` 是第一选择；安装脚本里内嵌的是同一份 payload，所以也算
    （某次发布只挂了脚本、没挂 tar 时，运行时会把 payload 从脚本里取出来）。
    """
    wanted = [(PKG_NAME, "tar.gz"), (ASSET_NAMES["sh"], "sh"), (ASSET_NAMES["ps1"], "ps1")]
    refs: "dict" = {}
    for name, suffix in wanted:
        entry = next((item for item in artifacts if item.get("file") == name), None)
        if entry:
            # Keyed by suffix, not by the file extension: that is how
            # runtime.static_release reads it (tar.gz before sh before ps1) and
            # what it then fetches by name.
            refs[suffix] = {"name": entry["file"], "bytes": entry["bytes"],
                            "sha256": entry["sha256"]}
    return refs


def check_static_contract(out_dir: str, source_url: str, version: str) -> None:
    """The release directory must really work as a SETUP_SOURCE.

    A public release that ships only installers is a dead end for an installed
    instance: the updater needs ``version`` to decide whether to update and
    ``release.tar.gz`` to do it, both reachable by deriving URLs from the URL the
    installer wrote into env.json.  Checking the three files against each other
    here is what stops that contract from rotting.
    """
    if not source_url:
        print("contract   : 跳过（--no-source：安装出的实例不记录任何更新源）")
        return
    if not is_static_release_source(source_url):
        fail(f"预置的 SETUP_SOURCE {source_url!r} 不会被认成静态发布源（必须以 /latest 结尾）")
    base = static_release_base(source_url)
    for name, url_name in ((VERSION_NAME, "version"), (PKG_NAME, "release.tar.gz")):
        path = os.path.join(out_dir, name)
        if not os.path.isfile(path):
            fail(f"{source_url} 要当更新源就必须有 {name}；本次没生成")
        print(f"  · {base}/{url_name} -> {name}")

    with open(os.path.join(out_dir, VERSION_NAME), encoding="utf-8") as fh:
        snapshot = json.load(fh)
    if snapshot.get("version") != version:
        fail("version 文件里的 version 与本次 tag 不一致")
    for key in ("frontend_build", "backend_build"):
        if not snapshot.get(key):
            fail(f"version 文件的 {key} 为空 —— 已装实例会认为这个源没有可升级的前端/后端")
    if snapshot.get("last_config"):
        fail("version 文件的 last_config 非空：公开包不带配置，配置版本必须留空")

    # The updater verifies the declared digest when the version file declares one,
    # so a mismatch would look like a corrupted download on the user's machine.
    # That applies to the script fallback as much as to the tar.
    for suffix, entry in sorted((snapshot.get("packages") or {}).items()):
        name = str((entry or {}).get("name", "")).strip()
        expected = str((entry or {}).get("sha256", "")).strip()
        if not name or not expected:
            fail(f"version 文件的 packages.{suffix} 缺 name/sha256 —— 更新器没法核验")
        path = os.path.join(out_dir, name)
        if not os.path.isfile(path):
            fail(f"version 文件的 packages.{suffix} 指向 {name}，本次没有生成")
        if sha256_file(path) != expected:
            fail(f"version 文件里声明的 {name} sha256 与磁盘上的不一致")
        print("  · %s/%s -> %s (%s)" % (base, name, suffix, expected[:12] + "…"))


def smoke_install(script_path: str, script_format: str, source_url: str) -> bool:
    """Actually run the installer twice in a sandbox and check what it touched.

    The second pass is the point: re-running a public installer is the normal
    upgrade path, and it must not reset a user's ~/.agents_runtime.
    """
    if script_format != "sh":
        return False  # ps1 needs PowerShell; the runners here are Linux-only
    sandbox = tempfile.mkdtemp(prefix="agents_smoke_")
    runtime_dir = tempfile.mkdtemp(prefix="agents_smoke_rt_")
    try:
        sentinel = [{"model_id": "keep-me", "api_key": "SECRET-NOT-HERE"}]
        with open(os.path.join(runtime_dir, "models.json"), "w", encoding="utf-8") as fh:
            json.dump(sentinel, fh)

        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"),
               "HOME": os.environ.get("HOME", sandbox),
               "TMPDIR": os.environ.get("TMPDIR", "/tmp"),
               "START_AGENTS": "none",
               "AGENTS_RUNTIME_DIR": runtime_dir}
        for _pass in (1, 2):
            subprocess.run(["sh", os.path.abspath(script_path)], cwd=sandbox, env=env, check=True,
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT)

        for expect in ("agents/app.py", "agents/runtime/server.py",
                       "agents/web/dist/index.html", "start-agent-service.sh",
                       "stop-agent-service.sh"):
            if not os.path.exists(os.path.join(sandbox, expect)):
                fail("smoke 安装后缺少 " + expect)
        if not os.path.isfile(os.path.join(sandbox, "agents/web/dist/index.html")):
            fail("smoke 安装后前端 dist 不完整")

        with open(os.path.join(runtime_dir, "models.json"), encoding="utf-8") as fh:
            kept = json.load(fh)
        if kept != sentinel:
            fail("smoke: 已存在的 ~/.agents_runtime/models.json 被安装包覆盖了——"
                 "公开发包绝不能带配置")
        for unwanted in ("auth_token.json", "tools.json", "mcp_servers.json",
                         "prompt_templates.json", "agents"):
            if os.path.exists(os.path.join(runtime_dir, unwanted)):
                fail("smoke: 安装包写出了 " + unwanted)
        # env.json is the one config file a public installer may write, and only
        # for the update source: the renderer merges into an existing env.json, so
        # what lands here is SETUP_SOURCE and nothing else — no token, no models.
        env_path = os.path.join(runtime_dir, "env.json")
        if not source_url:
            if os.path.exists(env_path):
                fail("smoke: --no-source 却还是写出了 env.json")
        else:
            if not os.path.isfile(env_path):
                fail("smoke: 预置了 SETUP_SOURCE 却没有 env.json —— 装出来的实例不知道去哪检查更新")
            with open(env_path, encoding="utf-8") as fh:
                recorded = json.load(fh)
            if set(recorded) != {"SETUP_SOURCE"}:
                fail("smoke: 公开安装只该写 SETUP_SOURCE，实际写了 " + ", ".join(sorted(recorded)))
            if recorded.get("SETUP_SOURCE") != source_url:
                fail("smoke: env.json 里的 SETUP_SOURCE 不是预置的那个地址: " + repr(recorded))
        return True
    finally:
        shutil.rmtree(sandbox, ignore_errors=True)
        shutil.rmtree(runtime_dir, ignore_errors=True)


def sha256_file(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def main(argv: "list") -> int:
    parser = argparse.ArgumentParser(description="Build the config-free self-extracting installer.")
    parser.add_argument("--version", default="", help="release/tag name (default: env or newest git tag)")
    parser.add_argument("--out", default=os.path.join(PROJECT_ROOT, "dist", "release"))
    parser.add_argument("--formats", nargs="+", default=["sh"], choices=sorted(ASSET_NAMES),
                        help="installer formats to emit (sh is the one referenced by curl|sh)")
    parser.add_argument("--no-build", action="store_true", help="never run npm; fail if web/dist is incomplete")
    parser.add_argument("--no-smoke", action="store_true", help="skip running the generated installer")
    parser.add_argument("--source", default="",
                        help="SETUP_SOURCE to bake into the installer; default: this repo's releases/latest")
    parser.add_argument("--no-source", action="store_true",
                        help="bake no SETUP_SOURCE at all (installed instance then has no update source)")
    args = parser.parse_args(argv)

    version = resolve_version(args.version)
    slug = repo_slug()
    out_dir = os.path.abspath(args.out)
    if args.source:
        source_url = args.source.strip()
    elif args.no_source:
        source_url = ""
    else:
        source_url = SOURCE_URL_TMPL.format(slug=slug)

    # The payload excludes any directory named "dist"; an out dir elsewhere
    # inside the tree would otherwise get embedded into its own package.
    rel_out = os.path.relpath(out_dir, PROJECT_ROOT)
    if not rel_out.startswith("..") and rel_out.split(os.sep)[0] != "dist":
        print("warning: 输出目录 %s 在仓库内但不是 dist/，它会被打进安装包" % rel_out, file=sys.stderr)

    frontend = ensure_frontend(build=not args.no_build)
    os.makedirs(out_dir, exist_ok=True)

    empty_data = tempfile.mkdtemp(prefix="agents_release_cfg_")
    artifacts = []
    try:
        # Stamps of *this* tree, computed the same way an advertising instance
        # computes them (compute_setup_versions).  They are what the updater
        # compares against, so they must describe the files in release.tar.gz.
        versions = compute_setup_versions(EnvManager(os.path.join(empty_data, "env.json")),
                                          empty_data, PROJECT_ROOT)

        for script_format in args.formats:
            script = build_script(empty_data, script_format, source_url)
            payload = payload_from_script(script, script_format)
            names, count = verify_payload(payload)
            if script_format == "sh":
                # /bin/sh must at least parse it; POSIX-only syntax, no bashisms.
                subprocess.run(["sh", "-n", "-"], input=script, check=True)

            asset = os.path.join(out_dir, ASSET_NAMES[script_format])
            with open(asset, "wb") as fh:
                fh.write(script)
            os.chmod(asset, 0o755)
            artifacts.append({
                "file": ASSET_NAMES[script_format],
                "bytes": len(script),
                "sha256": sha256_file(asset),
                "payload_bytes": len(payload),
                "files": count,
            })
            print("%s: %.2f MB (payload %.2f MB, %d 个文件, %d 个配置文件)" % (
                ASSET_NAMES[script_format], len(script) / 1048576.0,
                len(payload) / 1048576.0, count,
                sum(1 for n in names if n.startswith("agents_runtime/"))))
            if not args.no_smoke:
                if smoke_install(asset, script_format, source_url):
                    print("  smoke: 在临时目录连装两遍通过；已存在的 ~/.agents_runtime 未被改动")

        package = build_package(empty_data)
        _pkg_names, pkg_files = verify_package(package)
        package_path = os.path.join(out_dir, PKG_NAME)
        with open(package_path, "wb") as fh:
            fh.write(package)
        artifacts.append({
            "file": PKG_NAME,
            "bytes": len(package),
            "sha256": sha256_file(package_path),
            "files": pkg_files,
        })
        print("%s: %.2f MB (%d 个文件, 升级用的全量无配置包)" % (
            PKG_NAME, len(package) / 1048576.0, pkg_files))
    finally:
        shutil.rmtree(empty_data, ignore_errors=True)

    # checksums + the version pointer.  `version` is what an installed instance
    # fetches in place of op=hello; `versions.json` is the identical file under a
    # name a human can click in the browser.  `sha256sums.txt` covers everything,
    # consumable with (cd <dir> && sha256sum -c sha256sums.txt).
    pointer = {
        "version": version,
        "repo": slug,
        "generated_at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        # These three are the updater's whole world: what this release's frontend /
        # backend / config are, formatted exactly like an instance advertises them.
        # `last_config` stays empty because this release carries no configuration,
        # which is how "config: no update needed" is expressed.
        "frontend_build": versions["frontend_build"] or frontend,
        "backend_build": versions["backend_build"],
        "last_config": versions["last_config"],
        "tz_offset": versions["tz_offset"],
        "config": False,
        "source": source_url,
        # Named per suffix, because that is how the runtime asks for a package:
        # op=delta used to answer with "delta.tar.gz", the static path now reads
        # this entry and picks up "release.tar.gz".  The installer scripts are
        # listed too: they carry the same payload, and a release that forgot
        # release.tar.gz can still update (runtime.static_release unpacks the
        # base64 payload out of the script).  tar.gz first, because that is the
        # order the updater tries them in.
        "packages": _package_refs(artifacts),
        "assets": {item["file"]: item for item in artifacts},
        "install_sh": ("curl -fsSL https://github.com/%s/releases/latest/download/%s | sh"
                       % (slug, ASSET_NAMES["sh"])),
    }
    for name in (VERSION_NAME, MANIFEST_NAME):
        with open(os.path.join(out_dir, name), "w", encoding="utf-8") as fh:
            json.dump(pointer, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
    artifacts.append({"file": VERSION_NAME, "bytes": 0,
                      "sha256": sha256_file(os.path.join(out_dir, VERSION_NAME))})
    artifacts.append({"file": MANIFEST_NAME, "bytes": 0,
                      "sha256": sha256_file(os.path.join(out_dir, MANIFEST_NAME))})

    with open(os.path.join(out_dir, "sha256sums.txt"), "w", encoding="utf-8") as fh:
        for item in artifacts:
            fh.write("%s  %s\n" % (item["sha256"], item["file"]))

    check_static_contract(out_dir, source_url, version)

    print("\nversion      : %s" % version)
    print("frontend     : %s" % pointer["frontend_build"])
    print("backend      : %s" % pointer["backend_build"])
    print("config       : none (安装不会写入 ~/.agents_runtime 任何文件)")
    print("install      : %s" % pointer["install_sh"])
    print("update source: %s" % (source_url or "(不预置：装出来的实例没有更新源)"))
    print("artifacts    : %s" % out_dir)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
