"""Terminal sessions: the in-process PTY registry every terminal feature shares.

Extracted verbatim from ``runtime.server_state``, which is dominated by
inference-session state (sessions, merged stream turns, frame channels).
Terminal state has a different lifecycle - one PTY per session, an output buffer
with per-call cursors, liveness checks, an idle/capacity reaper on its own
thread - and the tool layer (``exec_cli``) needs exactly that and nothing else.
Keeping it inside ``server_state`` forced ``builtin_tools_misc`` to import the
inference-session module, and ``runtime.server`` re-exported those helpers purely
so the tools had somewhere to import them from.

Contents: the registry (``get_or_create_terminal`` / ``register_terminal_session``
/ ``unregister_terminal_session`` / ``get_terminal_for_session``), the
"this session opened a terminal" marks and their meta field, the output buffer
(``append_terminal_output`` / ``take_terminal_output`` / ``read_terminal_tail``),
liveness and exit codes (``terminal_liveness`` / ``mark_terminal_eof``), busy
tracking for the exec_cli queue, and reclamation
(``reap_terminal_sessions`` / ``enforce_terminal_capacity`` / the reaper thread).

Importers name this module directly; ``runtime.server_state`` imports only the few
names its own session bookkeeping calls.  This module deliberately imports nothing from
``runtime.server_state`` - the tool layer's closure must stay free of
inference-session state (guarded by tests/repo/test_execution_closure.py).
"""

from __future__ import annotations

import logging
import os
import select
import signal
import struct
import sys
import threading
import time
from typing import Callable, Optional

# PTY support for WebSocket terminal
if sys.platform == 'win32':
    try:
        from winpty import PtyProcess
    except ImportError:
        PtyProcess = None
else:
    import pty
    import fcntl
    import termios

from runtime.common import (
    env_int,
    get_system_encoding,
)

logger = logging.getLogger("runtime.terminal_hub")

#: Signal dispositions the spawned shell is handed back as "default".
#:
#: They are inherited across fork/exec, so whatever this process ignores travels
#: into bash and from there into every command the shell runs (a caught handler
#: resets itself at exec; an ignored signal does not).  The one that bites is
#: SIGINT: a service started with SIGINT ignored -- daemon launch, a test runner,
#: an embedder -- produces shells whose commands cannot be interrupted at all,
#: so exec_cli's Ctrl-C is echoed by the tty and the command simply carries on.
_SHELL_RESET_SIGNALS = tuple(
    getattr(signal, name)
    for name in (
        "SIGINT", "SIGQUIT", "SIGTERM", "SIGHUP", "SIGPIPE", "SIGALRM",
        "SIGUSR1", "SIGUSR2", "SIGCHLD", "SIGCONT", "SIGTSTP", "SIGTTIN",
        "SIGTTOU", "SIGWINCH",
    )
    if hasattr(signal, name)
)


# Terminal Sessions – in-memory state
# ---------------------------------------------------------------------------
# Maps terminal_id -> { master_fd, pid, sock, session_id, output_buffer, buffer_lock }
# terminal_id format: "{session_id}" or "{session_id}:{assistant_id}"
_terminal_sessions: dict[str, dict] = {}
_terminal_sessions_lock = threading.Lock()

#: Session-level marker: "这条会话的终端窗口打开过".  Stored in
#: conversation.json's meta as ``"terminal": "enabled"`` -- absent means it has
#: never been opened, which is how an old conversation reads it too.
#:
#: The registry below is the authority inside this process; the meta field is
#: what survives a page refresh (and a server restart).  The frontend keeps a
#: session's terminal state in memory, so without this field a refreshed page
#: has no idea the session had a terminal window: the top-bar entry is gone and
#: the only way back is to find the environment again in the sidebar's terminal
#: tree and double-click it.
#:
#: Deliberately *not* derived from ``meta.tool_ids``: exec_cli in the tool set
#: only says a terminal was allowed.  If the model never called it, no terminal
#: was ever opened, and resurrecting one on every visit would be inventing state
#: the user never asked for.
TERMINAL_META_KEY = "terminal"
TERMINAL_META_ENABLED = "enabled"

#: Sessions whose terminal has been opened in this process.  Also the queue for
#: "not on disk yet": a session that has never persisted has no
#: conversation.json to patch, so the fact waits here and lands in meta on the
#: first persistence (see ``persist_conversation``).
_terminal_marked_sessions: set[str] = set()
_terminal_marked_lock = threading.Lock()


def session_terminal_marked(session_id: str) -> bool:
    """True when *session_id*'s terminal has been opened in this process."""
    if not session_id:
        return False
    with _terminal_marked_lock:
        return session_id in _terminal_marked_sessions


