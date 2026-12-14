"""Client-side tools for the terminal front end: AskUser and local_shell.

A client-side tool is registered on the agent service as JSON only - name,
description, parameter schema - and the service never runs it.  When the model
calls one, the inference loop ends *normally* and hands the call back
(``client_tool_calls``), and this module is what the terminal runs locally to
answer it.  The result is posted back into the same session as a ``role='tool'``
message and the loop continues.

Presentation is *not* decided here: ``ask_user`` is injected by the caller
(``tui/app.py`` owns the terminal), which keeps this module importable and
testable on its own.

Execution of ``local_shell`` is delegated, not reimplemented: the command goes to
the agent service's own ``exec_shell`` (``runtime/builtin_tools_coding.py``),
imported lazily so this module still imports - and AskUser still works - on a
machine that has no service checkout.  That import is affordable because tool
execution no longer drags inference in: ``runtime.builtin_tools_coding`` closes
over 5 modules with no model, provider, session or agent code among them
(``tests/repo/test_execution_closure.py``).  The tool *definitions* stay local
copies on purpose: a terminal declares what it can run without importing the
service.

The contract is mirrored in ``runtime/client_tools.py`` (the specification and
the ``tools.json`` registration) and ``web/src/lib/client-tools.js`` (browser);
``tests/contract/test_client_tool_catalogue.py`` fails if the three drift apart.
"""

from __future__ import annotations

import importlib
import json
import os
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

# ---------------------------------------------------------------------------
# Definitions shipped with every request ("client_tools")
# ---------------------------------------------------------------------------

ASKUSER_TOOL: Dict[str, Any] = {
    "name": "AskUser",
    "description": (
        "Ask the human user a question and wait for them to choose one of the given "
        "options. Use it when only the user can decide: a requirement that is "
        "ambiguous, a real trade-off between approaches, a risky or irreversible "
        "action, or a choice among alternatives you cannot rank from the information "
        "given. Ask one question per call, with 2-8 short mutually exclusive options. "
        "The result is the chosen option verbatim. Take that choice into account in "
        "the next step, and never invent an answer on the user's behalf."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "question": {
                "type": "string",
                "description": (
                    "The question to put in front of the user. Ask it in the language the "
                    "user is writing in, in one or two sentences, self-contained enough to "
                    "answer without re-reading the transcript."
                ),
            },
            "options": {
                "type": "array",
                "minItems": 2,
                "maxItems": 8,
                "items": {"type": "string", "minLength": 1},
                "description": (
                    "The choices the user can pick from, in display order. They must be "
                    "mutually exclusive and actionable, a few words each; the chosen string "
                    "comes back verbatim, so phrase each one as the decision it represents. "
                    "Free text is not offered - if 'something else' is a real possibility, "
                    "say so in the question and let the user answer in their next message."
                ),
            },
            "timeout": {
                "type": "integer",
                "minimum": 0,
                "default": 0,
                "description": (
                    "Seconds to wait for the user. 0 (the default) waits forever, which is "
                    "the right choice for anything the user has to think about. Use a "
                    "positive value only when waiting is actually worse than deciding, and "
                    "pair it with `default_option`."
                ),
            },
            "default_option": {
                "type": "string",
                "description": (
                    "The option applied by itself when the countdown in `timeout` runs out "
                    "and the user has not answered. Must be one of `options`; ignored when "
                    "`timeout` is 0."
                ),
            },
        },
        "required": ["question", "options"],
    },
}

LOCAL_SHELL_TOOL: Dict[str, Any] = {
    "name": "local_shell",
    "description": (
        "Run a shell command on the machine this conversation is being driven from "
        "(the user's own machine, not the agent service host). The client runs it "
        "with the same executor as the agent service's own exec_shell, so the shell "
        "is the system one and the result has the same shape: exit_code, stdout, "
        "stderr, plus truncated / omitted_lines when the output was capped. "
        "Available only when the user's client offers it - use it for things that "
        "have to happen where the user is sitting (opening a local file, checking "
        "local tooling), never for work the agent service can do itself."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "command": {
                "type": "string",
                "description": (
                    "The command line to run in the caller's shell: /bin/sh on "
                    "Linux/macOS, cmd.exe on Windows."
                ),
            },
            "timeout": {
                "type": "integer",
                "minimum": 1,
                "description": "Seconds to wait for the command before killing it.",
            },
        },
        "required": ["command"],
    },
}

#: How long a handed-back ``local_shell`` call may run when the model does not
#: say.  Deliberately shorter than the service's own default: the answer travels
#: back inside an HTTP request the terminal is still waiting on.
SHELL_DEFAULT_TIMEOUT = 120

#: Answers the model may get that were not really the user's decision.
CANCELLED_ANSWER = "(the user closed the question without choosing)"


def client_tool_definitions(include_shell: bool = False,
                            include_ask_user: bool = True) -> List[Dict[str, Any]]:
    """The ``client_tools`` array to send with every inference request.

    ``AskUser`` is on by default because a terminal has no tool list to tick:
    it is how the model reaches the human instead of guessing. ``--no-ask-user``
    turns it off for callers that want a strictly unattended run.
    """
    tools = []
    if include_ask_user:
        tools.append(ASKUSER_TOOL)
    if include_shell:
        tools.append(LOCAL_SHELL_TOOL)
    return tools


