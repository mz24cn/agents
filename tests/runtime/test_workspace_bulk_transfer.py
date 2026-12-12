"""``WorkspaceManager.move_files`` / ``copy_files`` 的行为契约（R7 manager 侧）。

handler 侧的成对重复已经在 ``_workspace_transfer`` 收掉（见
``tests/test_workspace_move_copy_endpoints.py``）；这里钉的是 manager 侧合并进
``_bulk_transfer`` 之后仍然不变的东西：

  * 结果字段名：``moved`` / ``copied``（不是同一个 key）；
  * per-path 错误的形状与文案：不存在 / ``samefile`` 自指 / 冲突（带
    ``conflict: True``）/ 越权（``ValueError`` 原文）/ ``PermissionError``
    固定文案 / 其它异常原文 —— 全都进 ``errors``，HTTP 层还是 200；
  * 整体失败才抛 ``ValueError``：目标不是目录；
  * **保留的不对称**：只有 move 拒绝「目录移进自己」，copy 没有这道检查。
    下面两个用例把这条差异钉成事实（不是把它抹平）。
"""

import os

import pytest

from runtime.workspace_manager import WorkspaceManager


@pytest.fixture()
def tree(tmp_path):
    root = tmp_path / "ws"
    (root / "a" / "deep").mkdir(parents=True)
    (root / "a" / "deep" / "f.txt").write_text("deep", encoding="utf-8")
    (root / "a" / "note.txt").write_text("hello", encoding="utf-8")
    (root / "b").mkdir()
    (root / "b" / "note.txt").write_text("existing", encoding="utf-8")  # 冲突用例用
    (root / "c").mkdir()  # 空目标：成功路径用例用
    outside = tmp_path / "outside.txt"
    outside.write_text("outside", encoding="utf-8")
    return {"root": root, "outside": outside}


def _mgr(root):
    return WorkspaceManager(str(root))


class TestSuccessPaths:
    def test_move_a_file_renames_the_key_and_empties_the_source(self, tree):
        mgr = _mgr(tree["root"])
        out = mgr.move_files([str(tree["root"] / "a" / "note.txt")], str(tree["root"] / "c"))
        assert out["errors"] == []
        assert [i["name"] for i in out["moved"]] == ["note.txt"]
        assert out["moved"][0]["is_dir"] is False
        assert not (tree["root"] / "a" / "note.txt").exists()
        assert (tree["root"] / "c" / "note.txt").read_text(encoding="utf-8") == "hello"

    def test_copy_keeps_the_source_and_uses_the_copied_key(self, tree):
        mgr = _mgr(tree["root"])
        out = mgr.copy_files([str(tree["root"] / "a" / "note.txt")], str(tree["root"] / "b"),
                             overwrite=True)
        assert out["errors"] == []
        assert [i["name"] for i in out["copied"]] == ["note.txt"]
        assert (tree["root"] / "a" / "note.txt").exists()
        assert (tree["root"] / "b" / "note.txt").read_text(encoding="utf-8") == "hello"

    def test_move_a_directory_takes_the_subtree_with_it(self, tree):
        mgr = _mgr(tree["root"])
        out = mgr.move_files([str(tree["root"] / "a")], str(tree["root"] / "b"))
        assert out["errors"] == []
        assert (tree["root"] / "b" / "a" / "deep" / "f.txt").read_text(encoding="utf-8") == "deep"
        assert not (tree["root"] / "a").exists()

    def test_copy_a_directory_walks_the_tree(self, tree):
        mgr = _mgr(tree["root"])
        out = mgr.copy_files([str(tree["root"] / "a")], str(tree["root"] / "b"))
        assert out["errors"] == []
        assert (tree["root"] / "b" / "a" / "deep" / "f.txt").read_text(encoding="utf-8") == "deep"
        assert (tree["root"] / "a" / "deep" / "f.txt").exists()

    def test_move_with_overwrite_replaces_the_target(self, tree):
        mgr = _mgr(tree["root"])
        out = mgr.move_files([str(tree["root"] / "a" / "note.txt")], str(tree["root"] / "b"),
                             overwrite=True)
        assert out["errors"] == []
        assert (tree["root"] / "b" / "note.txt").read_text(encoding="utf-8") == "hello"

    def test_copy_with_overwrite_replaces_contents_not_the_directory(self, tree):
        """copy 的覆盖语义是「逐子项覆盖写」，不是先删整目录（与 move 不同）。"""
        mgr = _mgr(tree["root"])
        (tree["root"] / "b" / "a").mkdir()
        (tree["root"] / "b" / "a" / "keep.txt").write_text("keep", encoding="utf-8")
        out = mgr.copy_files([str(tree["root"] / "a")], str(tree["root"] / "b"), overwrite=True)
        assert out["errors"] == []
        assert (tree["root"] / "b" / "a" / "deep" / "f.txt").exists()
        assert (tree["root"] / "b" / "a" / "keep.txt").read_text(encoding="utf-8") == "keep"

    def test_each_path_is_reported_independently(self, tree):
        """一个坏路径不影响其它路径：errors 是 per-path 的，不是一次失败全崩。"""
        mgr = _mgr(tree["root"])
        out = mgr.move_files(
            [str(tree["root"] / "a" / "missing.txt"), str(tree["root"] / "a" / "note.txt")],
            str(tree["root"] / "c"),
        )
        assert len(out["moved"]) == 1
        assert len(out["errors"]) == 1
        assert "missing.txt" in out["errors"][0]["error"]