def mark_session_terminal(
    session_id: str,
    *,
    enabled: bool = True,
    context_manager=None,
) -> None:
    """Record that *session_id* has (or no longer has) a terminal window.

    Called when a terminal channel is opened for the session -- from the
    browser (``/v1/terminals/ws``) or because exec_cli drove the PTY -- and with
    ``enabled=False`` when the user destroys it (``DELETE /v1/terminals/{id}``).

    Two writes on purpose:

    - the in-memory set, so a session that has not persisted anything yet still
      gets the field on its first persistence, and so a later persistence can
      re-stamp it after a writer that did not go through this function;
    - the ``conversation.json`` meta patch, so "open a terminal, say nothing,
      refresh" still brings the window back.  ``context_manager`` is optional
      only because the PTY-creation path has no handle on one; there the
      in-memory set carries the fact until the next turn is persisted.

    Never raises: a failed meta patch must not take a working terminal down.
    """
    if not session_id:
        return
    with _terminal_marked_lock:
        if enabled:
            _terminal_marked_sessions.add(session_id)
        else:
            _terminal_marked_sessions.discard(session_id)
    if context_manager is None:
        return
    try:
        context_manager.update_conversation_meta(
            session_id,
            {TERMINAL_META_KEY: TERMINAL_META_ENABLED} if enabled else None,
            () if enabled else (TERMINAL_META_KEY,),
        )
    except Exception as exc:  # pragma: no cover - defensive
        logger.warning(
            "Could not record terminal marker for session %s: %s", session_id, exc)


def reset_session_terminal_marks() -> None:
    """Drop every marker (test isolation)."""
    with _terminal_marked_lock:
        _terminal_marked_sessions.clear()

# ---------------------------------------------------------------------------
# Terminal output buffer: read with cursors, never by draining
# ---------------------------------------------------------------------------
# ``output_buffer`` is the single fan-out target of the terminal's one PTY
# reader (see get_or_create_terminal's read_pty).  exec_cli collectors used to
# ``drain`` it (join + clear), which is destructive: with two calls collecting
# at once, whichever polled first consumed the other's bytes and the loser
# never saw its own output.  Readers therefore take a *cursor* (an absolute
# chunk sequence) and get only what was appended after it:
#
#   output_seq   chunks ever appended (absolute sequence of the buffer end)
#   output_base  sequence of the first chunk still kept in the list
#   read_seq     cursor of the last progress read (empty-command / leftovers)
#   output_chars characters currently retained (trim bound)
#
TERMINAL_BUFFER_MAX_CHUNKS = 4000
TERMINAL_BUFFER_MAX_CHARS = 4_000_000


def _terminal_buffer_fields() -> dict:
    """Fresh output buffer plus its cursor bookkeeping for a terminal entry."""
    return {
        "output_buffer": [],   # decoded PTY chunks, appended by the one reader
        "buffer_lock": threading.Lock(),
        "output_seq": 0,
        "output_base": 0,
        "read_seq": 0,
        "output_chars": 0,
    }


def append_terminal_output(terminal_info: dict, text: str) -> None:
    """Append one decoded PTY chunk and advance the buffer's sequence.

    The list is trimmed from the front instead of being cleared by readers, so
    a collector's cursor keeps pointing at its own bytes; ``output_base`` keeps
    the trimmed list aligned with the absolute sequence.  Nothing clears the
    buffer any more, so the retained window is bounded here (chunk count and
    total characters).
    """
    max_chunks = max(1, env_int("TERMINAL_BUFFER_MAX_CHUNKS",
                                TERMINAL_BUFFER_MAX_CHUNKS))
    max_chars = max(1024, env_int("TERMINAL_BUFFER_MAX_CHARS",
                                  TERMINAL_BUFFER_MAX_CHARS))
    with terminal_info["buffer_lock"]:
        buf = terminal_info.setdefault("output_buffer", [])
        buf.append(text)
        terminal_info["output_seq"] = terminal_info.get("output_seq", 0) + 1
        chars = terminal_info.get("output_chars", 0) + len(text)
        drop = 0
        while drop < len(buf) and (
                len(buf) - drop > max_chunks or chars > max_chars):
            chars -= len(buf[drop])
            drop += 1
        if drop:
            del buf[:drop]
            terminal_info["output_base"] = (
                terminal_info.get("output_base", 0) + drop)
        terminal_info["output_chars"] = chars


def terminal_buffer_end(terminal_info: dict) -> int:
    """Sequence just past the last buffered chunk (a cursor start point)."""
    with terminal_info["buffer_lock"]:
        seq = terminal_info.get("output_seq")
        if seq is None:
            # Hand-built terminal dicts (tests) that only carry a list.
            seq = terminal_info.get("output_base", 0) + len(
                terminal_info.get("output_buffer") or [])
        return seq


