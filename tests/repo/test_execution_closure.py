#!/usr/bin/env python3
"""The tool-execution side must not import the inference side.

Measurements before this guard existed: ``import runtime.builtin_tools`` -- the
module that holds ``read_file``, ``exec_shell``, ``edit_file`` -- loaded **43 of
the 47 files** in ``runtime/``, 54,524 lines, including the model layer, the
session manager, the agent manager and group chat.  The reason was not that the
tools needed any of it.  Four edges did it:

  * the tool modules imported ``runtime.runtime`` for timeouts and abort hooks
    -> now ``runtime.exec_policy``;
  * ``exec_cli`` reached the PTY registry through ``server`` / ``server_state``
    -> now ``runtime.terminal_hub``;
  * ``write_file`` / ``edit_file`` / ``undo`` reached the file journal through
    ``runtime.context_manager``, which also drags in context compression -> now
    ``runtime.file_journal``;
  * the tool facade imported ``builtin_tools_agent`` (``delegate`` / ``talk_to``)
    at module level, and that needs the agent manager and group chat -> now
    imported inside ``register_builtin_tools``;
  * ``runtime/__init__.py`` re-exported ``Runtime`` / ``MCPClientManager`` /
    ``SkillManager`` eagerly, so *any* ``import runtime.<anything>`` paid for the
    inference stack -> now resolved through PEP 562 module ``__getattr__``.

After: ``runtime.builtin_tools`` closes over 11 modules / ~10,200 lines, and
``runtime.builtin_tools_coding`` over 5 modules / ~6,500 lines, with no provider,
session, agent or server module anywhere in the closure.  (``runtime.models`` is
shared dataclasses, ``runtime.store`` is stdlib + ``common`` only.)  That is what
lets a process which only executes tools -- a client answering handed-back tool
calls, an edge node -- load the executors without a model provider, an API key or a
running service.

These edges are not obvious from reading the tool code, and each of them was
re-introducible by a one-line convenience import.  So they are asserted here,
statically: no import is executed, function-level lazy imports are followed like
the real import graph would, and the check is a name test rather than a path
test -- moving files around buys nothing on its own, the edges are what matter.
"""

import ast
import importlib
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
RUNTIME = ROOT / "runtime"

# What a tool executor needs.  Everything reachable from these must stay on the
# execution side.
EXECUTION_SEEDS = (
    "runtime.builtin_tools",          # the tool facade
    "runtime.builtin_tools_coding",   # read/write/edit/search/exec_shell/undo
    "runtime.builtin_tools_misc",     # exec_cli / fetch / read_image
    "runtime.exec_policy",            # call deadline + abort hooks
    "runtime.file_journal",           # what a turn changed, and how to undo it
    "runtime.terminal_hub",           # the PTY registry exec_cli drives
    "runtime.client_tools",           # the catalogue clients answer locally
    "runtime.tools",                  # registry helpers used by every caller
)

# Inference and service process machinery.  If one of these shows up in the
# closure above, some tool has reached across the boundary again.
INFERENCE_SIDE = {
    "runtime.runtime",
    "runtime.protocols",
    "runtime.model_probe",
    "runtime.session_manager",
    "runtime.session_lifecycle",
    "runtime.session_deletion",
    "runtime.session_turn_journal",
    "runtime.agent_manager",
    "runtime.agent_stream",
    "runtime.group_chat",
    "runtime.server",
    "runtime.server_state",
    "runtime.server_shared",
    "runtime.context_manager",
    "runtime.context_compression",
    "runtime.context_turn_lifecycle",
    "runtime.builtin_tools_agent",
    "runtime.skill_manager",
    "runtime.mcp_client",
    "runtime.auth_manager",
    "runtime.prompt_template_manager",
    "runtime.category_tree_builder",
    "runtime.remote_tool_proxy",
    "runtime.remote_env_manager",
    "runtime.env_manager",
    "runtime.tunnel_manager",
    "runtime.terminal_env_bridge",
    "runtime.workspace_store",
}
INFERENCE_SIDE |= {"runtime.handler_" + suffix for suffix in (
    "base", "api", "infer", "asr", "workspace", "tunnel",
)}

