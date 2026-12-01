"""A failed request must leave its **original** exception in the log.

What went wrong in the "Session directory already exists" investigation (see
tests/test_py37_lazy_import_blast_radius.py for the failure chain): the request
that actually broke died inside a route handler on a SyntaxError raised by a lazy
import -- and the log kept nothing of it that could be used:

  * ``socketserver.handle_error()`` wrote a bare traceback to ``sys.stderr``:
    no timestamp, no route, no session, and nowhere near the ``.../sessions/tree``
    or ``POST /infer`` line a reader would grep for;
  * the one place that did catch something (``on_session_created``) logged
    ``"%s" % exc`` only -- i.e. the half sentence "f-string expression part cannot
    include a backslash", with no file, no line number and no traceback, so it
    could not be tied to any session or to the follow-up symptom.

So the only error that survived in the log was the *second-order* symptom of the
retry ("directory already exists"), which pointed at the disk and the clock
instead of at a compile error. These tests pin the reporting contract:

  * the exception type, its message verbatim, and its traceback are logged with
    the route that raised them;
  * the traceback is logged once, not twice;
  * errors outside route handlers are still reported through the logger;
  * a client that walks away mid-response is not reported as an error;
  * none of this changes what the client sees: the exception still propagates.
"""

import json
import logging
import os
import sys
from unittest.mock import patch

import pytest

import runtime.server as server_mod
from runtime.registry import ModelRegistry, ToolRegistry
from runtime.runtime import Runtime
from runtime.server import RuntimeHTTPServer

BLOCKED_MODULE = "runtime.category_tree_builder"
PY37_MSG = "f-string expression part cannot include a backslash"
PY37_SITE = 'category_tree_builder.py", line 617'


class _FailImportLikePy37:
    """A meta-path finder that fails the lazy import the way 3.7's compiler did."""

    def find_spec(self, fullname, path=None, target=None):
        if fullname != BLOCKED_MODULE:
            return None
        # 3.7's compiler raised exactly this while compiling the module.
        raise SyntaxError(PY37_MSG, ("/root/agents/runtime/category_tree_builder.py",
                                     617, 26, None))


@pytest.fixture()
def server(tmp_path):
    """Live server in which ``runtime.category_tree_builder`` cannot be imported."""
    # A previous successful import leaves two traces: the module in sys.modules and
    # the attribute on its package -- "from runtime import category_tree_builder"
    # resolves through the attribute without consulting sys.meta_path, so both go.
    saved = sys.modules.pop(BLOCKED_MODULE, None)
    pkg_attr = getattr(sys.modules["runtime"], "category_tree_builder", None)
    if pkg_attr is not None:
        delattr(sys.modules["runtime"], "category_tree_builder")
    finder = _FailImportLikePy37()
    sys.meta_path.insert(0, finder)
    try:
        with patch("runtime.server._MODELS_PATH", str(tmp_path / "models.json")), \
             patch("runtime.server._TOOLS_PATH", str(tmp_path / "tools.json")), \
             patch("runtime.server._PROMPT_TEMPLATES_PATH",
                   str(tmp_path / "prompt_templates.json")), \
             patch("runtime.server._AUTH_PATH", str(tmp_path / "auth.json")), \
             patch("runtime.server._DATA_DIR", str(tmp_path)):
            srv = RuntimeHTTPServer(
                Runtime(ModelRegistry(), ToolRegistry()),
                chats_dir=str(tmp_path / "chat_data"),
            )
            srv.start_background(host="127.0.0.1", port=0)
            yield srv
            srv.stop()
    finally:
        try:
            sys.meta_path.remove(finder)
        except ValueError:  # pragma: no cover
            pass
        sys.modules.pop(BLOCKED_MODULE, None)
        if pkg_attr is not None:
            setattr(sys.modules["runtime"], "category_tree_builder", pkg_attr)
        if saved is not None:
            sys.modules[BLOCKED_MODULE] = saved


def _get(srv, path):
    import http.client
    conn = http.client.HTTPConnection("127.0.0.1", srv.port, timeout=5)
    try:
        conn.request("GET", path)
        response = conn.getresponse()
        return response.status, response.read().decode("utf-8")
    except Exception as exc:
        return None, f"{type(exc).__name__}: {exc}"
    finally:
        conn.close()