def take_terminal_output(terminal_info: dict, cursor: int) -> tuple[str, int]:
    """Return ``(text appended after cursor, new cursor)``.

    Non-destructive for other readers: nothing is cleared, so a concurrent
    collector still gets every chunk that belongs to its own cursor range.
    """
    with terminal_info["buffer_lock"]:
        base = terminal_info.get("output_base", 0)
        buf = terminal_info.get("output_buffer") or []
        seq = terminal_info.get("output_seq")
        if seq is None:
            seq = base + len(buf)
        start = max(int(cursor), base) - base
        text = "".join(buf[start:]) if 0 <= start < len(buf) else ""
        return text, seq


def read_terminal_tail(terminal_info: dict, chunks: int = 200) -> str:
    """Join the last *chunks* buffered chunks (cheap "what's on screen" view)."""
    with terminal_info["buffer_lock"]:
        buf = terminal_info.get("output_buffer") or []
        return "".join(buf[-max(1, chunks):])


# ---------------------------------------------------------------------------
# Terminal lifecycle: usage clock, liveness, reclamation
# ---------------------------------------------------------------------------
# Every session that ever ran one exec_cli call keeps a PTY registered, so the
# registry needs a clock that moves and a reaper that reads it.  It had neither
# for ``{session_id}:auto`` terminals: cleanup only looked at
# ``disconnected_at``, which only the browser-attach path ever sets, so 172
# trials left 38 live PTYs (and their scroll buffers) behind.  Worse, the one
# comparison that did run --
#     now - disconnected_at > os.getenv("TERMINAL_SESSION_TIMEOUT", 3600)
# -- raises TypeError as soon as the variable *is* set (getenv hands back a
# str, now / disconnected_at are floats), which killed the reaper thread for
# the remaining life of the process, after which nothing was ever reclaimed.

#: quiet this long -> reclaimed (an exec_cli terminal never "disconnects")
TERMINAL_IDLE_TIMEOUT = 1800
#: a browser terminal stays registered this long after its tab detached
TERMINAL_SESSION_TIMEOUT = 3600
#: hard ceiling on simultaneously live PTYs, whatever the clocks say
TERMINAL_MAX_SESSIONS = 64
#: never evict over the ceiling a terminal used more recently than this
TERMINAL_EVICTION_GRACE = 120


def _env_timeout(name: str, default: int) -> int:
    """``int(os.getenv(name))``; an unusable value warns and falls back."""
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        logger.warning("Invalid %s=%r; falling back to %s", name, raw, default)
        return default
    if value <= 0:
        logger.warning("Invalid %s=%r (must be > 0); falling back to %s",
                       name, raw, default)
        return default
    return value


def _terminal_lifecycle_fields() -> dict:
    """Fresh usage-clock / exit bookkeeping for a terminal entry."""
    now = time.monotonic()
    return {
        "created_at": now,
        "last_used_at": now,      # moved by exec_cli calls and terminal input
        "exit_code": None,        # set once the shell is known to have exited
        "pty_eof": False,         # the single PTY reader hit EOF / an error
    }


def touch_terminal(terminal_info: Optional[dict]) -> None:
    """Move the terminal's idle clock (call it on every use of the PTY)."""
    if isinstance(terminal_info, dict):
        terminal_info["last_used_at"] = time.monotonic()


def _exit_code_from_status(status: int) -> int:
    """Shell-style exit code from a wait() status word (negative: signalled)."""
    if os.WIFSIGNALED(status):
        return -os.WTERMSIG(status)
    if os.WIFEXITED(status):
        return os.WEXITSTATUS(status)
    return 0


def _reap_terminal_child(terminal_info: dict) -> tuple[bool, Optional[int]]:
    """Non-blocking wait for the PTY child; records exit_code when it died."""
    pid = terminal_info.get("pid")
    if not pid:
        return True, None
    try:
        waited, status = os.waitpid(int(pid), os.WNOHANG)
    except (ChildProcessError, OSError):
        # Not our child (a test double's pid) or already reaped elsewhere: no
        # evidence, so do not declare a healthy session dead on a guess.
        return True, None
    if waited != int(pid):
        return True, None                     # still running
    code = _exit_code_from_status(status)
    terminal_info["exit_code"] = code
    terminal_info["pty_eof"] = True
    logger.debug("Terminal shell pid=%s exited, code=%s", pid, code)
    return False, code


