# Feature: agent-service, Property: the Python 3.7 floor stays importable
"""
``pyproject.toml`` declares ``requires-python = ">=3.7"`` and the README states
that the runtime degrades to Python 3.7. That floor is only real if every module
on the startup import path can be *parsed* and *imported* by a 3.7 interpreter.

Two families of breakage are invisible on the 3.10+ interpreters used during
development:

  * **annotations built at import time** -- PEP 585 builtin generics
    (``list[str]``) and PEP 604 unions (``str | None``) are evaluated when the
    class body runs, i.e. while the module is still being imported. On 3.7 that
    raises ``TypeError: 'type' object is not subscriptable`` inside the
    ``import``, before ``main()`` ever runs. PEP 563
    (``from __future__ import annotations``) makes them lazy and is legal on 3.7;
  * **syntax that post-dates 3.7** -- walrus ``:=``, ``match``, positional-only
    ``/``, parenthesized ``with (a as x, b as y):``, ``{x=}`` in f-strings,
    ``dict | dict``, and an f-string whose ``{expression}`` contains a
    backslash (``f"{path.rstrip('/\\')}"``) -- the last one is a hard
    ``SyntaxError`` below 3.12, which is what makes it nasty: a module that is
    only imported *lazily* (``from runtime import category_tree_builder`` inside
    a handler) parses fine on the dev interpreter and detonates on the first
    request that reaches that route.

``ast.parse(feature_version=(3, 7))`` catches the first three of those syntax
cases but silently accepts the last three, so they are checked explicitly below
(including the f-string rule, via the AST rather than the parser).

f-strings that nest the *same* quote character (``f"{d[\"key\"]}"``, PEP 701,
3.12) are checked below too: the outer delimiter of a ``JoinedStr`` is compared
against the source text of each ``{expression}`` and format spec inside it.

Still not checked here (no reliable static hook without a real 3.7 interpreter):
post-3.7 *semantics* that are already legal syntax -- ``a | b`` with non-literal operands
(3.10 for arbitrary objects, 3.9 for dicts), ``dict |= other`` (3.9), and
``typing.get_type_hints()`` on a PEP 585 annotation, which evaluates at runtime
what PEP 563 kept lazy. The stdlib members
that do not exist on 3.7 at all (``shutil.copytree(dirs_exist_ok=...)`` is 3.8,
``str.removeprefix`` is 3.9, ``functools.cached_property`` is 3.8) *can* be
scanned statically, so they are checked below; violations that are knowingly still
present are listed in ``_POST37_API_BASELINE`` rather than ignored.

accessories/ and examples/ are excluded on purpose: they are the "full features"
tier and may require 3.10+.
"""

from __future__ import annotations

import ast
import os
import re
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# The startup import path that must survive 3.7: app.py, the runtime package,
# and the stdlib-only TUI client.
TARGETS = (
    ["app.py"]
    + sorted("runtime/" + n for n in os.listdir(os.path.join(ROOT, "runtime")) if n.endswith(".py"))
    + sorted("tui/" + n for n in os.listdir(os.path.join(ROOT, "tui")) if n.endswith(".py"))
)

# PEP 585: subscripting the builtin containers only became legal in 3.9.
_PEP585_NAMES = {"list", "dict", "set", "frozenset", "tuple", "type"}

# f-string self-documenting specifier ``f"{x=}"`` -- 3.8.
_SELF_DOC_FSTRING = re.compile(r"f[ru]?[ru]?['\"][^'\"]*\{[A-Za-z_][A-Za-z0-9_.]*=")


def _sources() -> dict:
    """Read every file on the startup import path once (shared by all tests)."""
    out = {}
    for rel in TARGETS:
        with open(os.path.join(ROOT, rel), "r", encoding="utf-8") as fh:
            out[rel] = fh.read()
    return out


SOURCES = _sources()


def _has_future_annotations(tree: ast.Module) -> bool:
    for node in tree.body:
        if isinstance(node, ast.ImportFrom) and node.module == "__future__":
            if any(alias.name == "annotations" for alias in node.names):
                return True
    return False


def _annotations_of(tree: ast.Module):
    """Yield every annotation expression -- the parts evaluated at import time
    when PEP 563 is not in effect."""
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.returns is not None:
                yield node.returns
            args = list(node.args.args) + list(node.args.kwonlyargs)
            for special in (node.args.vararg, node.args.kwarg):
                if special is not None:
                    args.append(special)
            for arg in args:
                if arg.annotation is not None:
                    yield arg.annotation
        elif isinstance(node, ast.AnnAssign) and node.annotation is not None:
            yield node.annotation


def _modern_annotation_nodes(tree: ast.Module) -> list:
    """Return (lineno, description) for annotations that 3.7 cannot build."""
    hits = []
    for ann in _annotations_of(tree):
        for sub in ast.walk(ann):
            if isinstance(sub, ast.Subscript) and isinstance(sub.value, ast.Name) \
                    and sub.value.id in _PEP585_NAMES:
                hits.append((sub.lineno, "PEP 585 %s[...]" % sub.value.id))
            elif isinstance(sub, ast.BinOp) and isinstance(sub.op, ast.BitOr):
                hits.append((sub.lineno, "PEP 604 X | Y"))
    return hits


