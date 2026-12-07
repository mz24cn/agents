"""Route table guard: the dispatch table and the handler classes cannot drift.

Routing is string-based: ``_ROUTES`` maps a compiled URL pattern to a *method
name*, and ``_dispatch_route`` looks it up with ``getattr``.  Nothing at import
time connects the two, so a renamed or moved handler leaves a route that fails
only when a client hits it (a 500 with an ``AttributeError`` in the log), and a
handler that was never registered answers as a plain 404.  Both are silent
during review because they live in two different files.

These tests read the real dispatch objects — ``runtime.handler_base._ROUTES``
and the composed handler class ``runtime.server._RuntimeRequestHandler``, i.e.
exactly what ``_dispatch_route`` uses — and additionally drive
``_dispatch_route`` itself so the table is checked through the real dispatch
path rather than through a hand-copied list.
"""
from __future__ import annotations

import inspect
import pathlib
import re

import runtime.handler_base as handler_base
import runtime.server as server_mod

_ROUTES = handler_base._ROUTES
_HANDLER_CLS = server_mod._RuntimeRequestHandler

# Handlers that are legitimately absent from _ROUTES, with where they are
# dispatched from instead.  Each one is reachable without a URL route: the three
# WebSocket handlers are entered from the ``Upgrade: websocket`` branch of
# do_GET (a route-table entry would answer them as plain HTTP), the static-file
# handler is the do_GET fallback once the table has missed, and the four setup
# handlers are selected by the ``op=`` switch inside the /v1/setup command
# handler.  The test asserts this whitelist is exact, so a *new* handler that is
# neither routed nor dispatched from one of those known places fails the test and
# has to say where it is reachable from.
_OFF_TABLE_HANDLERS = {
    "_handle_terminal_mux_ws": "do_GET WebSocket upgrade branch (terminal mux)",
    "_handle_tunnel_ws": "do_GET WebSocket upgrade branch (remote-exec tunnel)",
    "_handle_asr_ws": "do_GET WebSocket upgrade branch (voice input)",
    "_handle_static_file": "do_GET fallback after the route table misses",
    "_handle_setup_update": "/v1/setup op=update",
    "_handle_setup_source_hello": "/v1/setup op=source-hello",
    "_handle_setup_push_update": "/v1/setup op=push",
    "_handle_setup_restart_backend": "/v1/setup op=restart_backend",
}


def _routed_handler_names() -> set[str]:
    return {name for table in _ROUTES.values() for _, name, _ in table}


def _defined_handler_names() -> set[str]:
    """Every ``_handle_*`` method reachable on the real handler class."""
    names = set()
    for klass in _HANDLER_CLS.__mro__:
        for attr_name, attr in vars(klass).items():
            if attr_name.startswith("_handle_") and callable(attr):
                names.add(attr_name)
    return names


def test_every_routed_handler_exists_on_the_handler_class():
    missing = []
    for method, table in _ROUTES.items():
        for pattern, name, _converters in table:
            attr = getattr(_HANDLER_CLS, name, None)
            if not callable(attr):
                missing.append(f"{method} {pattern.pattern!r} -> {name}")
    assert not missing, "route table names a handler the class does not have: " + "; ".join(missing)


def test_route_patterns_are_anchored_and_methods_are_uppercase():
    """An unanchored pattern silently swallows neighbouring URLs (``^/v1/env``
    would also match ``/v1/environment``); a lowercase method key can never be
    looked up because ``_dispatch_route`` uses ``self.command``."""
    problems = []
    for method, table in _ROUTES.items():
        if method != method.upper():
            problems.append(f"method key {method!r} is not upper-case")
        for pattern, name, _converters in table:
            src = pattern.pattern
            if not src.startswith("^"):
                problems.append(f"{method} {name}: pattern {src!r} is not anchored at the start")
            if not (src.endswith("$") or src.endswith(")$")):
                problems.append(f"{method} {name}: pattern {src!r} is not anchored at the end")
    assert not problems, "unsound route patterns: " + "; ".join(problems)