def terminal_liveness(terminal_info: Optional[dict]) -> tuple[bool, Optional[int]]:
    """Return ``(alive, exit_code)`` for the terminal's shell.

    Cheap on purpose -- one ``waitpid(WNOHANG)``, or ``isalive()`` on Windows --
    because exec_cli runs it before and after every call: a shell that ran
    ``exit`` (or crashed, or lost its container) must surface as an explicit
    ``terminal_exited`` instead of an empty screen once the caller's timeout
    has been spent.

    An inconclusive answer counts as *alive*: hand-built / faked terminal dicts
    carry a pid that was never our child, and there is no point in killing a
    session over a signal we cannot support.
    """
    if not isinstance(terminal_info, dict):
        return False, None

    recorded = terminal_info.get("exit_code")
    if recorded is not None:
        return False, recorded
    if terminal_info.get("pty_eof"):
        # The stream ended; reap the child for its status if nobody has yet.
        _reap_terminal_child(terminal_info)
        return False, terminal_info.get("exit_code")

    proc = terminal_info.get("proc")          # winpty PtyProcess
    if proc is not None:
        try:
            if proc.isalive():
                return True, None
        except AttributeError:
            return True, None
        except Exception as exc:              # cannot tell -> assume alive
            logger.debug("terminal liveness (proc) failed: %s", exc)
            return True, None
        code = getattr(proc, "exit_code", None)
        terminal_info["exit_code"] = code
        terminal_info["pty_eof"] = True
        return False, code

    if not terminal_info.get("pid"):
        return True, None                     # nothing to poll
    return _reap_terminal_child(terminal_info)


def mark_terminal_eof(terminal_info: Optional[dict]) -> None:
    """The PTY stream ended: remember it, and grab the exit code if possible."""
    if not isinstance(terminal_info, dict):
        return
    terminal_info["pty_eof"] = True
    if terminal_info.get("exit_code") is None:
        _reap_terminal_child(terminal_info)


def get_terminal_id_for_session(session_id: str) -> Optional[str]:
    """Registry key of *session_id*'s terminal.

    Retiring a terminal needs its key, not just its dict -- which is why
    ``get_or_create_terminal`` cannot simply overwrite an exited entry.
    """
    with _terminal_sessions_lock:
        for tid, info in _terminal_sessions.items():
            if info.get("session_id") == session_id:
                return tid
    return None


def terminal_is_busy(terminal_info: dict) -> bool:
    """True while an exec_cli call owns this terminal (duck-typed queue)."""
    queue = terminal_info.get("command_queue")
    try:
        return bool(queue and queue.busy())
    except Exception:
        return False


def prune_dead_terminals() -> list[str]:
    """Unregister terminals whose shell has exited; return their ids.

    ``GET /v1/terminals`` answers with this first: an exited PTY must not stay
    in the registry, because the next caller reads it as "a command that
    produced nothing" and waits out its whole timeout.
    """
    dead: list[tuple[str, Optional[int]]] = []
    with _terminal_sessions_lock:
        for tid, info in list(_terminal_sessions.items()):
            alive, code = terminal_liveness(info)
            if not alive:
                dead.append((tid, code))
    for tid, code in dead:
        logger.info("Terminal %s shell exited (exit_code=%s); unregistering",
                    tid, code)
        unregister_terminal_session(tid)
    return [tid for tid, _ in dead]


def unregister_terminals_for_session(session_id: str) -> list[str]:
    """Destroy every terminal that belongs to *session_id* (session destroyed).

    A terminal outlives one inference run but not its session: deleting the
    session must not leave a PTY -- workspace, environment and scroll buffer
    included -- registered until the idle timeout happens to fire.
    """
    if not session_id:
        return []
    ids: list[str] = []
    with _terminal_sessions_lock:
        for tid, info in list(_terminal_sessions.items()):
            if (info.get("session_id") == session_id or tid == session_id
                    or tid.startswith(f"{session_id}:")):
                ids.append(tid)
    for tid in ids:
        unregister_terminal_session(tid)
    return ids


def get_terminal_session(terminal_id: str) -> Optional[dict]:
    """Get terminal session by terminal_id."""
    with _terminal_sessions_lock:
        return _terminal_sessions.get(terminal_id)


def register_terminal_session(terminal_id: str, master_fd, pid, sock, session_id: str) -> None:
    """Register a new terminal session."""
    with _terminal_sessions_lock:
        _terminal_sessions[terminal_id] = {
            "master_fd": master_fd,
            "pid": pid,
            "sock": sock,
            "session_id": session_id,
            **_terminal_buffer_fields(),
            **_terminal_lifecycle_fields(),
            "disconnected_at": None,  # When the session was disconnected (for cleanup)
            "active": True,  # Whether this connection is active
        }


