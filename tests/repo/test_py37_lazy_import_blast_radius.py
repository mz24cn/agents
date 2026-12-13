"""Why a compile failure in a lazily imported module showed up as "directory exists".

The report: on Python 3.7, creating a new chat failed with

    Failed to create session: Session directory already exists: .../261201_173713

while the same build was fine on 3.10+, and the reported session id was simply the
current time -- so "stale clock" and "duplicate id" could not both be true.

They were not. The chain, in code:

  1. handler_infer.py:685  create_session() -- makedirs(chat_data/<YYMMDD_HHMMSS>)
     The directory exists from this moment on.
  2. handler_infer.py:711  session_manager.on_session_created(...)
     session_manager.py:1433  from runtime.category_tree_builder import ...
     On 3.7 that import raised SyntaxError (f-string expression part cannot include
     a backslash, category_tree_builder.py:617) -- a module nothing imports at boot,
     so the failure only appeared on this route.
  3. handler_infer.py:721  ``except OSError`` does not catch SyntaxError, so the
     request died in socketserver with no HTTP answer at all -- and the session
     directory from step 1 stayed behind as an orphan: registered in index.json,
     never any conversation.json.
  4. The client retried and landed on the same id (ids carry one-second
     resolution and the monotonic counter lives per process, so a retry served
     after a restart repeats one), hit the ``os.path.exists`` guard in
     ``create_session``, and the *user* was told the directory exists -- the
     leftover of the request before it.

No concurrency and no clock weirdness are needed. The error the user sees is about
a directory the previous, unrelated-looking failure created.
"""

import http.client
import json
import pathlib
import sys
from unittest.mock import patch

import pytest

from runtime.registry import ModelRegistry, ToolRegistry
from runtime.runtime import Runtime
from runtime.server import RuntimeHTTPServer

BLOCKED_MODULE = "runtime.category_tree_builder"
PY37_MSG = "f-string expression part cannot include a backslash"


class _FailImportLikePy37:
    """A meta-path finder that fails the lazy import the way 3.7's compiler did."""

    def find_spec(self, fullname, path=None, target=None):
        if fullname != BLOCKED_MODULE:
            return None
        # 3.7's compiler raised exactly this while compiling the module.
        raise SyntaxError(
            PY37_MSG,
            ("/root/agents/runtime/category_tree_builder.py", 617, 26, None),
        )


@pytest.fixture()
def server(tmp_path, monkeypatch):
    """A live server whose category_tree_builder cannot be imported.

    ``session_timestamp`` is pinned so that two new-chat attempts collide on one
    id -- what a retry landing in a different process (across a restart) still
    does, since the monotonic counter only spans one process.
    """
    monkeypatch.setattr("runtime.context_manager.session_timestamp",
                        lambda: "261201_173713")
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


def _post_new_chat(srv, body):
    conn = http.client.HTTPConnection("127.0.0.1", srv.port, timeout=5)
    try:
        conn.request("POST", "/v1/infer",
                     json.dumps(body, ensure_ascii=False).encode("utf-8"),
                     {"Content-Type": "application/json"})
        response = conn.getresponse()
        return response.status, response.read().decode("utf-8")
    except Exception as exc:                       # the request died on the server
        return None, f"{type(exc).__name__}: {exc}"
    finally:
        conn.close()


def _body(workspace):
    return {
        "messages": [{"role": "user", "content": "hi"}],
        "model_id": "test-model",
        "stream": False,
        "session_id": "new",
        "workspace": workspace,
    }


def test_the_lazy_import_is_what_kills_the_new_chat(server, tmp_path):
    """The first new chat gets no answer at all and leaves an empty session dir.

    Nothing the client can see says "SyntaxError": the exception escaped the
    handler (``except OSError`` at handler_infer.py:721 cannot catch it) and
    socketserver closed the connection.
    """
    status, body = _post_new_chat(server, _body(str(tmp_path)))

    # How the client learns about it depends on the build: the deployed build let
    # the SyntaxError escape the handler (socketserver closed the connection, no
    # HTTP answer at all), while a later build reports "Inference failed: <cause>".
    # What both have in common is what the client is NOT told: nothing about a
    # directory.
    assert status != 200, "the new chat did not succeed"
    assert "already exists" not in body
    orphan = pathlib.Path(server._context_manager._chats_dir) / "261201_173713"
    assert orphan.is_dir(), "the session dir was created before the import blew up"
    assert not (orphan / "conversation.json").exists(), \
        "and no conversation was ever written into it"


def test_the_next_attempt_blames_the_directory_not_the_import(server, tmp_path):
    """A retry inside the same second gets the misleading error the user reported."""
    status, body = _post_new_chat(server, _body(str(tmp_path)))
    assert status != 200 and "already exists" not in body

    status2, body2 = _post_new_chat(server, _body(str(tmp_path)))

    assert status2 == 500
    assert "Failed to create session: Session directory already exists" in body2
    assert "261201_173713" in body2
    # The real cause is nowhere in what the client is told.
    assert PY37_MSG not in body2 and "SyntaxError" not in body2


def test_the_same_request_works_once_the_module_imports(server, tmp_path):
    """Control: without the 3.7 compile failure the session itself is created.

    (No assertion that ``sys.modules`` lacks the module: other tests in this run
    may already have imported it for real, which is the state being simulated.)
    """
    sys.meta_path = [f for f in sys.meta_path
                     if not isinstance(f, _FailImportLikePy37)]
    status, body = _post_new_chat(server, _body(str(tmp_path)))

    assert "Failed to create session" not in body
    assert "Session directory already exists" not in body
    # The session itself got built (the model is not registered in this fixture,
    # so the run stops later -- that is irrelevant to the chain under test).
    assert pathlib.Path(server._context_manager._chats_dir, "261201_173713").is_dir(), \
        "the chat got its session"