def test_off_table_handlers_are_exactly_the_whitelisted_ones():
    unrouted = _defined_handler_names() - _routed_handler_names()
    assert unrouted == set(_OFF_TABLE_HANDLERS), (
        "handlers not reachable through the route table: "
        f"unexpected={sorted(unrouted - set(_OFF_TABLE_HANDLERS))} "
        f"stale={sorted(set(_OFF_TABLE_HANDLERS) - unrouted)}"
    )


def test_off_table_handlers_really_are_called_somewhere():
    """The whitelist is a claim about a dispatch site, so check the claim.

    Without this, an entry here could hide a handler nobody calls — the guard
    would keep the route table honest while the dead handler stayed invisible.
    """
    sources = {
        path: path.read_text(encoding="utf-8")
        for path in (pathlib.Path(__file__).resolve().parent.parent / "runtime").glob("*.py")
    }
    for name, reason in _OFF_TABLE_HANDLERS.items():
        call_sites = [
            str(path)
            for path, text in sources.items()
            if re.search(rf"(?<!def )self\.{name}\(", text)
        ]
        assert call_sites, f"{name} (kept off the route table because: {reason}) has no call site"
        # Routed handlers must not also be called by hand, or the two dispatch
        # paths can disagree about the same request.
        assert name not in _routed_handler_names(), f"{name} is both routed and called directly"


def test_dispatch_route_drives_the_table():
    """Drive the real dispatch: pattern match -> getattr -> call, converters."""
    handler = object.__new__(_HANDLER_CLS)  # no socket: only the routing part runs
    seen = []

    def _stub(name):
        def _call(*groups):
            seen.append((name, groups))
        return _call

    for name in ("_handle_get_skill_body", "_handle_list_sessions", "_handle_get_session"):
        setattr(handler, name, _stub(name))

    # A converter runs (URL-decode) and a group is passed through unchanged.
    assert handler._dispatch_route("GET", "/v1/tools/skill/my%20skill") is True
    assert seen == [("_handle_get_skill_body", ("my skill",))]

    assert handler._dispatch_route("GET", "/v1/sessions") is True
    assert handler._dispatch_route("GET", "/v1/sessions/abc123") is True
    assert seen[-1] == ("_handle_get_session", ("abc123",))

    # Method matters as much as path: the same path under an unrouted verb misses.
    assert handler._dispatch_route("PATCH", "/v1/sessions") is False
    # ... and so does an unregistered path.
    assert handler._dispatch_route("GET", "/v1/sessions//") is False
    # More-specific route wins over the generic one for the same prefix.
    seen.clear()
    setattr(handler, "_handle_list_sessions", _stub("_handle_list_sessions"))
    setattr(handler, "_handle_session_category_tree", _stub("_handle_session_category_tree"))
    assert handler._dispatch_route("GET", "/v1/sessions/tree") is True
    assert [name for name, _ in seen] == ["_handle_session_category_tree"]


def test_handler_signature_matches_route_converters():
    """A route that passes fewer/more arguments than the handler wants is a
    runtime TypeError, not a review finding."""
    for method, table in _ROUTES.items():
        for pattern, name, converters in table:
            handler = getattr(_HANDLER_CLS, name)
            try:
                sig = inspect.signature(handler)
            except (TypeError, ValueError):  # pragma: no cover - builtins
                continue
            params = [
                p for p in sig.parameters.values()
                if p.kind not in (p.VAR_POSITIONAL, p.VAR_KEYWORD)
            ]
            if any(p.kind is p.POSITIONAL_OR_KEYWORD and p.default is not p.empty
                   for p in params):
                continue
            passed = pattern.groups
            positional = [p for p in params if p.name != "self"]
            assert passed == len(positional), (
                f"{method} {pattern.pattern!r} -> {name}: pattern supplies {passed} "
                f"argument(s), handler takes {len(positional)} ({[p.name for p in positional]})"
            )
            assert len(converters) <= pattern.groups, (
                f"{method} {pattern.pattern!r}: {len(converters)} converter(s) for "
                f"{pattern.groups} group(s)"
            )