def get_or_create_terminal(
    session_id: str,
    cols: int = 80,
    rows: int = 24,
    send_output: Optional[Callable[[str], None]] = None,
) -> Optional[dict]:
    """Get existing terminal session for session_id, or create a new one.
    
    Args:
        session_id: Session identifier
        cols: Initial terminal columns (used only when creating a new PTY)
        rows: Initial terminal rows (used only when creating a new PTY)
        send_output: Optional output callback installed before a new PTY starts
    
    Returns terminal_info dict, or None if creation failed.

    A terminal whose shell has exited (``exit``, a crash, a container that went
    away) is never handed back: it is unregistered -- so ``GET /v1/terminals``
    stops advertising an entry that can only produce empty timeouts -- and a
    fresh PTY is spawned for the same session.  ``rebuilt_from`` on the returned
    dict records that replacement, and the session's initialisation is replayed
    (workspace directory, environment, and the last ``cd`` the terminal asked
    for).
    """
    # Being handed a terminal is what "这条会话的终端窗口打开过" means, so both
    # callers -- the browser channel and exec_cli driving the PTY -- stamp the
    # in-memory marker here.  Neither hands this function a context manager, so
    # the field reaches conversation.json on the next persistence; the browser
    # channel additionally patches it straight away (handler_base.attach).
    mark_session_terminal(session_id)
    # Try to find existing terminal -- and check that its shell is still there.
    terminal_info = get_terminal_for_session(session_id)
    replay: Optional[dict] = None
    if terminal_info:
        alive, exit_code = terminal_liveness(terminal_info)
        if alive:
            touch_terminal(terminal_info)
            if send_output is not None:
                terminal_info["send_output"] = send_output
            return terminal_info
        terminal_id = get_terminal_id_for_session(session_id) or f"{session_id}:auto"
        logger.info(
            "Terminal %s shell exited (exit_code=%s); rebuilding it",
            terminal_id, exit_code)
        replay = {
            "from": terminal_id,
            "cwd": terminal_info.get("last_cwd") or "",
            "cols": terminal_info.get("cols") or cols,
            "rows": terminal_info.get("rows") or rows,
            "send_output": terminal_info.get("send_output"),
        }
        unregister_terminal_session(terminal_id)
        if terminal_info.get("sock") is not None:
            # A browser tab was watching this PTY: tell it the channel is gone
            # so a later attach re-opens it instead of writing into a corpse.
            send_fn = terminal_info.get("send_output")
            if callable(send_fn):
                try:
                    send_fn("\r\n[shell exited"
                            f"{'' if exit_code is None else f', exit code {exit_code}'}]\r\n")
                except Exception:
                    pass
    if replay:
        cols, rows = replay["cols"], replay["rows"]
        if send_output is None:
            send_output = replay["send_output"]
    else:
        terminal_id = f"{session_id}:auto"
    session_id_short = session_id.split(":")[0] if session_id else session_id
    # One terminal per session (the key is "{session_id}:auto"), but sessions
    # come and go and every one of them keeps a PTY: keep the registry inside
    # its ceiling instead of letting 172 trials leave 38 shells behind.
    enforce_terminal_capacity()
    
    if sys.platform == "win32":
        try:
            from winpty import PtyProcess
        except ImportError:
            PtyProcess = None
        
        if PtyProcess is None:
            return None
        
        try:
            # Resolve the workspace directory for this terminal session.
            from runtime.common import get_workspace as _get_ws
            workspace_dir = _get_ws()
            if not os.path.isdir(workspace_dir):
                # Session workspace missing on this host (e.g. a stale
                # parent-side path): start in the inherited cwd instead of
                # failing to spawn. Mirrors the Unix PTY (chdir fallback).
                workspace_dir = os.getcwd()
            proc = PtyProcess.spawn("powershell.exe", dimensions=(rows, cols), cwd=workspace_dir)
            with _terminal_sessions_lock:
                _terminal_sessions[terminal_id] = {
                    "proc": proc,
                    "sock": None,
                    "session_id": session_id_short,
                    "active": True,
                    "disconnected_at": None,
                    **_terminal_buffer_fields(),
                    **_terminal_lifecycle_fields(),
                    "cols": cols,
                    "rows": rows,
                    "shell_kind": "powershell",
                    "send_output": send_output,
                }
            
            # Start background thread to drain PTY output into buffer
            terminal_info = _terminal_sessions[terminal_id]
            def read_pty():
                logger.debug("read_pty thread started for %s (win32)", terminal_id)
                try:
                    while terminal_info.get("active", True):
                        try:
                            data = proc.read(4096)
                            if data:
                                # WinPTY reads are blocking, so this must remain the
                                # sole reader for the process.  Fan the same stream
                                # out to the attached browser and exec_cli buffer;
                                # starting another reader on WebSocket attach can
                                # split PowerShell's VT redraw sequences between
                                # consumers and corrupt the displayed command line.
                                send_output = terminal_info.get("send_output")
                                if send_output:
                                    try:
                                        send_output(data)
                                    except Exception:
                                        pass
                                append_terminal_output(terminal_info, data)
                            else:
                                logger.debug("read_pty: EOF for %s (win32)", terminal_id)
                                mark_terminal_eof(terminal_info)
                                break
                        except EOFError:
                            logger.debug("read_pty: EOFError for %s (win32)", terminal_id)
                            mark_terminal_eof(terminal_info)
                            break
                except Exception as e:
                    logger.error("read_pty: unexpected error for %s (win32): %s", terminal_id, e)
                # Reaching here means nobody is draining this PTY any more; if
                # that was because the shell died, say so instead of letting
                # exec_cli wait out its timeout on an empty screen.
                mark_terminal_eof(terminal_info)
            threading.Thread(target=read_pty, daemon=True).start()
            
            _apply_terminal_replay(terminal_info, replay)
            return terminal_info
        except Exception as e:
            logger.debug("Failed to create winpty terminal: %s", e)
            return None
    else:
        try:
            shell = os.environ.get("SHELL", "/bin/bash")
            # Resolve the workspace directory for this terminal session.
            # Respects per-request workspace overrides (set_request_context)
            # falling back to AGENTS_WORKSPACE env var, then os.getcwd().
            from runtime.common import get_workspace as _get_ws
            workspace_dir = _get_ws()
            pid, master_fd = pty.fork()
            if pid == 0:
                # This child is about to become the user's shell, so it gets the
                # signal dispositions a shell session expects.  They are
                # inherited across fork/exec: a service process that ignores
                # SIGINT (daemon launch, a test runner, an embedder) hands that
                # ignore to bash, and bash passes it on to every command it
                # runs.  Ctrl-C then does nothing at all -- the tty echoes ^C,
                # the command keeps running, the shell never redraws its prompt,
                # and the next exec_cli call types into a busy shell.
                for sig in _SHELL_RESET_SIGNALS:
                    try:
                        signal.signal(sig, signal.SIG_DFL)
                    except (OSError, ValueError):
                        pass  # platform without this signal
                # Child process: change to workspace directory, then start shell
                try:
                    os.chdir(workspace_dir)
                except OSError:
                    pass  # If the workspace dir doesn't exist, stay in inherited CWD
                env = os.environ.copy()
                env["TERM"] = "xterm-256color"
                # Ensure the shell also knows the workspace
                env["AGENTS_WORKSPACE"] = workspace_dir
                os.execvpe(shell, [shell], env)
            
            # Set initial window size for the PTY
            try:
                winsize = struct.pack("HHHH", rows, cols, 0, 0)
                fcntl.ioctl(master_fd, termios.TIOCSWINSZ, winsize)
            except Exception:
                pass
            
            with _terminal_sessions_lock:
                _terminal_sessions[terminal_id] = {
                    "master_fd": master_fd,
                    "pid": pid,
                    "sock": None,
                    "session_id": session_id_short,
                    "active": True,
                    "disconnected_at": None,
                    **_terminal_buffer_fields(),
                    **_terminal_lifecycle_fields(),
                    "cols": cols,
                    "rows": rows,
                    "shell_kind": os.path.basename(shell or "/bin/bash"),
                    "send_output": send_output,
                }
            
            # Start background thread to drain PTY output.  This must be the
            # *only* reader of master_fd: os.read() on a shared PTY master
            # hands each chunk to whichever thread wins the race, so a second
            # reader (started on WebSocket attach) silently swallows (or is
            # swallowed by) this one and output stops reaching the browser.
            # Fan the single stream out to the attached browser and to
            # exec_cli's output_buffer, mirroring the win32 reader.
            terminal_info = _terminal_sessions[terminal_id]
            def read_pty():
                logger.debug("read_pty thread started for %s", terminal_id)
                try:
                    while terminal_info.get("active", True):
                        try:
                            ready, _, _ = select.select([master_fd], [], [], 0.1)
                            if ready:
                                data = os.read(master_fd, 4096)
                                if data:
                                    text = data.decode(get_system_encoding(), errors='replace')
                                    send_output = terminal_info.get("send_output")
                                    if send_output:
                                        try:
                                            send_output(text)
                                        except Exception:
                                            pass
                                    append_terminal_output(terminal_info, text)
                                else:
                                    logger.debug("read_pty: EOF for %s", terminal_id)
                                    mark_terminal_eof(terminal_info)
                                    break
                        except select.error as e:
                            logger.debug("read_pty: select error for %s: %s", terminal_id, e)
                            mark_terminal_eof(terminal_info)
                            break
                        except OSError as e:
                            logger.debug("read_pty: OSError for %s: %s", terminal_id, e)
                            mark_terminal_eof(terminal_info)
                            break
                except Exception as e:
                    logger.error("read_pty: unexpected error for %s: %s", terminal_id, e)
                # Whoever was reading this PTY is gone.  If the shell ended,
                # record it (with its exit code) so exec_cli can report a dead
                # terminal instead of an empty screen after its timeout.
                mark_terminal_eof(terminal_info)
            threading.Thread(target=read_pty, daemon=True).start()
            
            _apply_terminal_replay(terminal_info, replay)
            return terminal_info
        except Exception as e:
            logger.debug("Failed to create pty terminal: %s", e)
            return None