def client_tool_names(include_shell: bool = False,
                      include_ask_user: bool = True) -> List[str]:
    return [t["name"] for t in client_tool_definitions(include_shell, include_ask_user)]


# ---------------------------------------------------------------------------
# Argument handling
# ---------------------------------------------------------------------------

def parse_arguments(arguments: Any) -> Dict[str, Any]:
    """Accept the JSON string the service hands back, or an already-parsed dict."""
    if isinstance(arguments, dict):
        return arguments
    if isinstance(arguments, str):
        raw = arguments.strip()
        if not raw:
            return {}
        try:
            parsed = json.loads(raw)
        except ValueError:
            # Not JSON at all: keep it as-is under ``_raw`` and let each handler
            # use it for its one required field rather than dropping the value.
            return {"_raw": raw}
        return parsed if isinstance(parsed, dict) else {"value": parsed}
    return {}


def question_request(args: Dict[str, Any]) -> Tuple[str, List[str], int, Optional[str]]:
    """Normalise an ``AskUser`` call into ``(question, options, timeout, default)``.

    Tolerant on purpose: a model may send numbers as strings, one option where
    two are required, or a default that only resembles one of the options.  The
    caller still gets a usable question out of it.
    """
    question = str(args.get("question") or args.get("_raw") or "").strip()
    raw_options = args.get("options")
    if isinstance(raw_options, str):
        raw_options = [line for line in raw_options.splitlines() if line.strip()]
    if not isinstance(raw_options, list):
        raw_options = []
    options: List[str] = []
    for item in raw_options:
        if item is None:
            continue
        text = str(item).strip()
        if text and text not in options:
            options.append(text)
    if not question:
        question = "请选择"
    try:
        timeout = int(args.get("timeout") or 0)
    except (TypeError, ValueError):
        timeout = 0
    timeout = max(0, timeout)
    default_raw = args.get("default_option")
    default = str(default_raw).strip() if default_raw is not None and str(default_raw).strip() else None
    return question, options, timeout, default


def normalize_answer(options: List[str], answer: Any) -> Optional[str]:
    """Map a user answer onto one of *options*, or ``None`` when it matches none.

    Accepts the exact string, a case/whitespace-insensitive match, a 1-based
    number, or a prefix that only one option starts with.
    """
    if answer is None:
        return None
    text = str(answer).strip()
    if not text:
        return None
    for option in options:
        if option == text:
            return option
    folded = text.casefold()
    for option in options:
        if option.casefold() == folded:
            return option
    try:
        index = int(text)
    except ValueError:
        index = 0
    if 1 <= index <= len(options):
        return options[index - 1]
    hits = [option for option in options if option.casefold().startswith(folded)]
    if len(hits) == 1:
        return hits[0]
    return None


# ---------------------------------------------------------------------------
# AskUser
# ---------------------------------------------------------------------------

def run_ask_user(args: Dict[str, Any], ask_user: Callable[..., Optional[str]],
                 clock: Callable[[], float] = time.monotonic) -> str:
    """Ask through *ask_user* and render the answer as the tool result.

    ``ask_user(question, options, timeout, default_option, deadline)`` returns
    the chosen option (any spelling), a marker string, or ``None`` for no
    answer.  The result text keeps the option verbatim so the model can quote
    it, and says out loud when the answer was not really the user's decision.
    """
    question, options, timeout, default = question_request(args)
    deadline = None if timeout <= 0 else clock() + timeout
    answer = ask_user(question, options, timeout, default, deadline)

    if answer is None:
        if timeout > 0:
            picked = normalize_answer(options, default)
            if picked is not None:
                return f"{picked} (auto-selected: the user did not answer within {timeout}s)"
            return f"(no answer: the user did not respond within {timeout}s and no default_option was given)"
        return CANCELLED_ANSWER
    picked = normalize_answer(options, answer)
    if picked is not None:
        return picked
    # An answer outside the list (a client that offers free text, or a stale
    # definition): report it as given rather than throwing it away.
    return str(answer).strip()


# ---------------------------------------------------------------------------
# local_shell — run by the agent service's own ``exec_shell``
# ---------------------------------------------------------------------------

#: Where the executor comes from.  This used to be a second, smaller shell
#: runner written here by hand: spawn, cap lines, cap columns, kill on timeout.
#: Importing the service's ``exec_shell`` instead is safe now that the tool
#: execution side no longer imports the inference side -- ``import
#: runtime.builtin_tools_coding`` is 5 modules / ~6,500 lines, with no model,
#: provider, session or agent module among them
#: (tests/repo/test_execution_closure.py).
EXECUTOR_MODULE = "runtime.builtin_tools_coding"


def _shell_executor():
    """The service's ``exec_shell`` callable, or ``None`` if it is not importable."""
    try:
        module = importlib.import_module(EXECUTOR_MODULE)
    except ImportError:
        return None
    return getattr(module, "_exec_shell", None)