def _post37_syntax_nodes(tree: ast.Module, source: str) -> list:
    """Syntax that ``feature_version=(3, 7)`` accepts but 3.7 cannot parse."""
    hits = []
    for node in ast.walk(tree):
        # with (a as x, b as y):  -- parenthesized multi-context, 3.9+
        if isinstance(node, (ast.With, ast.AsyncWith)) and len(node.items) > 1:
            segment = ast.get_source_segment(source, node) or ""
            if segment.lstrip().startswith("with (") or segment.lstrip().startswith("async with ("):
                hits.append((node.lineno, "parenthesized multi-context 'with (...)'"))
        # {1: 1} | {2: 2} / {1} | {2} -- dict & set union operators, 3.9+
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
            if isinstance(node.left, (ast.Dict, ast.Set, ast.List)) \
                    or isinstance(node.right, (ast.Dict, ast.Set, ast.List)):
                hits.append((node.lineno, "'|' on a dict/set literal"))
    for lineno, line in enumerate(source.splitlines(), 1):
        if _SELF_DOC_FSTRING.search(line):
            hits.append((lineno, "self-documenting f-string '{x=}'"))
    # f"{path.rstrip('/\\')}" -- below 3.12 an f-string {expression} may not
    # contain a backslash, nor span several lines. feature_version=(3,7) does
    # not model f-strings at all, so the parser check above lets these through.
    for node in ast.walk(tree):
        if not isinstance(node, ast.JoinedStr):
            continue
        for part in node.values:
            if not isinstance(part, ast.FormattedValue):
                continue
            if any(isinstance(sub, ast.Constant) and isinstance(sub.value, str)
                   and "\\" in sub.value for sub in ast.walk(part)):
                hits.append((part.lineno, "backslash inside an f-string expression"))
            elif part.value is not None and part.value.lineno != part.value.end_lineno:
                hits.append((part.lineno, "f-string expression spanning several lines"))
        # f"{d[\'key\']}" -- below 3.12 an f-string may not reuse its own quote
        # character inside {expression} or inside the format spec.  The tokenizer
        # ends the literal at the inner quote, so 3.7 reports it as an unterminated
        # expression; the parser here (3.8+) accepts it happily.
        quote = _fstring_quote(source, node)
        if quote is None:
            continue
        for part in node.values:
            if not isinstance(part, ast.FormattedValue):
                continue
            for sub in (part.value, part.format_spec):
                text = ast.get_source_segment(source, sub) if sub is not None else ""
                if text and quote in text:
                    hits.append((part.lineno,
                                 "f-string reuses its own %s quote inside an "
                                 "expression (PEP 701, Python 3.12)" % quote))
    return hits


def _fstring_quote(source: str, node: ast.JoinedStr):
    """Return the quote character that delimits this f-string literal."""
    segment = ast.get_source_segment(source, node) or ""
    match = _FSTRING_PREFIX.match(segment)
    return match.group(2) if match else None


_FSTRING_PREFIX = re.compile(r"\A([a-zA-Z]*)([\"'])")


@pytest.mark.parametrize("rel", list(SOURCES))
def test_parses_on_python_37(rel: str) -> None:
    """No syntax newer than 3.7 may appear on the startup import path."""
    source = SOURCES[rel]
    if sys.version_info < (3, 8):  # feature_version arrived in 3.8
        pytest.skip("ast.parse(feature_version=...) needs 3.8+")
    try:
        ast.parse(source, filename=rel, feature_version=(3, 7))
    except SyntaxError as exc:
        pytest.fail("%s:%d is not valid Python 3.7 syntax: %s" % (rel, exc.lineno or 0, exc.msg))


@pytest.mark.parametrize("rel", list(SOURCES))
def test_syntax_that_feature_version_misses(rel: str) -> None:
    """Cover the post-3.7 constructs ast.parse(feature_version=(3,7)) lets through."""
    tree = ast.parse(SOURCES[rel], filename=rel)
    hits = _post37_syntax_nodes(tree, SOURCES[rel])
    assert not hits, "%s uses 3.8+ syntax a 3.7 interpreter cannot parse: %s" % (
        rel, ", ".join("%s at line %d" % (what, line) for line, what in hits[:5])
    )


@pytest.mark.parametrize("rel", list(SOURCES))
def test_modern_annotations_are_lazy(rel: str) -> None:
    """A module that writes PEP 585/604 annotations must keep them unevaluated."""
    tree = ast.parse(SOURCES[rel], filename=rel)
    hits = _modern_annotation_nodes(tree)
    if not hits:
        return
    assert _has_future_annotations(tree), (
        "%s uses annotations that Python 3.7 cannot evaluate (%s), but does not "
        "start with 'from __future__ import annotations'. Without PEP 563 those "
        "expressions are built at import time and raise "
        "TypeError: 'type' object is not subscriptable on 3.7."
        % (rel, ", ".join("%s at line %d" % (what, line) for line, what in hits[:5]))
    )