def _apply_terminal_replay(terminal_info: dict, replay: Optional[dict]) -> None:
    """Tag a rebuilt terminal and replay what the dead one had been asked for.

    Replacing a shell is only useful if the replacement starts where the old
    one left off: the creation path already replays the session's workspace
    directory and environment, and the last ``cwd`` an exec_cli call used is
    replayed here as a startup command.  Best effort -- a fresh shell that
    cannot take the line yet must not fail the rebuild.
    """
    if not replay:
        return
    terminal_info["rebuilt_from"] = replay.get("from") or ""
    cwd = replay.get("cwd") or ""
    if not cwd:
        return
    try:
        if sys.platform == "win32":
            proc = terminal_info.get("proc")
            if proc:
                proc.write(f"Set-Location -LiteralPath '{cwd}'\r")
        else:
            import shlex

            master_fd = terminal_info.get("master_fd")
            if master_fd is not None:
                os.write(master_fd, f"cd {shlex.quote(cwd)}\n".encode("utf-8"))
        terminal_info["last_cwd"] = cwd
        logger.info("Rebuilt terminal %s in %s",
                    terminal_info.get("rebuilt_from"), cwd)
    except Exception as exc:
        logger.debug("Could not replay cwd %r into the rebuilt terminal: %s",
                     cwd, exc)