def run_local_shell(args: Dict[str, Any], workspace: Optional[str] = None,
                    default_timeout: int = SHELL_DEFAULT_TIMEOUT) -> str:
    """Run the command here, with the tool the agent service itself would have used.

    ``exec_shell`` finds its working directory through the request context, so
    pointing that at *workspace* is all it takes to make the service's executor
    run on the caller's machine, in the terminal's directory.  What that
    removes from this file: the spawn, the line/column caps, the timeout and its
    kill, ``TERM=dumb``, the shell choice, and the empty-command error -- the
    model now gets byte-for-byte the result shape it already knows from the
    service's own shell tool, which is the whole point of offering a local one.
    It also gets what it gets from the service: a ``changed_files`` report when
    the command moved something in a git working tree.

    Two consequences of using the real executor rather than a hand-written one:

    * the command goes to the system shell (``shell=True``: ``/bin/sh`` on
      Linux/macOS, ``cmd.exe`` on Windows) instead of the bash/PowerShell the old
      local runner preferred;
    * the changed-files report costs two ``git status`` runs in a git working
      tree, here as on the service -- ``EXEC_REPORT_CHANGES=0`` turns it off.
    """
    command = args.get("command")
    if not isinstance(command, str):
        command = args.get("_raw")          # tolerate a bare, non-JSON argument
    try:
        timeout = int(args.get("timeout") or default_timeout)
    except (TypeError, ValueError):
        timeout = default_timeout
    timeout = max(1, timeout)

    executor = _shell_executor()
    if executor is None:
        return json.dumps({
            "error": "ExecutorUnavailable",
            "message": ("this terminal cannot import %s, so it has no shell "
                        "executor to run the command with" % EXECUTOR_MODULE),
        }, ensure_ascii=False)

    from runtime.common import restore_request_context, set_request_context, snapshot_request_context

    saved = snapshot_request_context()
    where = workspace or os.getcwd()
    set_request_context(workspace=where, workspace_root=where)
    try:
        return executor(command, timeout=timeout)
    finally:
        restore_request_context(saved)


# ---------------------------------------------------------------------------
# Dispatch
# ---------------------------------------------------------------------------

def supports(name: str, include_shell: bool = False,
             include_ask_user: bool = True) -> bool:
    return name in client_tool_names(include_shell, include_ask_user)


def run_client_tool(name: str, arguments: Any, *,
                    ask_user: Callable[..., Optional[str]],
                    workspace: Optional[str] = None,
                    include_shell: bool = False) -> str:
    """Execute one handed-back client tool call and return its tool result text."""
    args = parse_arguments(arguments)
    if name == ASKUSER_TOOL["name"]:
        return run_ask_user(args, ask_user)
    if name == LOCAL_SHELL_TOOL["name"]:
        if not include_shell:
            return json.dumps({
                "error": "NotOffered",
                "message": "this terminal did not enable --local-shell",
            }, ensure_ascii=False)
        return run_local_shell(args, workspace=workspace)
    return json.dumps({
        "error": "UnknownClientTool",
        "message": f"this client cannot execute '{name}'",
    }, ensure_ascii=False)


def tool_result_message(call: Dict[str, Any], content: str) -> Dict[str, Any]:
    """The ``role='tool'`` message that answers a handed-back call."""
    message: Dict[str, Any] = {
        "role": "tool",
        "content": "" if content is None else str(content),
    }
    call_id = call.get("id")
    if call_id:
        message["tool_use_id"] = call_id
    name = call.get("name")
    if name:
        message["name"] = name
    return message


def pending_client_calls_from_messages(messages: List[Dict[str, Any]],
                                       names: List[str]) -> List[Dict[str, Any]]:
    """Calls in *messages* that were declared but never answered.

    The fallback path for a service that ends the stream without naming the
    handoff: the assistant turn declares the call, and no ``role='tool'`` frame
    with that ``tool_use_id`` follows it.
    """
    answered = set()
    for message in messages:
        if not isinstance(message, dict):
            continue
        if message.get("role") == "tool":
            answer_id = message.get("tool_use_id") or message.get("tool_call_id")
            if answer_id:
                answered.add(answer_id)
    pending: List[Dict[str, Any]] = []
    for message in messages:
        if not isinstance(message, dict) or message.get("role") != "assistant":
            continue
        for call in (message.get("tool_calls") or []):
            if not isinstance(call, dict):
                continue
            name = call.get("name")
            if name not in names:
                continue
            call_id = call.get("id") or call.get("tool_use_id")
            if call_id and call_id in answered:
                continue
            arguments = call.get("arguments")
            if arguments is None:
                function = call.get("function") or {}
                arguments = function.get("arguments")
            pending.append({
                "id": call_id or f"client-{name}-{len(pending)}",
                "name": name,
                "arguments": arguments if isinstance(arguments, str) else json.dumps(
                    arguments or {}, ensure_ascii=False),
            })
    return pending


def elapsed(deadline: Optional[float], clock: Callable[[], float] = time.monotonic) -> float:
    """Seconds left until *deadline* (``0.0`` once passed, ``inf`` if none)."""
    if deadline is None:
        return float("inf")
    return max(0.0, deadline - clock())
