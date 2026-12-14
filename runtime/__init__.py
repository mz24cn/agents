"""Agent Service - a minimal, zero-dependency agent service engine.

``import runtime`` used to execute ``runtime.runtime``, ``runtime.mcp_client``,
``runtime.skill_manager`` and ``runtime.tools`` at once, because the convenience
re-exports were plain ``from ... import ...`` lines.  The cost was paid by every
importer, including the ones that never touch any of it: importing
``runtime.builtin_tools_coding`` -- one file tool -- loaded roughly 8,400 lines
of inference machinery, and a process that only *executes* tools (a client, an
edge node answering tool calls) had to import all of it just to have the package
on its path.

The names are still here, resolved through PEP 562 module ``__getattr__``: a
plain ``from runtime import Runtime`` behaves exactly as before, but importing
``runtime.<anything else>`` no longer drags the inference stack in with it.
``tests/repo/test_execution_closure.py`` keeps that property.
"""

import importlib

# name -> module that defines it
_EXPORTS = {
    # Data models
    "Message": "runtime.models",
    "ModelConfig": "runtime.models",
    "InferenceRequest": "runtime.models",
    "InferenceResult": "runtime.models",
    "ToolConfig": "runtime.models",
    # Registries
    "ModelRegistry": "runtime.registry",
    "ToolRegistry": "runtime.registry",
    # Core runtime
    "Runtime": "runtime.runtime",
    # MCP
    "MCPClientManager": "runtime.mcp_client",
    # Skill
    "SkillManager": "runtime.skill_manager",
    # Decorators
    "register_function_tool": "runtime.tools",
    # Built-in tools
    "register_builtin_tools": "runtime.builtin_tools",
    # The HTTP server.  It was never re-exported by this module, which left the
    # single ``from runtime import RuntimeHTTPServer`` in examples/ broken; the
    # lazy table is the cheapest place to close it.
    "RuntimeHTTPServer": "runtime.server",
}

__all__ = list(_EXPORTS)


def __getattr__(name):
    """Import the defining module the first time a public name is used.

    Only names in ``_EXPORTS`` resolve here.  Deliberately *not* a fallback that
    imports ``runtime.<name>`` on a miss: that would turn a probe into an import.
    ``tests/repo/test_py37_lazy_import_blast_radius.py`` asks
    ``getattr(runtime, "category_tree_builder", None)`` precisely to check whether
    a module is already loaded, and a lazy-import fallback would silently answer
    "yes" by loading it.  ``from runtime import <submodule>`` still works -- that
    goes through the import machinery, as in any other package.
    """
    module = _EXPORTS.get(name)
    if module is None:
        raise AttributeError("module 'runtime' has no attribute %r" % name)
    value = getattr(importlib.import_module(module), name)
    globals()[name] = value  # subsequent lookups skip __getattr__
    return value


def __dir__():
    import pkgutil

    submodules = [m.name for m in pkgutil.iter_modules(__path__)]
    return sorted(set(list(globals()) + list(_EXPORTS) + submodules))