def enforce_terminal_capacity() -> list[str]:
    """Evict least-recently-used terminals once the ceiling is passed.

    Without a ceiling the registry only ever grows: sessions come and go, and
    every one of them keeps a PTY, its buffers and its prompt state until the
    idle timeout happens to fire.  Attached (browser) and busy (exec_cli)
    terminals, and anything used within the last grace period, are never
    chosen -- so the bound costs nothing to a session that is actually using
    its terminal.
    """
    max_live = _env_timeout("TERMINAL_MAX_SESSIONS", TERMINAL_MAX_SESSIONS)
    grace = _env_timeout("TERMINAL_EVICTION_GRACE", TERMINAL_EVICTION_GRACE)
    now = time.monotonic()
    victims: list[str] = []
    with _terminal_sessions_lock:
        excess = len(_terminal_sessions) - max_live
        if excess > 0:
            idle_candidates: list[tuple[float, str]] = []
            young_candidates: list[tuple[float, str]] = []
            for tid, info in _terminal_sessions.items():
                if info.get("sock") is not None or terminal_is_busy(info):
                    continue
                last_used = info.get("last_used_at") or info.get("created_at") or now
                if now - last_used < grace:
                    young_candidates.append((last_used, tid))
                else:
                    idle_candidates.append((last_used, tid))
            idle_candidates.sort()
            young_candidates.sort()
            victims = [tid for _, tid in idle_candidates[:excess]]
            # A burst of new sessions must not push the registry past the ceiling
            # merely because every entry is young: after the idle ones, the least
            # recently used go too.  Without that, "one trial, one terminal"
            # accumulates one PTY per trial forever -- the leak being fixed here.
            victims += [tid for _, tid in young_candidates[:excess - len(victims)]]
    for tid in victims:
        logger.info("Evicting idle terminal %s (registry over %s terminals)",
                    tid, max_live)
        unregister_terminal_session(tid)
    return victims


def unregister_terminal_session(terminal_id: str) -> None:
    """Remove terminal session from registry."""
    with _terminal_sessions_lock:
        session = _terminal_sessions.pop(terminal_id, None)
        if session:
            # Signal read_pty thread to stop
            session["active"] = False
            
            # Kill the process
            if sys.platform == "win32":
                # Windows: use proc.terminate()
                proc = session.get("proc")
                if proc:
                    try:
                        proc.terminate()
                    except Exception:
                        pass
            else:
                # Unix: use os.kill.  Tolerate entries that never finished
                # wiring up (no pid / master_fd): a partially created terminal
                # must still be removable from the registry.
                pid = session.get("pid")
                if isinstance(pid, int):
                    try:
                        os.kill(pid, signal.SIGKILL)
                    except OSError:
                        pass

                    # Wait for process to exit (with timeout)
                    try:
                        os.waitpid(pid, os.WNOHANG)
                    except (OSError, ChildProcessError):
                        pass

                # Close master fd
                try:
                    master_fd = session.get("master_fd")
                    if isinstance(master_fd, int):
                        os.close(master_fd)
                except OSError:
                    pass


def get_terminal_for_session(session_id: str) -> Optional[dict]:
    """Get terminal session for a given inference session_id."""
    with _terminal_sessions_lock:
        for tid, info in _terminal_sessions.items():
            if info["session_id"] == session_id:
                return info
    return None