# Measured 2026-12-13: 10,045 lines.  Generous enough to absorb a new tool,
# tight enough to make a re-introduced edge (runtime.runtime is 5,353 lines on
# its own) fail loudly.  Raise it deliberately, never silently.
CLOSURE_LINE_BUDGET = 11_000

# The one edge that crosses on purpose.  ``register_builtin_tools`` imports the
# agent-invocation tools from inside the function, so a caller that only needs
# the executors never pays for them, while the service still registers
# ``delegate`` / ``talk_to`` exactly as before.  A separate test below pins that
# this stays a function-level import.
ALLOWED_EDGES = {
    ("runtime.builtin_tools", "runtime.builtin_tools_agent"),
}


def _module_path(dotted: str) -> Path:
    return RUNTIME / (dotted.split(".", 1)[1] + ".py")


def _imported_names(tree: ast.AST) -> set:
    """Every ``runtime.*`` name ``tree`` imports, including inside functions.

    Imports are absolute throughout ``runtime/`` and none of the execution-side
    modules build an import name dynamically, so this walk is the real graph.
    """
    found = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            if node.module and node.module.startswith("runtime."):
                found.add(node.module)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.startswith("runtime."):
                    found.add(alias.name)
    return found


def _top_level_imports(tree: ast.AST) -> set:
    """Only the imports at module level (not inside a function)."""
    found = set()
    for node in tree.body:
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                base = (getattr(node, "module", None) or alias.name)
                if base.startswith("runtime."):
                    found.add(base)
    return found


def closure_of(seeds) -> dict:
    """Follow the real import graph from ``seeds`` (statically, no execution).

    Edges listed in ``ALLOWED_EDGES`` are not followed: they exist so the service
    can register the inference-side tools through the same entry point, and are
    checked separately.
    """
    seen, queue = set(), list(seeds)
    closure = {}
    while queue:
        dotted = queue.pop()
        if dotted in seen:
            continue
        seen.add(dotted)
        path = _module_path(dotted)
        if not path.exists():  # a package, or a module outside runtime/
            continue
        closure[dotted] = path
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for imported in sorted(_imported_names(tree) - seen):
            if (dotted, imported) in ALLOWED_EDGES:
                continue
            queue.append(imported)
    return closure


def _lines(paths) -> int:
    return sum(len(p.read_text(encoding="utf-8").splitlines()) for p in paths)


@pytest.fixture(scope="module")
def execution_closure() -> dict:
    return closure_of(EXECUTION_SEEDS)


def test_execution_seeds_do_not_reach_the_inference_side(execution_closure):
    offenders = sorted(set(execution_closure) & INFERENCE_SIDE)
    assert not offenders, (
        "the tool-execution side imports inference/service machinery: %s. "
        "Each of these edges has already been cut once (exec_policy, "
        "terminal_hub, file_journal, lazy agent tools, lazy runtime "
        "__init__) -- see this file's docstring for why." % ", ".join(offenders)
    )


def test_closure_stays_within_its_line_budget(execution_closure):
    total = _lines(execution_closure.values())
    assert total <= CLOSURE_LINE_BUDGET, (
        "the tool-execution closure grew to %d lines (budget %d, modules: %s). "
        "If the growth is legitimate, raise CLOSURE_LINE_BUDGET in this file "
        "and say so in the commit message." % (
            total, CLOSURE_LINE_BUDGET, ", ".join(sorted(execution_closure)),
        )
    )


def test_tool_facade_does_not_import_the_agent_tools_at_module_level():
    """``delegate`` / ``talk_to`` are registered, not imported, by the facade.

    Registration is a service-side act and belongs in ``register_builtin_tools``;
    importing the module is an execution-side act and must not be its price.
    """
    tree = ast.parse((RUNTIME / "builtin_tools.py").read_text(encoding="utf-8"))
    assert "runtime.builtin_tools_agent" not in _top_level_imports(tree), (
        "runtime/builtin_tools.py must import builtin_tools_agent inside "
        "register_builtin_tools(), not at module level"
    )