class TestFailurePaths:
    def test_destination_that_is_not_a_directory_raises(self, tree):
        """整体前置条件才抛 ValueError（handler 会把它变成 400 原文）。"""
        mgr = _mgr(tree["root"])
        with pytest.raises(ValueError) as exc:
            mgr.copy_files([str(tree["root"] / "a" / "note.txt")],
                           str(tree["root"] / "b" / "note.txt"))
        assert "Destination is not a directory" in str(exc.value)

    def test_conflict_without_overwrite_is_a_per_path_error(self, tree):
        mgr = _mgr(tree["root"])
        out = mgr.move_files([str(tree["root"] / "a" / "note.txt")], str(tree["root"] / "b"))
        assert out["moved"] == []
        assert out["errors"][0]["path"].endswith("note.txt")
        assert out["errors"][0]["conflict"] is True
        assert out["errors"][0]["error"] == "Target already exists: note.txt"
        assert (tree["root"] / "a" / "note.txt").exists()  # 没动过源

    @pytest.mark.parametrize("verb", ["move_files", "copy_files"])
    def test_target_that_is_the_source_itself(self, tree, verb):
        mgr = _mgr(tree["root"])
        out = getattr(mgr, verb)([str(tree["root"] / "a" / "note.txt")],
                                 str(tree["root"] / "a"))
        assert out["errors"][0]["error"] == "Source and target are the same path"
        assert (tree["root"] / "a" / "note.txt").exists()

    @pytest.mark.parametrize("verb", ["move_files", "copy_files"])
    def test_missing_source_is_reported_per_path(self, tree, verb):
        mgr = _mgr(tree["root"])
        out = getattr(mgr, verb)([str(tree["root"] / "nope.txt")], str(tree["root"] / "b"))
        assert out["errors"][0]["error"].startswith("Path does not exist:")

    @pytest.mark.parametrize("verb", ["move_files", "copy_files"])
    def test_source_outside_the_workspace_lands_in_errors_not_an_exception(self, tree, verb):
        """``restrict_workspace=True`` 时越权解析抛 ValueError，被同一站点的 catch
        收进 per-path errors —— 不会整个请求 500。"""
        mgr = _mgr(tree["root"])
        out = getattr(mgr, verb)([str(tree["outside"])], str(tree["root"] / "b"),
                                 restrict_workspace=True)
        assert out["errors"][0]["error"] == "Access denied: path is outside workspace"
        assert (tree["outside"]).exists()

    @pytest.mark.parametrize("verb,target_attr", [
        ("move_files", "shutil.move"),
        ("copy_files", "shutil.copytree"),
    ])
    def test_permission_error_gets_its_own_fixed_message(self, tree, verb, target_attr,
                                                         monkeypatch):
        """``PermissionError`` 有自己的固定文案（不透出 OS 的原文）。

        源用目录，保证真的走到落盘调用（move → ``shutil.move``，copy →
        ``shutil.copytree``），而不是先撞上同名冲突。
        """
        def boom(*args, **kwargs):
            raise PermissionError("denied by the os")

        monkeypatch.setattr(f"runtime.workspace_manager.{target_attr}", boom)
        mgr = _mgr(tree["root"])
        out = getattr(mgr, verb)([str(tree["root"] / "a")], str(tree["root"] / "b"))
        assert out["errors"][0]["error"] == f"Permission denied: {tree['root'] / 'a'}"

    def test_unexpected_error_text_is_reported_but_not_raised(self, tree, monkeypatch):
        def boom(*args, **kwargs):
            raise RuntimeError("filesystem said no")

        monkeypatch.setattr("runtime.workspace_manager.shutil.move", boom)
        mgr = _mgr(tree["root"])
        out = mgr.move_files([str(tree["root"] / "a" / "note.txt")], str(tree["root"] / "c"))
        assert out["moved"] == []
        assert out["errors"][0]["error"] == "filesystem said no"


