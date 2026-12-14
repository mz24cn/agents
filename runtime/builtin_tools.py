"""Built-in tools for the Agent Service.

Facade module: the implementations live in the sibling modules

  - runtime/builtin_tools_coding.py  (file/code/exec tools + journal infra)
  - runtime/builtin_tools_misc.py    (exec_cli / fetch / read_image)
  - runtime/builtin_tools_agent.py   (delegate / talk_to) -- inference side
  - runtime/terminal_hub.py          (the PTY registry exec_cli drives)
  - runtime/file_journal.py          (what a turn changed, and how to undo it)
  - runtime/exec_policy.py           (call deadlines + the abort-hook registry)

This module aggregates ``BUILTIN_TOOLS``, provides ``register_builtin_tools``,
and re-exports every name that other modules / tests / examples import from
``runtime.builtin_tools`` so existing ``from runtime.builtin_tools import ...``
statements keep working.

The exception is the agent-invocation tools: ``builtin_tools_agent`` is imported
inside ``register_builtin_tools`` rather than at module level.  It pulls
``server_state`` and ``group_chat`` with it, and a process that only executes
tools (a client, an edge node) has neither a Runtime nor an agent manager -- see
tests/repo/test_execution_closure.py.

``subprocess`` / ``shutil`` are kept in this namespace (and not used here)
because several tests patch the shared module objects through this facade,
e.g. ``monkeypatch.setattr(_bt.subprocess, "run", ...)`` and
``patch("runtime.builtin_tools.shutil.which", ...)``.
"""

from __future__ import annotations

import logging
import shutil  # noqa: F401  (re-exported so tests can patch through the facade)
import subprocess  # noqa: F401  (re-exported so tests can patch through the facade)

from runtime.common import _thread_local
from runtime.registry import ToolRegistry
from runtime.exec_policy import register_tool_abort_hook

# The journal machinery was cut out of the tool module into ``file_journal``; the facade
# keeps re-exporting it from there so its surface is unchanged.
from runtime.file_journal import (  # noqa: F401
    _FileJournalManager,
    _ManifestLock,
    _blob_ref_from_state,
    _capture_file_state,
    _file_mode,
    _flatten_journal_path,
    _journal_path_label,
    _journal_turn_key,
    _read_gzip_blob,
    _restore_file_state,
    _write_gzip_blob,
)
from runtime.common import atomic_write_json as _atomic_write_json  # noqa: F401
from runtime.builtin_tools_coding import (  # noqa: F401
    _Linter,
    _PathValidator,
    _REAL_TMP,
    _active_processes,
    _active_processes_lock,
    _edit_file,
    _exec_shell,
    _get_file_journal_manager,
    _read_file,
    _search_code,
    _undo,
    _validate_path,
    _was_killed_by_abort_handler,
    _write_file,
    EDIT_FILE_TOOL_CONFIG,
    EXEC_SHELL_TOOL_CONFIG,
    kill_active_process_soft,
    READ_FILE_TOOL_CONFIG,
    SEARCH_CODE_TOOL_CONFIG,
    UNDO_TOOL_CONFIG,
    WRITE_FILE_TOOL_CONFIG,
    CODING_TOOLS,
    kill_active_process,
)

from runtime.builtin_tools_misc import (  # noqa: F401
    ASKUSER_TOOL_CONFIG,
    CLI_TOOL_CONFIG,
    CLIENT_SIDE_BUILTIN_TOOLS,
    FETCH_TOOL_CONFIG,
    READ_IMAGE_TOOL_CONFIG,
    _drain_terminal_buffer,
    _exec_cli,
    _fetch_url,
    _make_read_image_fn,
    _strip_terminal_noise,
    cancel_running_command,
    execute_command_in_terminal,
    MISC_TOOLS,
)

logger = logging.getLogger("runtime.builtin_tools")