# ---------------------------------------------------------------------------
# stdlib members that a 3.7 interpreter does not have at all
# ---------------------------------------------------------------------------

# call keyword -> (first version that has it, what to call it in a message)
_POST37_KEYWORDS = {
    "dirs_exist_ok": ("3.8", "shutil.copytree(dirs_exist_ok=...)"),
}

# attribute -> (allowed owners (None = any object), first version, label)
_POST37_ATTRIBUTES = {
    "cached_property": (("functools",), "3.8", "functools.cached_property"),
    "to_thread": (("asyncio",), "3.9", "asyncio.to_thread"),
    "prod": (("math",), "3.8", "math.prod"),
    "removeprefix": (None, "3.9", "str.removeprefix(...)"),
    "removesuffix": (None, "3.9", "str.removesuffix(...)"),
}

# top-level module -> first version that has it
_POST37_MODULES = {"zoneinfo": "3.9", "graphlib": "3.9"}

# (module, name) of a from-import -> (first version, label)
_POST37_FROM_IMPORTS = {
    ("functools", "cached_property"): ("3.8", "functools.cached_property"),
    ("asyncio", "to_thread"): ("3.9", "asyncio.to_thread"),
    ("math", "prod"): ("3.8", "math.prod"),
    ("importlib", "metadata"): ("3.8", "importlib.metadata"),
    ("typing", "get_origin"): ("3.8", "typing.get_origin"),
    ("typing", "get_args"): ("3.8", "typing.get_args"),
}

# Known, deliberate exceptions: file -> {name: how many occurrences are accepted}.
# A *new* use anywhere on the 3.7 path fails the test, and fixing one of these
# also fails it (stale baseline) so the entry gets removed. This keeps the debt
# visible instead of quietly spreading.
_POST37_API_BASELINE = {
    # 3.8+ keyword. Reached only by the environment-packaging path, which belongs
    # to the "full features" tier rather than the 3.7 core; fixing it properly
    # means merging trees by hand, so it stays and stays tracked here.
    "runtime/env_manager.py": {"dirs_exist_ok": 1},
}


def _post37_api_nodes(tree: ast.Module) -> list:
    """Return (name, lineno, label, first_version) for stdlib APIs 3.7 lacks."""
    hits = []
    for node in ast.walk(tree):
        if isinstance(node, ast.keyword) and node.arg in _POST37_KEYWORDS:
            version, label = _POST37_KEYWORDS[node.arg]
            hits.append((node.arg, node.lineno, label, version))
        elif isinstance(node, ast.Attribute) and node.attr in _POST37_ATTRIBUTES:
            owners, version, label = _POST37_ATTRIBUTES[node.attr]
            root = node
            while isinstance(root, ast.Attribute):
                root = root.value
            root_name = root.id if isinstance(root, ast.Name) else ""
            if owners is None or root_name in owners:
                hits.append((node.attr, node.lineno, label, version))
        elif isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split(".")[0]
                if top in _POST37_MODULES:
                    hits.append((top, node.lineno, "import %s" % alias.name,
                                 _POST37_MODULES[top]))
        elif isinstance(node, ast.ImportFrom):
            package = (node.module or "").split(".")[0]
            if package in _POST37_MODULES:
                hits.append((package, node.lineno, "from %s import ..." % node.module,
                             _POST37_MODULES[package]))
            for alias in node.names:
                known = _POST37_FROM_IMPORTS.get((node.module, alias.name))
                if known is not None:
                    hits.append((alias.name, node.lineno,
                                 "from %s import %s" % (node.module, alias.name),
                                 known[0]))
    return hits


@pytest.mark.parametrize("rel", list(SOURCES))
def test_no_stdlib_api_that_37_lacks(rel: str) -> None:
    """A name that only exists in 3.8+ must not be reachable on the 3.7 path.

    Static on purpose: the AttributeError/TypeError would otherwise only surface
    at runtime on the deployed interpreter -- in a lazily imported module, i.e.
    on the first request that happens to reach it.
    """
    tree = ast.parse(SOURCES[rel], filename=rel)
    budget = dict(_POST37_API_BASELINE.get(rel, {}))
    unexpected = []
    for name, lineno, label, version in sorted(_post37_api_nodes(tree),
                                               key=lambda h: h[1]):
        if budget.get(name, 0) > 0:
            budget[name] -= 1
            continue
        unexpected.append("%s at line %d (%s is available from Python %s)"
                          % (name, lineno, label, version))
    assert not unexpected, (
        "%s uses %s; the core runtime claims requires-python >= 3.7. Either call "
        "it behind a version check / implement the 3.7 fallback, or add it to "
        "_POST37_API_BASELINE with a reason." % (rel, "; ".join(unexpected))
    )
    stale = [name for name, left in budget.items() if left > 0]
    assert not stale, (
        "%s: _POST37_API_BASELINE still allows %s, but the file no longer uses "
        "them -- remove the entry so a future re-introduction is caught." % (rel, stale)
    )
