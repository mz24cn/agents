"""Guard: annotations that Python 3.7 would have to evaluate stay py37-valid.

``runtime/`` has to keep importing on Python 3.7 (the lazy-load path documented
in ``runtime/__init__.py`` and pinned by ``tests/test_py37_lazy_import_blast_radius.py``).
A function annotation is only free to use ``X | Y`` / ``list[str]`` while the
module has ``from __future__ import annotations``, because then the annotation is
never evaluated.  Two things break that deal:

  * a module without the future import writing PEP 585 / PEP 604 syntax into a
    signature or a variable annotation — evaluated at ``def`` / class-body time,
    so 3.7 raises ``TypeError: 'type' object is not subscriptable`` on import;
  * ``typing.get_type_hints()`` on such a class, which evaluates the *string*
    annotations at call time and fails on 3.7 even with the future import.

The rest of py37-ness (import-time work, syntax) is covered by
``tests/test_py37_compat.py`` and ``tests/test_py37_lazy_import_blast_radius.py``;
this file only closes the annotation hole, which no runtime test can reach
because this machine runs 3.13.
"""
from __future__ import annotations

import ast
import pathlib

ROOT = pathlib.Path(__file__).resolve().parent.parent

# Only the modules a Python 3.7 process can load are in scope.  tui/ needs 3.10+
# (textual) and is excluded on purpose.
SCANNED = sorted((ROOT / "runtime").glob("*.py")) + [ROOT / "app.py"]

# Builtins that only became subscriptable in 3.9.
_SUBSCRIPTABLE_BUILTINS = {"list", "dict", "set", "tuple", "frozenset", "type"}


def _annotation_nodes(tree: ast.AST) -> list[ast.expr]:
    out: list[ast.expr] = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            args = node.args
            for group in (args.posonlyargs, args.args, args.kwonlyargs):
                for arg in group:
                    if arg.annotation is not None:
                        out.append(arg.annotation)
            for extra in (args.vararg, args.kwarg):
                if extra is not None and extra.annotation is not None:
                    out.append(extra.annotation)
            if node.returns is not None:
                out.append(node.returns)
        elif isinstance(node, ast.AnnAssign) and node.annotation is not None:
            out.append(node.annotation)
    return out


def _has_future_annotations(tree: ast.AST) -> bool:
    return any(
        isinstance(node, ast.ImportFrom)
        and node.module == "__future__"
        and any(alias.name == "annotations" for alias in node.names)
        for node in ast.walk(tree)
    )


def test_no_module_evaluates_py38plus_annotations():
    offenders = []
    for path in SCANNED:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        if _has_future_annotations(tree):
            continue
        lines = path.read_text(encoding="utf-8").splitlines()
        for annotation in _annotation_nodes(tree):
            for sub in ast.walk(annotation):
                if isinstance(sub, ast.BinOp) and isinstance(sub.op, ast.Mult):
                    offenders.append(f"{path.relative_to(ROOT)}:{sub.lineno} `{lines[sub.lineno - 1].strip()}` (X | Y)")
                elif (
                    isinstance(sub, ast.Subscript)
                    and isinstance(sub.value, ast.Name)
                    and sub.value.id in _SUBSCRIPTABLE_BUILTINS
                ):
                    offenders.append(f"{path.relative_to(ROOT)}:{sub.lineno} `{lines[sub.lineno - 1].strip()}` (builtin generic)")
    assert not offenders, "annotations a Python 3.7 import would evaluate: " + "; ".join(offenders)


def test_no_module_forces_annotation_evaluation():
    """``get_type_hints`` turns string annotations back into objects, so it is
    the one call that can defeat ``from __future__ import annotations`` on 3.7."""
    offenders = []
    for path in SCANNED:
        text = path.read_text(encoding="utf-8")
        if "get_type_hints" in text:
            offenders.append(str(path.relative_to(ROOT)))
    assert not offenders, "modules that evaluate annotations at runtime: " + ", ".join(offenders)


def test_scanned_set_is_not_silently_shrinking():
    """A renamed module would make this guard vacuous; keep the count honest."""
    assert len(SCANNED) >= 45, f"only {len(SCANNED)} modules scanned under runtime/ + app.py"