def _terminal_reap_interval_s() -> float:
    """How often to sweep: often enough for a 60 s timeout to be honoured."""
    timeouts = [
        _env_timeout("TERMINAL_IDLE_TIMEOUT", TERMINAL_IDLE_TIMEOUT),
        _env_timeout("TERMINAL_SESSION_TIMEOUT", TERMINAL_SESSION_TIMEOUT),
    ]
    return max(5.0, min(60.0, min(timeouts) / 4.0))


def _iso_from_monotonic(value: Optional[float], now_mono: float) -> Optional[str]:
    """Wall-clock stamp for a monotonic reading (ops-facing output)."""
    if value is None:
        return None
    return time.strftime("%Y-%m-%dT%H:%M:%S",
                         time.localtime(time.time() - (now_mono - value)))


def terminal_snapshot() -> list[dict]:
    """Ops view of the registry: liveness, usage clock and prompt state.

    ``GET /v1/terminals`` answers with this, so a leak can be spotted from the
    outside -- how long a terminal has been idle, which shell pid holds it, and
    whether that pid is still alive.
    """
    now_mono = time.monotonic()
    snapshot: list[dict] = []
    with _terminal_sessions_lock:
        for tid, info in _terminal_sessions.items():
            alive, exit_code = terminal_liveness(info)
            last_used = info.get("last_used_at")
            snapshot.append({
                "terminal_id": tid,
                "session_id": info.get("session_id", ""),
                "shell_pid": info.get("pid"),
                "alive": alive,
                "exit_code": exit_code,
                "shell_kind": info.get("shell_kind", ""),
                "prompt_pattern": info.get("prompt_pattern") or "",
                "prompt_interpreter": info.get("prompt_interpreter") or "",
                "attached": info.get("sock") is not None,
                "busy": terminal_is_busy(info),
                "created_at": _iso_from_monotonic(info.get("created_at"), now_mono),
                "last_used_at": _iso_from_monotonic(last_used, now_mono),
                "idle_seconds": (round(now_mono - last_used, 1)
                                 if last_used is not None else None),
            })
    return snapshot


def reap_terminal_sessions(now: Optional[float] = None) -> dict:
    """Retire exited, idle, detached and over-capacity terminals.

    Three separate clocks matter and the old sweep only knew one of them:

      * the shell died (``exit``, a crash, a lost container) -> retire at once;
      * nobody touched the terminal for ``TERMINAL_IDLE_TIMEOUT`` seconds --
        the clock an exec_cli (``{session_id}:auto``) terminal answers to, since
        it is never "disconnected" and so used to be reclaimed *never*;
      * a browser terminal whose tab detached for ``TERMINAL_SESSION_TIMEOUT``
        seconds -> retire, as before.

    On top of that the registry is kept inside ``TERMINAL_MAX_SESSIONS``.
    """
    now = time.monotonic() if now is None else now
    idle_timeout = _env_timeout("TERMINAL_IDLE_TIMEOUT", TERMINAL_IDLE_TIMEOUT)
    session_timeout = _env_timeout("TERMINAL_SESSION_TIMEOUT",
                                   TERMINAL_SESSION_TIMEOUT)
    retired: dict[str, list[str]] = {"exited": [], "idle": [], "detached": []}

    with _terminal_sessions_lock:
        for tid, info in list(_terminal_sessions.items()):
            alive, exit_code = terminal_liveness(info)
            if not alive:
                retired["exited"].append(tid)
                continue
            last_used = info.get("last_used_at") or info.get("created_at") or now
            disconnected_at = info.get("disconnected_at")
            if now - last_used > idle_timeout:
                retired["idle"].append(tid)
            elif (disconnected_at
                  and now - disconnected_at > session_timeout):
                retired["detached"].append(tid)

    for reason, ids in retired.items():
        for tid in ids:
            logger.info("Reaping terminal session %s (%s)", tid, reason)
            unregister_terminal_session(tid)
    retired["over_capacity"] = enforce_terminal_capacity()
    return retired


def cleanup_expired_terminal_sessions() -> None:
    """Reclaim terminals that are dead, idle, detached or over the ceiling.

    A pass may not take the thread down: one bad comparison here used to stop
    reclamation for the rest of the process' life (``os.getenv`` returns a str,
    so comparing it against ``now - disconnected_at`` raised TypeError), which
    is how PTYs accumulated across hundreds of trials.  Timeouts are parsed as
    ints and the pass is wrapped.
    """
    while True:
        time.sleep(_terminal_reap_interval_s())
        try:
            reap_terminal_sessions()
        except Exception:
            logger.exception("Terminal reaper pass failed")


# Start cleanup thread
_cleanup_thread = threading.Thread(target=cleanup_expired_terminal_sessions, daemon=True)
_cleanup_thread.start()