def test_registration_entry_point_is_unchanged():
    """One entry point registers everything, agent tools included.

    The facade no longer *exposes* ``delegate`` / ``talk_to`` as module
    attributes -- that is the point of the lazy import -- so what has to be
    asserted is the behaviour callers depend on: ``register_builtin_tools`` still
    hands back every built-in id, agent tools included.
    """
    sys.path.insert(0, str(ROOT))
    from runtime.registry import ToolRegistry
    import runtime.builtin_tools as facade

    registry = ToolRegistry()
    ids = facade.register_builtin_tools(registry)
    for name in ("read_file", "write_file", "edit_file", "search_code",
                 "exec_shell", "undo", "exec_cli", "fetch", "read_image",
                 "delegate", "talk_to", "AskUser"):
        assert registry.get(name) is not None, name
    assert set(ids) >= {"delegate", "talk_to"}

    # And the lazy edge is really lazy: importing the facade alone does not
    # import the agent-tool module.
    import sys as _sys
    assert "runtime.builtin_tools_agent" in _sys.modules, (
        "register_builtin_tools() was expected to import it"
    )


def test_importing_the_facade_alone_does_not_import_the_agent_tools():
    """The same check, in a clean interpreter (sys.modules is process state)."""
    code = (
        "import sys; sys.path.insert(0, %r); "
        "import runtime.builtin_tools; "
        "print(any(m in sys.modules for m in ("
        "    'runtime.builtin_tools_agent', 'runtime.group_chat', 'runtime.server_state')))"
    ) % str(ROOT)
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "False", (
        "importing runtime.builtin_tools pulled in the agent-tool module: %s"
        % result.stdout
    )


def test_the_package_init_stays_import_free():
    """``import runtime`` must not execute any module of the package.

    This is the load-bearing part of the split: with a plain
    ``from runtime.runtime import Runtime`` at the top of ``runtime/__init__.py``,
    *every* ``import runtime.<anything>`` pays for the inference stack again, and
    nothing in the tool code shows it.  The names stay importable through the
    ``_EXPORTS`` table instead.
    """
    tree = ast.parse((RUNTIME / "__init__.py").read_text(encoding="utf-8"))
    eager = sorted(n for n in _top_level_imports(tree) if n.startswith("runtime."))
    assert not eager, (
        "runtime/__init__.py imports %s at module level; add the name to "
        "_EXPORTS so it resolves on first use" % ", ".join(eager)
    )


_STANDALONE = tuple(sorted(set(EXECUTION_SEEDS) | {
    "runtime.common", "runtime.models", "runtime.registry",
}))


@pytest.mark.parametrize("dotted", _STANDALONE)
def test_each_execution_module_imports_on_its_own(dotted):
    """Any one of them must import as the *first* module of the package.

    An order-dependent cycle is invisible while one entry point (``app.py``)
    always imports everything in one order, and fatal for a tool-only process --
    and on a 3.7 interpreter, which this package claims to support, whether the
    other half of a cycle is reachable depends on who was imported first, so the
    failure would not reproduce on the development interpreter at all.
    """
    code = (
        "import importlib, sys; sys.path.insert(0, %r); "
        "importlib.import_module(%r); print('ok')" % (str(ROOT), dotted)
    )
    result = subprocess.run([sys.executable, "-c", code],
                            capture_output=True, text=True)
    assert result.returncode == 0, (
        "%s cannot be imported on its own:\n%s" % (dotted, result.stderr)
    )
    assert result.stdout.strip() == "ok"


