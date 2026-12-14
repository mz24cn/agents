"""Tool-execution policy: per-call deadlines and abort hooks.

Extracted verbatim from ``runtime.runtime`` so that the tool layer
(``runtime.builtin_tools_coding`` / ``builtin_tools_misc``) can ask "how long
may this command run?" and "who reaps a call the guard abandoned?" without
importing the inference engine.

Two coupled halves, deliberately kept in one module:

* the wall-clock cap for one tool call (``TOOL_EXEC_TIMEOUT``), and the
  shell-tool deadline derived from it (``EXEC_DEFAULT_TIMEOUT``), so a tool's
  own timeout always fires *before* the runtime gives up on it;
* the abort-hook registry the runtime consults when it *does* give up, so an
  abandoned ``exec_shell`` / ``exec_cli`` call stops writing to the workspace
  instead of running on forever.

Importers name this module directly.  ``runtime.runtime`` imports only the three
helpers it needs to guard a tool call, so the deadline policy has one home and one
set of bindings for tests to patch.
"""

from __future__ import annotations

import logging
import os
from typing import Optional

from runtime.models import ToolConfig

_logger = logging.getLogger("runtime.exec_policy")


def _get_tool_exec_workers() -> int:
    """Return the maximum number of concurrent function-tool workers.

    The value is read dynamically so deployments can tune it without changing
    Runtime construction.  ``1`` preserves declaration-order execution while
    still running every function callable on its isolated worker thread.
    The default is half the logical CPU count (rounded down), clamped to 1..4.
    Invalid and non-positive values fall back to this automatic default;
    explicit positive overrides are not capped.
    """
    default_workers = max(1, min(4, (os.cpu_count() or 1) // 2))
    raw = os.environ.get("TOOL_EXEC_WORKERS")
    if raw is None:
        return default_workers
    raw = raw.strip()
    try:
        workers = int(raw)
    except (TypeError, ValueError):
        _logger.warning(
            "invalid TOOL_EXEC_WORKERS=%r; using default %d", raw, default_workers,
        )
        return default_workers
    if workers <= 0:
        _logger.warning(
            "non-positive TOOL_EXEC_WORKERS=%r; using default %d", raw, default_workers,
        )
        return default_workers
    return workers


def _get_tool_exec_timeout() -> Optional[float]:
    """Return TOOL_EXEC_TIMEOUT (seconds), read dynamically each call.

    Single wall-clock cap shared by EVERY tool-call path -- this is the
    total, maximum execution time allowed for a tool call:

      - function tools (in-process callables run on a worker thread),
      - stdio MCP (whole request/response round),
      - HTTP MCP (whole request/response round, including SSE reads and
        session re-initialize retries).

    When a tool exceeds the cap the caller proceeds with an error result
    instead of blocking the inference worker indefinitely -- including
    group-chat workers, whose hang cannot be reached by the model HTTP
    timeouts.  A timed-out function tool runs on a daemon worker thread;
    when a tool registered an abort hook (see register_tool_abort_hook) the
    runtime asks it to stop the abandoned work instead of leaving it running.

    Returns None when the guard is disabled (env var empty / <= 0).
    Default: 200 s.

    SWE-bench-Live: the guard must stay ABOVE the longest timeout a tool may
    apply to itself, otherwise the runtime reports a timeout while the tool's
    own process is still running: the model is told the command failed, the
    command keeps
    mutating the workspace, and its output is lost.  exec_shell derives its
    default from this value minus a small margin (see EXEC_DEFAULT_TIMEOUT), so
    the tool's internal timeout fires first and kills its process group.
    """
    raw = os.environ.get("TOOL_EXEC_TIMEOUT", "200").strip()
    if not raw:
        return None
    try:
        val = float(raw)
    except (TypeError, ValueError):
        _logger.warning(
            "invalid TOOL_EXEC_TIMEOUT=%r; using default 200s", raw,
        )
        return 200.0
    if val <= 0:
        return None
    return val


# SWE-bench-Live: margin (seconds) subtracted from TOOL_EXEC_TIMEOUT to
# obtain the default per-command timeout for shell tools.  Keeping the tool's
# own deadline inside
# the runtime guard means the tool reaps its own process group instead of the
# runtime merely giving up on it.
TOOL_EXEC_TIMEOUT_HEADROOM = 20


def _get_default_command_exec_timeout() -> int:
    """Return the default timeout for a shell command, in seconds.

    ``EXEC_DEFAULT_TIMEOUT`` overrides it; otherwise it is
    ``TOOL_EXEC_TIMEOUT - TOOL_EXEC_TIMEOUT_HEADROOM`` so that the tool's own
    deadline always fires before the runtime-level guard gives up on the call.
    """
    raw = os.environ.get("EXEC_DEFAULT_TIMEOUT", "").strip()
    if raw:
        try:
            val = int(float(raw))
            if val > 0:
                return val
        except (TypeError, ValueError):
            _logger.warning("invalid EXEC_DEFAULT_TIMEOUT=%r; using derived value", raw)
    base = _get_tool_exec_timeout()
    if base is None:
        # Guard disabled: keep a sane absolute default for the tool itself.
        base = 200.0
    return max(1, int(base) - TOOL_EXEC_TIMEOUT_HEADROOM)


# SWE-bench-Live: tool-level abort hooks, consulted when the runtime guard gives
# up on a tool call.  Without one, a timed-out function tool keeps running on its
# daemon worker thread -- for exec_shell that meant the abandoned command kept
# writing to the workspace after the model was told it timed out.
_TOOL_ABORT_HOOKS: dict[str, "object"] = {}


def register_tool_abort_hook(tool_name: str, hook) -> None:
    """Register a hook to stop the work behind a call the guard abandoned.

    ``hook(session_id)`` is the required shape; a hook may additionally accept
    a ``tool_use_id`` keyword to stop only the timed-out call instead of every
    call that session has in flight (see exec_cli, which drives one shared
    terminal).
    """
    try:
        import inspect
        takes_tool_use_id = "tool_use_id" in inspect.signature(hook).parameters
    except (TypeError, ValueError):  # builtins / C callables
        takes_tool_use_id = False
    _TOOL_ABORT_HOOKS[tool_name] = (hook, takes_tool_use_id)


def _abort_timed_out_tool(
    tool_name: str,
    session_id: Optional[str],
    tool_use_id: Optional[str] = None,
) -> bool:
    """Ask a tool to terminate the work behind a call the guard has abandoned."""
    entry = _TOOL_ABORT_HOOKS.get(tool_name)
    if entry is None or not session_id:
        return False
    hook, takes_tool_use_id = entry
    try:
        if takes_tool_use_id:
            hook(session_id, tool_use_id=tool_use_id or "")
        else:
            hook(session_id)
        return True
    except Exception as exc:  # never let cleanup break the inference loop
        _logger.warning("abort hook for %r failed: %s", tool_name, exc)
        return False


def _get_effective_tool_exec_timeout(
    tool_config: ToolConfig, arguments: Optional[dict] = None,
) -> Optional[float]:
    """Return the hard deadline for one concrete tool invocation.

    Normal tools get the configured base timeout plus an optional timeout
    requested in their arguments.  Argument values >= 5000 are interpreted as
    milliseconds; smaller values are seconds.  Tools tagged ``long-execution``
    instead get 200 times the base timeout, because these tools commonly run
    their own model/tool inference loops.
    """
    base = _get_tool_exec_timeout()
    if base is None:
        return None
    if "slow-execution" in (tool_config.labels or []):
        return base * 5
    if "long-execution" in (tool_config.labels or []):
        return base * 200
    if not isinstance(arguments, dict) or "timeout" not in arguments:
        return base
    try:
        requested = float(arguments["timeout"])
    except (TypeError, ValueError):
        return base
    if requested < 0:
        return base
    if requested >= 5000:
        requested /= 1000
    return base + requested