# ---------------------------------------------------------------------------
# BUILTIN_TOOLS aggregation
#
# Preserves the original registration order:
# exec_cli, fetch, read_file, write_file, edit_file, search_code, exec_shell,
# undo, read_image.  read_image's callable is injected at register time
# (runtime-dependent), so it is appended as (config, None) exactly like before.
# ---------------------------------------------------------------------------
BUILTIN_TOOLS = MISC_TOOLS + CODING_TOOLS + [(READ_IMAGE_TOOL_CONFIG, None)]


def register_builtin_tools(tool_registry: ToolRegistry, runtime=None) -> list[str]:
    """Register all built-in tools into the given ToolRegistry.

    This stays the single entry point for the service (``server`` /
    ``handler_api``) and the examples.  The agent-invocation tools (delegate,
    talk_to) are registered through ``runtime.builtin_tools_agent`` -- imported
    inside this function, never at module level -- because they belong to the
    inference side; the file/shell/terminal tools above are what a process that
    only executes tools needs.

    When runtime is None, the delegate and read_image tools are registered
    but their callables return an error string when called (backward compatibility).

    Args:
        tool_registry: The ToolRegistry to register tools into.
        runtime: Optional Runtime instance for runtime-dependent tools
            (delegate, read_image). If None, those tools are registered
            with a no-op callable.

    Returns:
        List of registered tool_ids.
    """
    # SWE-bench-Live: let the runtime reap a shell command whose call exceeded
    # TOOL_EXEC_TIMEOUT instead of abandoning a still-running writer.
    # ``register_tool_abort_hook`` comes from ``exec_policy`` rather than
    # ``runtime.runtime``: the hook registry is shared with the runtime, but the
    # tool layer must be importable without the inference engine.
    register_tool_abort_hook("exec_shell", kill_active_process_soft)
    # exec_cli drives one persistent PTY per session: a call the guard
    # abandoned kept collecting that terminal's output, so every later
    # exec_cli call in the session starved (and a queued one would never
    # start).  The hook interrupts the call and sends Ctrl-C to the shell.
    # ``cancel_running_command`` takes tool_use_id, so only the timed-out
    # call is stopped; a user abort interrupts all of them.
    register_tool_abort_hook("exec_cli", cancel_running_command)

    ids = []
    for config, fn in BUILTIN_TOOLS:
        if fn is not None:
            tool_registry.register(config, callable_fn=fn)
        # fn is None for runtime-dependent tools — skip here, handled below
        ids.append(config.tool_id)

    # read_image's callable is runtime-dependent, so it is registered here rather
    # than in the BUILTIN_TOOLS loop above (which carries (config, None)).
    #
    # delegate / talk_to are the *inference* side's tools: their callables close
    # over the Runtime's agent manager, the group-chat roster and the parent
    # session's tool scope, and their module imports server_state + group_chat.
    # They are therefore registered by runtime.builtin_tools_agent, and this
    # module never imports it at module level -- that hop is what put 2.4k lines
    # of agent/group-chat machinery inside the import closure of any process that
    # only wanted to run file/shell/terminal tools.
    from runtime.builtin_tools_agent import (
        _no_runtime_delegate, register_agent_tools,
    )

    tool_registry.register(
        READ_IMAGE_TOOL_CONFIG,
        callable_fn=_make_read_image_fn(runtime) if runtime is not None else _no_runtime_delegate,
    )
    ids.extend(register_agent_tools(tool_registry, runtime))

    # Built-in client-side tools (AskUser): register the *config* only, never a
    # callable. The tool then appears in the tool list and can be selected like
    # any other, but the service never runs it -- a call is handed back to the
    # client (docs/introduce-client-side-tools.md §3). Being builtin also keeps
    # it out of tools.json, so a fresh install needs no manual registration.
    for config in CLIENT_SIDE_BUILTIN_TOOLS:
        tool_registry.register(config)
        ids.append(config.tool_id)

    return ids