class TestThePreservedAsymmetry:
    """只有 move 有「目录不能放进自己」这道检查；copy 原本就没有。

    去重时**没有**把这道检查摊给 copy：那会改变 copy 的错误语义（下面第二个用例
    记的就是今天的真实结果）。把这条不对称钉成测试，是为了以后有人统一它时必须
    显式改这里、而不是在去重里顺手改掉。
    """

    def test_move_refuses_to_put_a_directory_inside_itself(self, tree):
        mgr = _mgr(tree["root"])
        out = mgr.move_files([str(tree["root"] / "a")], str(tree["root"] / "a" / "deep"))
        assert out["errors"][0]["error"] == "Cannot move a directory into itself"

    def test_copy_does_not_have_that_check(self, tree):
        """copy 侧走的是 ``copytree``，报的是它自己的行为，不是「into itself」。

        实测（Python 3.13，探针 ``/cc/tmp/p1-final/r7_copy_into_self_probe.log`` 与
        ``r7_head_vs_now_probe.log``，后者逐项比对 HEAD 与重构后完全一致）：在源
        目录里嵌一份会一路递归到解释器的递归上限，异常被本站点的
        ``except Exception`` 收进 per-path errors —— 也就是说这道缺失的检查是个
        **既有隐患**（会在源目录下留下一百多层嵌套目录：探针里
        ``recursionlimit=1200`` 时是 201 层），不是本轮该顺手改的行为。要修它请
        显式改这里并写产品结论。
        """
        mgr = _mgr(tree["root"])
        out = mgr.copy_files([str(tree["root"] / "a")], str(tree["root"] / "a" / "deep"))
        assert not any(
            "into itself" in str(e.get("error", "")) for e in out["errors"]
        )
        assert out["copied"] == []
        assert "recursion" in out["errors"][0]["error"]
        assert (tree["root"] / "a" / "deep" / "a" / "note.txt").exists()

    def test_the_check_does_not_fire_for_a_sibling_destination(self, tree):
        """``dest_path.startswith(src_path + os.sep)`` 只挡前缀嵌套，不挡同名兄弟。"""
        mgr = _mgr(tree["root"])
        (tree["root"] / "aa").mkdir()
        out = mgr.move_files([str(tree["root"] / "a")], str(tree["root"] / "aa"))
        assert out["errors"] == []
        assert (tree["root"] / "aa" / "a" / "note.txt").exists()


class TestRestrictFlagIsStillHonoured:
    def test_restrict_off_allows_a_path_outside_the_workspace(self, tree):
        mgr = _mgr(tree["root"])
        out = mgr.copy_files([str(tree["outside"])], str(tree["root"] / "b"),
                             restrict_workspace=False)
        assert out["errors"] == []
        assert os.path.exists(tree["root"] / "b" / "outside.txt")