def _raise_in_handle_error(exc):
    """Run server_mod._ThreadingHTTPServer.handle_error() with *exc* in flight.

    handle_error() only reads ``sys.exc_info()`` and logs, so it can be driven
    without a bound socket or a real connection.
    """
    try:
        raise exc
    except Exception:
        server_mod._ThreadingHTTPServer.handle_error(
            None, None, ("203.0.113.7", 51_000))


# ---------------------------------------------------------------------------
# The route handler case: the SyntaxError itself must end up in the log.
# ---------------------------------------------------------------------------

def test_route_handler_crash_logs_the_original_exception_with_its_traceback(
        server, caplog, capsys):
    """GET /v1/sessions/tree dies on the blocked lazy import -- loudly, in the log.

    Same shape as the deployed traceback the user eventually found by hand
    (``/root/agents/runtime/category_tree_builder.py`` line 617), except the
    client-visible outcome is unchanged: the connection just ends.
    """
    with caplog.at_level(logging.ERROR, logger="runtime.server"):
        status, _body = _get(server, "/v1/sessions/tree")

    # Behaviour unchanged: no HTTP answer at all.
    assert status is None, f"expected a dead connection, got {status}"

    text = caplog.text
    # ...and now the log carries the cause, with the route that raised it.
    assert "_handle_session_category_tree" in text
    assert "GET /v1/sessions/tree" in text
    assert "SyntaxError" in text
    assert PY37_MSG in text, "the original message must be kept verbatim"
    assert "Traceback (most recent call last)" in text
    assert PY37_SITE in text, "the log must show which file/line raised"
    # Reported once: the dispatch layer logs the traceback, the socketserver-level
    # safety net adds a one-line marker instead of a second dump.
    assert text.count("Traceback (most recent call last)") == 1
    # And the old untimestamped stderr dump is gone (it is what made the failure
    # impossible to correlate with the session that produced it).
    assert "Exception happened during processing" not in capsys.readouterr().err


def test_swallowed_bookkeeping_failure_keeps_the_traceback(server, caplog):
    """A swallowed failure still has to leave the whole exception behind.

    ``on_session_created`` deliberately keeps going when session bookkeeping
    breaks -- that is right, the chat should open -- but it used to log only
    ``str(exc)``. Half a sentence with no file, no line, no traceback is not an
    audit trail.
    """
    # tree.json must exist for the fact-root path to run at all (ensure_session_facts
    # skips silently without it) -- this is the state of a real deployment.
    os.makedirs(server._session_manager.chats_dir, exist_ok=True)
    with open(server._session_manager._category_tree_path, "w", encoding="utf-8") as fh:
        json.dump({"tree": []}, fh)

    with caplog.at_level(logging.WARNING, logger="runtime.session_manager"):
        server._session_manager.on_session_created("261201_173713", "hi")

    text = caplog.text
    assert "补挂" in text
    assert "SyntaxError" in text
    assert PY37_MSG in text
    assert "Traceback (most recent call last)" in text
    assert PY37_SITE in text
    # The records carry exc_info, so structured log sinks keep the traceback too.
    assert any("补挂" in r.getMessage() and r.exc_info for r in caplog.records)


# ---------------------------------------------------------------------------
# The socketserver-level safety net.
# ---------------------------------------------------------------------------

def test_unexpected_error_outside_a_route_is_logged_not_dumped_to_stderr(caplog,
                                                                         capsys):
    """Anything else that kills a request gets the logger treatment too."""
    _raise_in_handle_error(ValueError("boom: original cause"))

    text = caplog.text
    assert "unhandled ValueError" in text
    assert "boom: original cause" in text
    assert "203.0.113.7" in text
    assert "Traceback (most recent call last)" in text
    assert "Exception happened during processing" not in capsys.readouterr().err


def test_route_logged_exception_is_not_reported_twice(caplog):
    """The safety net adds a marker line, not a second full traceback."""
    exc = RuntimeError("already reported below")
    exc._runtime_route_logged = True
    _raise_in_handle_error(exc)

    text = caplog.text
    assert "aborted by an unhandled RuntimeError" in text
    assert "Traceback (most recent call last)" not in text


def test_client_that_walks_away_mid_response_is_not_an_error(caplog):
    """SSE / terminal / page-refresh disconnects must not spam tracebacks."""
    caplog.set_level(logging.INFO)
    _raise_in_handle_error(ConnectionResetError(104, "Connection reset by peer"))

    assert "Traceback (most recent call last)" not in caplog.text
    assert [r.levelno for r in caplog.records] == [logging.INFO]
    assert "closed while handling the request" in caplog.text