def test_runtime_package_exports_still_resolve():
    """PEP 562 ``__getattr__`` keeps ``from runtime import Runtime`` working."""
    sys.path.insert(0, str(ROOT))
    import runtime

    for name in runtime.__all__:
        assert getattr(runtime, name) is not None, (
            "runtime exports %r in __all__ but the lazy lookup failed" % name
        )
    assert callable(runtime.register_builtin_tools)
    assert set(runtime.__all__) == set({
        "Message", "ModelConfig", "InferenceRequest", "InferenceResult",
        "ToolConfig", "ModelRegistry", "ToolRegistry", "Runtime",
        "MCPClientManager", "SkillManager", "register_function_tool",
        "register_builtin_tools", "RuntimeHTTPServer",
    })
    # Submodules resolve the normal way, through the import machinery.  They are
    # deliberately *not* reachable as bare attributes of an un-imported package:
    # __getattr__ must stay side-effect free, or probing whether a module is
    # loaded would load it (see runtime/__init__.py).
    from runtime import builtin_tools_coding as tools_module
    assert tools_module.__name__ == "runtime.builtin_tools_coding"
    with pytest.raises(AttributeError):
        runtime.NoSuchThing


# Names that moved out of a module, and the module that used to define them.
# Names that were cut out of one module and into another, paired with the module that
# now defines them.  Each extraction first kept a re-export block in its old home "so
# existing importers keep working"; that block has since been retired, so the guard is
# now the stronger one: the name's home is where importers point, and the old module
# neither re-exports it nor needs it.
#
# Only names that the old module itself does NOT call are listed.  ``_TOOL_ABORT_HOOKS``
# is deliberately not aliased anywhere: patching or clearing a second binding of that
# dict would silently miss the live registry.  ``TOOL_EXEC_TIMEOUT`` /
# ``EXEC_DEFAULT_TIMEOUT`` are env-variable names read per call, not module attributes.
_EXTRACTED_NAMES = {
    "runtime/runtime.py": ("exec_policy", (
        "TOOL_EXEC_TIMEOUT_HEADROOM", "register_tool_abort_hook",
        "_get_tool_exec_timeout",
    )),
    "runtime/context_manager.py": ("file_journal", (
        "undo_latest_file_journal_turn", "get_file_journals_list",
        "get_file_journal_diff",
    )),
    "runtime/server_state.py": ("terminal_hub", (
        "_terminal_sessions", "get_or_create_terminal", "read_terminal_tail",
        "get_terminal_for_session",
    )),
}


def _python_sources():
    for base in ("app.py", "runtime", "tests", "tui", "examples", "accessories"):
        path = ROOT / base
        if path.is_file():
            yield path
            continue
        for root, dirs, files in os.walk(path):
            dirs[:] = [d for d in dirs if d != "__pycache__"]
            for name in files:
                if name.endswith(".py"):
                    yield os.path.join(root, name)


@pytest.mark.parametrize("rel", sorted(_EXTRACTED_NAMES))
def test_extracted_names_are_imported_from_their_real_home(rel):
    """An extraction is a move, not a rename kept alive by an alias block.

    Nothing may ask the old module for a name that lives elsewhere now: a re-export
    hides the boundary (and a monkeypatch of the alias misses the live binding), so the
    import statement itself is what says where a name comes from.
    """
    defining, names = _EXTRACTED_NAMES[rel]
    wanted = set(names)
    offenders = []
    for source in _python_sources():
        rel_path = os.path.relpath(source, ROOT)
        if rel_path == rel:
            continue
        tree = ast.parse(Path(source).read_text(encoding="utf-8"), filename=str(source))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module == "runtime.%s" % rel.split("/")[1][:-3]:
                for alias in node.names:
                    if alias.name in wanted:
                        offenders.append("%s imports %s from the old home" % (rel_path, alias.name))
    assert not offenders, "; ".join(offenders)

    # ...and the old home no longer carries them, while the real home still defines them.
    tree = ast.parse((ROOT / rel).read_text(encoding="utf-8"))
    exported = set()
    for node in tree.body:
        if isinstance(node, ast.ImportFrom) and node.module == "runtime.%s" % defining:
            exported |= {alias.name for alias in node.names}
    leaked = sorted(wanted & exported)
    assert not leaked, "%s still re-exports %s" % (rel, ", ".join(leaked))

    module = importlib.import_module("runtime.%s" % defining)
    for name in names:
        assert hasattr(module, name), "%s is missing %s" % (defining, name)


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v"]))
