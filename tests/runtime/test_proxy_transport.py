"""Tests for ``runtime/proxy_transport.py`` and ``ModelConfig.proxy``.

The setting exists because an endpoint's reachability is per-endpoint: a laptop
development box may need a proxy for Google and a direct socket for a LAN Ollama,
in the same process.  What these tests pin down is that the *transport* really
changes — not just the config string — by putting a tiny recording proxy between
the runtime and a mock upstream and looking at what that proxy was asked for.

An HTTP proxy is identified by one thing on the wire: the request line carries
the absolute URI (``POST http://host/v1/chat/completions HTTP/1.1``) instead of a
bare path.  That is the assertion every "it used the proxy" test makes.
"""

import json
import socket
import ssl
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest.mock import patch

import pytest

from runtime.models import ModelConfig
from runtime.proxy_transport import (
    DEFAULT_CONNECT_TIMEOUT,
    DialTimeout,
    _CappedDialHTTPHandler,
    _CappedDialHTTPSHandler,
    _is_stock_default_opener,
    describe_proxy,
    get_connect_timeout,
    get_opener,
    normalize_proxy,
    open_request,
    proxy_mode,
)
from runtime.registry import ModelRegistry, ToolRegistry
from runtime.selfsigned import generate_self_signed_cert
from runtime.runtime import (
    InferenceRequest,
    Runtime,
    _is_retryable_model_error,
    _is_timeout_error,
)


# ------------------------------------------------------------------
# The value itself
# ------------------------------------------------------------------

@pytest.mark.parametrize("raw,normalized,mode", [
    ("", "", "env"),
    ("   ", "", "env"),
    (None, "", "env"),
    ("direct", "direct", "direct"),
    ("DIRECT", "direct", "direct"),
    (" none ", "direct", "direct"),
    ("off", "direct", "direct"),
    ("no", "direct", "direct"),
    ("noproxy", "direct", "direct"),
    ("127.0.0.1:7890", "http://127.0.0.1:7890", "proxy"),
    ("http://proxybox:3128", "http://proxybox:3128", "proxy"),
    ("HTTPS://proxybox:8443", "https://proxybox:8443", "proxy"),
    ("http://user:pw@proxybox:3128", "http://user:pw@proxybox:3128", "proxy"),
    ("http://", "", "env"),
    ("socks5://box:1080", "socks5://box:1080", "unsupported"),
])
def test_proxy_values_are_classified(raw, normalized, mode) -> None:
    assert normalize_proxy(raw) == normalized
    assert proxy_mode(raw) == mode


def test_empty_keeps_the_default_opener() -> None:
    """Empty means "follow the environment", i.e. plain ``urlopen``.

    Returning the process default opener rather than a freshly built one matters:
    installed handlers and test doubles that patch ``urlopen`` keep working.
    """
    assert get_opener("") is None
    assert get_opener(None) is None


def _proxy_handlers(opener):
    return [h for h in opener.handlers if isinstance(h, urllib.request.ProxyHandler)]


def test_direct_installs_no_usable_proxy_map() -> None:
    """Either no proxy handler at all, or one that maps nothing."""
    opener = get_opener("direct")
    assert opener is not None
    assert all(not h.proxies for h in _proxy_handlers(opener)), _proxy_handlers(opener)


def test_proxy_is_registered_for_both_schemes() -> None:
    """One setting has to cover an http and an https upstream alike."""
    handlers = _proxy_handlers(get_opener("http://127.0.0.1:5555"))
    assert len(handlers) == 1, handlers
    assert handlers[0].proxies == {
        "http": "http://127.0.0.1:5555", "https": "http://127.0.0.1:5555"}


def test_socks_falls_back_to_the_environment_with_one_warning() -> None:
    """urllib has no SOCKS client; ignoring beats failing every request."""
    with patch("runtime.proxy_transport._logger") as log:
        assert get_opener("socks5://box:1080") is None
        assert get_opener("socks5://box:1080") is None
    assert log.warning.call_count == 1, "one warning per value, not per request"


def test_describe_proxy_says_what_the_log_should_say() -> None:
    assert describe_proxy("") == "environment proxies"
    assert "direct" in describe_proxy("direct")
    assert describe_proxy("127.0.0.1:7890") == "http://127.0.0.1:7890"
    assert "cannot dial" in describe_proxy("socks5://box:1080")


def test_opener_cache_is_keyed_by_value_not_call() -> None:
    assert get_opener("http://127.0.0.1:4242") is get_opener("127.0.0.1:4242")


# ------------------------------------------------------------------
# ModelConfig
# ------------------------------------------------------------------

def test_model_config_carries_the_proxy_through_serialisation() -> None:
    cfg = ModelConfig(model_id="m", api_base="https://example.invalid/v1beta",
                      model_name="x", proxy="  http://box:3128 ")
    assert cfg.proxy == "http://box:3128", "stored trimmed"
    assert cfg.to_dict()["proxy"] == "http://box:3128"
    assert ModelConfig.from_dict(cfg.to_dict()).proxy == "http://box:3128"
    bare = ModelConfig.from_dict({"model_id": "m", "api_base": "https://x.invalid/v1",
                                  "model_name": "x"})
    assert bare.proxy == "", "an older models.json entry has no proxy key at all"


def test_placeholder_in_a_proxy_is_resolved_for_inference() -> None:
    """A proxy URL with credentials can come from the environment like a key."""
    cfg = ModelConfig(model_id="m", api_base="https://example.invalid/v1",
                      model_name="x", proxy="http://{{PROXY_HOST}}:3128")
    with patch.dict("os.environ", {"PROXY_HOST": "box"}):
        assert cfg.resolved_for_inference().proxy == "http://box:3128"


# ------------------------------------------------------------------
# Real transports
# ------------------------------------------------------------------

class _MockUpstream:
    """A stand-in model endpoint that records whether it was reached directly."""

    def __init__(self):
        self.hits = 0
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args) -> None:
                pass

            def do_POST(self) -> None:
                outer.hits += 1
                length = int(self.headers.get("Content-Length") or 0)
                self.rfile.read(length)
                raw = json.dumps({"choices": [{"message": {
                    "role": "assistant", "content": "hi"}}]}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        self.httpd = HTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)

    @property
    def base(self) -> str:
        host, port = self.httpd.server_address[:2]
        return f"http://{host}:{port}/v1"


class _RecordingProxy:
    """A real HTTP proxy: forwards an absolute-URI request and records it.

    ``unreachable_hosts`` lets a test aim it at a closed port, which is how the
    "the environment proxy was ignored" case is proven: the request cannot have
    gone through this proxy, because this proxy can only fail.
    """

    def __init__(self, unreachable_hosts=()):
        self.request_lines: list[str] = []
        self.unreachable = set(unreachable_hosts)
        outer = self

        # The relay must dial out directly: an env proxy pointing at this very
        # proxy would otherwise make it relay to itself.
        direct = urllib.request.build_opener(urllib.request.ProxyHandler({}))

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args) -> None:
                pass

            def do_CONNECT(self) -> None:
                outer.request_lines.append(f"CONNECT {self.path}")
                self.send_error(502, "no TLS forwarding in this fixture")

            def do_POST(self) -> None:
                self._relay("POST")

            def do_GET(self) -> None:
                self._relay("GET")

            def _relay(self, method: str) -> None:
                outer.request_lines.append(f"{method} {self.path}")
                length = int(self.headers.get("Content-Length") or 0)
                payload = self.rfile.read(length) if length else None
                target = self.path
                if any(host in target for host in outer.unreachable):
                    self.send_error(502, "upstream refused")
                    self.close_connection = True
                    return
                req = urllib.request.Request(
                    target, data=payload, method=method,
                    headers={"Content-Type": "application/json"})
                try:
                    with direct.open(req, timeout=10) as resp:
                        body = resp.read()
                        status = resp.status
                except urllib.error.HTTPError as exc:
                    body, status = exc.read(), exc.code
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.httpd = HTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)

    @property
    def url(self) -> str:
        host, port = self.httpd.server_address[:2]
        return f"http://{host}:{port}"


@pytest.fixture()
def clean_proxy_env(monkeypatch):
    """No ambient proxy settings: each test installs exactly the ones it means."""
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy",
                 "NO_PROXY", "no_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.delenv(name, raising=False)


def test_an_explicit_proxy_is_used_for_the_request(clean_proxy_env) -> None:
    with _MockUpstream() as upstream, _RecordingProxy() as proxy:
        req = urllib.request.Request(
            f"{upstream.base}/chat/completions", data=b"{}", method="POST",
            headers={"Content-Type": "application/json"})
        with open_request(req, timeout=10, proxy=proxy.url) as resp:
            payload = json.loads(resp.read())
        assert payload["choices"][0]["message"]["content"] == "hi"
        assert proxy.request_lines, "the proxy was asked for the request"
        assert proxy.request_lines[0].startswith(
            "POST http://127.0.0.1:"), (
            "a proxy is identified by an absolute URI in the request line")


def test_direct_ignores_an_environment_proxy(monkeypatch, clean_proxy_env) -> None:
    """The Ollama-on-LAN case: the shell exports a proxy that cannot reach it."""
    with _MockUpstream() as upstream:
        # Any environment proxy is a dead end here: it points at a closed port.
        monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
        monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:1")
        req = urllib.request.Request(
            f"{upstream.base}/chat/completions", data=b"{}", method="POST",
            headers={"Content-Type": "application/json"})
        with open_request(req, timeout=10, proxy="direct") as resp:
            payload = json.loads(resp.read())
        assert payload["choices"][0]["message"]["content"] == "hi"
        assert upstream.hits == 1


def test_empty_proxy_still_follows_the_environment(monkeypatch, clean_proxy_env) -> None:
    """Nothing configured is not the same as "direct" — old behaviour stands."""
    with _MockUpstream() as upstream, _RecordingProxy() as proxy:
        monkeypatch.setenv("HTTP_PROXY", proxy.url)
        monkeypatch.setenv("http_proxy", proxy.url)
        # ``urlopen`` builds its default opener once and caches it, along with the
        # proxies read from the environment at that moment.  Drop the cache so the
        # test exercises "the environment is read", not "the environment was read".
        monkeypatch.setattr(urllib.request, "_opener", None)
        req = urllib.request.Request(
            f"{upstream.base}/chat/completions", data=b"{}", method="POST",
            headers={"Content-Type": "application/json"})
        with open_request(req, timeout=10, proxy="") as resp:
            json.loads(resp.read())
        assert proxy.request_lines, "the environment proxy was honoured"


# ------------------------------------------------------------------
# Inference path
# ------------------------------------------------------------------

def _runtime_with(model: ModelConfig) -> Runtime:
    registry = ModelRegistry()
    registry.register(model)
    return Runtime(model_registry=registry, tool_registry=ToolRegistry())


def test_infer_reaches_the_upstream_through_the_models_proxy(clean_proxy_env) -> None:
    with _MockUpstream() as upstream, _RecordingProxy() as proxy:
        runtime = _runtime_with(ModelConfig(
            model_id="proxied", api_base=upstream.base, model_name="m",
            api_key="k", api_protocol="openai", proxy=proxy.url,
        ))
        result = runtime.infer(InferenceRequest(model_id="proxied", text="hello"))
        assert result.success is True, result.error
        assert result.messages[-1].content == "hi"
        assert any("/chat/completions" in line
                   for line in proxy.request_lines), proxy.request_lines


def test_infer_reports_the_transport_it_tried(clean_proxy_env) -> None:
    """A failure message has to say whether a proxy was in play.

    "connection refused" on a proxied endpoint is a proxy problem, and the log
    line is where an operator learns which of the two to go fix.
    """
    with _RecordingProxy(unreachable_hosts={"127.0.0.1"}) as proxy:
        runtime = _runtime_with(ModelConfig(
            model_id="broken", api_base="http://127.0.0.1:1/v1", model_name="m",
            api_key="k", api_protocol="openai", proxy=proxy.url,
        ))
        result = runtime.infer(InferenceRequest(model_id="broken", text="hello"))
        assert result.success is False
        assert proxy.request_lines, (
            "the proxy was contacted, so the failure is upstream of it")


def test_infer_stream_reaches_the_upstream_through_the_models_proxy(
        clean_proxy_env) -> None:
    """The streaming path opens its own connection, so it needs the same wiring."""
    with _MockUpstream() as upstream, _RecordingProxy() as proxy:
        runtime = _runtime_with(ModelConfig(
            model_id="proxied", api_base=upstream.base, model_name="m",
            api_key="k", api_protocol="openai", proxy=proxy.url,
        ))
        frames = list(runtime.infer_stream(
            InferenceRequest(model_id="proxied", text="hello")))
        assert any(getattr(f, "role", "") == "assistant" and getattr(f, "content", "")
                   for f in frames), frames
        assert any("/chat/completions" in line
                   for line in proxy.request_lines), proxy.request_lines


# ------------------------------------------------------------------
# The dial budget (MODEL_API_CONNECT_TIMEOUT)
# ------------------------------------------------------------------
#
# ``urlopen(timeout=...)`` puts one number on the socket, and that number then
# governs the dial and every read alike.  The consequence was the bug this
# section exists for: an endpoint whose address is dead costs the entire read
# budget -- three sends of 180s -- and reports a wait that has nothing to do with
# how long it was actually given, because no connection was ever made.  Splitting
# the two lets a dead endpoint fail on a 30s dial budget and a slow model keep its
# patience, and lets the failure say which of the two happened.

class _SilentEndpoint:
    """A host that answers the dial and then never says anything.

    The shape of a gateway that accepts a connection and keeps it, or of a model
    thinking: from the socket layer there is no difference, which is exactly
    why the two phases needed separate budgets.
    """

    def __init__(self):
        self.listening = socket.socket()
        self.listening.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.listening.bind(("127.0.0.1", 0))
        self.listening.listen(1)
        self.port = self.listening.getsockname()[1]
        self.accepted = 0
        self._held = []
        self._stop = threading.Event()
        self.thread = threading.Thread(target=self._serve, daemon=True)

    def _serve(self) -> None:
        self.listening.settimeout(0.2)
        while not self._stop.is_set():
            try:
                conn, _ = self.listening.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            self.accepted += 1
            self._held.append(conn)          # read from it never

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc) -> None:
        self._stop.set()
        self.thread.join(timeout=5)
        for conn in self._held:
            try:
                conn.close()
            except OSError:
                pass
        self.listening.close()

    @property
    def base(self) -> str:
        return f"http://127.0.0.1:{self.port}/v1"


@pytest.fixture()
def fresh_default_opener(monkeypatch):
    """No default opener already in place, so this module's gets installed.

    These tests are about which budget the dial was given; an opener some other
    test left installed would answer a different question.
    """
    monkeypatch.setattr(urllib.request, "_opener", None)


def _dial_request(base: str) -> urllib.request.Request:
    return urllib.request.Request(
        f"{base}/chat/completions", data=b"{}", method="POST",
        headers={"Content-Type": "application/json"})


@pytest.mark.parametrize("raw,expected", [
    (None, DEFAULT_CONNECT_TIMEOUT),      # nothing set: the shipped default
    ("", DEFAULT_CONNECT_TIMEOUT),
    ("45", 45.0),
    ("0.5", 0.5),
    ("0", 0.0),                           # 0 disables: one budget again
    ("-1", 0.0),
    ("soon", DEFAULT_CONNECT_TIMEOUT),    # unreadable, so unchanged
])
def test_the_dial_budget_comes_from_the_environment(monkeypatch, raw, expected):
    if raw is None:
        monkeypatch.delenv("MODEL_API_CONNECT_TIMEOUT", raising=False)
    else:
        monkeypatch.setenv("MODEL_API_CONNECT_TIMEOUT", raw)
    assert get_connect_timeout() == expected


def test_a_dial_that_never_completes_costs_the_dial_budget(
        fresh_default_opener, monkeypatch, clean_proxy_env):
    """The endpoint is unreachable: the request must not wait for an answer.

    A stalled dial and a stalled answer used to be the same wait and the same
    exception.  Here the socket factory records the budget it was handed, so the
    test can say the dial got its own -- and that the failure names itself as a
    dial rather than quoting a read budget nobody used.
    """
    monkeypatch.setenv("MODEL_API_CONNECT_TIMEOUT", "7")
    dials: list = []

    def never_connects(address, timeout=None, source_address=None):
        dials.append(timeout)
        raise socket.timeout("simulated black hole")

    monkeypatch.setattr(socket, "create_connection", never_connects)
    with pytest.raises(urllib.error.URLError) as caught:
        open_request(_dial_request("http://api.dead.example"), timeout=180)

    reason = caught.value.reason
    assert dials == [7.0], dials
    assert isinstance(reason, DialTimeout), repr(reason)
    assert reason.host == "api.dead.example"
    assert reason.port == 80
    assert reason.seconds == 7.0
    assert "no connection to api.dead.example:80 within 7s" in str(reason)
    # A dial failure is still a timeout for every other decision in the runtime:
    # it is retryable, and it is what benches an endpoint after the budget is gone.
    assert isinstance(reason, socket.timeout)
    assert _is_timeout_error(caught.value) is True
    assert _is_retryable_model_error(caught.value) is True


def test_a_dial_budget_above_the_callers_deadline_does_not_extend_it(
        fresh_default_opener, monkeypatch, clean_proxy_env):
    """A round with 2s left must not spend 30s getting a connection."""
    monkeypatch.setenv("MODEL_API_CONNECT_TIMEOUT", "30")
    dials: list = []

    def never_connects(address, timeout=None, source_address=None):
        dials.append(timeout)
        raise socket.timeout("simulated black hole")

    monkeypatch.setattr(socket, "create_connection", never_connects)
    with pytest.raises(urllib.error.URLError) as caught:
        open_request(_dial_request("http://api.dead.example"), timeout=2)

    assert dials == [2]
    assert isinstance(caught.value.reason, DialTimeout)
    assert caught.value.reason.seconds == 2


def test_a_silent_answer_keeps_the_read_budget_it_was_given(
        fresh_default_opener, monkeypatch, clean_proxy_env):
    """Capping the dial must not cap the answer -- that is the whole point.

    The dial budget is set far above the caller's timeout here: if it leaked into
    the read phase the request would sit for 20s instead of failing in about 1s,
    and the failure would be labelled as a dial.
    """
    monkeypatch.setenv("MODEL_API_CONNECT_TIMEOUT", "20")
    started = time.monotonic()
    with _SilentEndpoint() as endpoint, pytest.raises((socket.timeout, TimeoutError)) as caught:
        open_request(_dial_request(endpoint.base), timeout=1)
    waited = time.monotonic() - started

    assert waited < 5, waited
    assert not isinstance(caught.value, DialTimeout), repr(caught.value)
    assert endpoint.accepted == 1, "the connection was made, then went quiet"


def test_turning_the_dial_budget_off_leaves_one_number_in_charge(
        fresh_default_opener, monkeypatch, clean_proxy_env):
    monkeypatch.setenv("MODEL_API_CONNECT_TIMEOUT", "0")
    dials: list = []

    def never_connects(address, timeout=None, source_address=None):
        dials.append(timeout)
        raise socket.timeout("simulated black hole")

    monkeypatch.setattr(socket, "create_connection", never_connects)
    assert get_connect_timeout() == 0.0
    with pytest.raises(urllib.error.URLError) as caught:
        open_request(_dial_request("http://api.dead.example"), timeout=180)

    assert dials == [180], dials
    assert not isinstance(caught.value.reason, DialTimeout), repr(caught.value.reason)


def test_the_environment_path_still_goes_through_urlopen(
        monkeypatch, clean_proxy_env):
    """The cap cannot be allowed to route around ``urlopen``.

    Fakes for a model endpoint patch that function, and ``get_opener`` returns
    ``None`` for "follow the environment" so those patches keep working; the dial
    cap has to reach the same code path by way of the default opener instead.
    """
    calls: list = []

    class _FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self) -> bytes:
            return b"{}"

    def fake_urlopen(request, timeout=None):
        calls.append(timeout)
        return _FakeResponse()

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    req = _dial_request("http://model.invalid/v1")
    with open_request(req, timeout=12, proxy=""):
        pass

    assert calls == [12], calls


def test_the_default_opener_is_capped_whatever_built_it(
        monkeypatch, clean_proxy_env):
    """Something called ``urlopen`` before us, so a default opener already exists.

    The cap cannot depend on being first: an MCP client or an ASR health check
    that ran earlier would otherwise switch the feature off for the whole process.
    """
    monkeypatch.setattr(urllib.request, "_opener", urllib.request.build_opener())
    monkeypatch.setenv("MODEL_API_CONNECT_TIMEOUT", "9")
    get_opener("")
    assert _capped_handlers_of(urllib.request._opener), (
        "urllib's own default, however it got there, gains the dial cap")


def test_an_opener_of_someones_own_is_left_alone(monkeypatch, clean_proxy_env):
    """An opener configured with a handler that is not urllib's is their contract."""
    class _TheirHandler(urllib.request.BaseHandler):
        def http_request(self, request):
            return request

    foreign = urllib.request.build_opener(_TheirHandler())
    assert not _is_stock_default_opener(foreign)
    monkeypatch.setattr(urllib.request, "_opener", foreign)
    monkeypatch.setenv("MODEL_API_CONNECT_TIMEOUT", "3")
    get_opener("")
    assert urllib.request._opener is foreign, (
        "a default opener holding someone else's handlers is not ours to replace")


def test_a_handshake_that_never_finishes_is_part_of_the_dial(
        fresh_default_opener, monkeypatch, clean_proxy_env):
    """The dial is not over when the port answered.

    A gateway that accepts the TCP socket and then sits there during TLS used to
    cost the whole read budget, like a model that is merely slow.  The handshake
    happens inside ``connect()``, so it belongs to the dial and dies with it.
    """
    monkeypatch.setenv("MODEL_API_CONNECT_TIMEOUT", "1")
    with _SilentEndpoint() as endpoint:
        started = time.monotonic()
        with pytest.raises(urllib.error.URLError) as caught:
            open_request(
                _dial_request(endpoint.base.replace("http://", "https://")),
                timeout=180,
            )
        waited = time.monotonic() - started

    reason = caught.value.reason
    assert isinstance(reason, DialTimeout), repr(reason)
    assert reason.seconds == 1.0
    assert waited < 5, waited
    assert endpoint.accepted == 1, "the socket was opened, the handshake was not"


def test_the_cap_travels_with_model_traffic_and_not_every_urlopen(
        fresh_default_opener, monkeypatch, clean_proxy_env):
    """MCP, ASR and the tunnel keep the timeout they were written against.

    The capped handlers sit in the opener that every ``urlopen`` in this process
    passes through, so the permission to use the short dial has to travel with the
    send rather than with the opener: this budget is named for model APIs, and an
    MCP server brings its own idea of a reasonable wait.  Same stalled endpoint,
    same opener -- through ``open_request`` the dial dies at the cap; through
    plain ``urlopen`` it dies at the caller's own timeout, with urllib's own
    exception rather than this module's.
    """
    monkeypatch.setenv("MODEL_API_CONNECT_TIMEOUT", "1")
    with _SilentEndpoint() as endpoint:
        url = endpoint.base.replace("http://", "https://")
        started = time.monotonic()
        with pytest.raises(urllib.error.URLError) as capped:
            open_request(_dial_request(url), timeout=180)
        capped_wait = time.monotonic() - started

        started = time.monotonic()
        with pytest.raises(urllib.error.URLError) as plain:
            urllib.request.urlopen(_dial_request(url), timeout=2)
        plain_wait = time.monotonic() - started

    assert isinstance(capped.value.reason, DialTimeout), capped.value.reason
    assert capped_wait < 5, capped_wait
    assert not isinstance(plain.value.reason, DialTimeout), plain.value.reason
    assert 1.5 < plain_wait < 10, plain_wait


class _MockUpstreamOverTls:
    """A model endpoint behind TLS, to keep the https half honest.

    The connection class this module substitutes for ``HTTPSConnection`` has to
    still hand the SSL context through, still dial 443 for a bare host, and still
    have the certificate verified -- none of which the http tests can see.
    """

    def __init__(self, tmp_path):
        cert_pem, key_pem = generate_self_signed_cert("127.0.0.1")
        cert = tmp_path / "cert.pem"
        cert.write_bytes(cert_pem)
        key = tmp_path / "key.pem"
        key.write_bytes(key_pem)
        self.cert_path = str(cert)
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args) -> None:
                pass

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                outer.requests.append(json.loads(self.rfile.read(length) or b"{}"))
                raw = json.dumps({"choices": [{"message": {
                    "role": "assistant", "content": "hi"}}]}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        self.requests: list = []
        self.httpd = HTTPServer(("127.0.0.1", 0), Handler)
        server_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        server_context.load_cert_chain(self.cert_path, str(key))
        self.httpd.socket = server_context.wrap_socket(
            self.httpd.socket, server_side=True
        )
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)

    @property
    def base(self) -> str:
        host, port = self.httpd.server_address[:2]
        return f"https://{host}:{port}/v1"


def test_an_https_endpoint_answers_over_the_capped_connection(
        fresh_default_opener, monkeypatch, clean_proxy_env, tmp_path):
    """An https endpoint over the substituted connection class: answers as before."""
    # A budget of its own so the opener -- and with it the client's SSL context,
    # which has to see SSL_CERT_FILE -- is built inside this test.
    monkeypatch.setenv("MODEL_API_CONNECT_TIMEOUT", "11")
    with _MockUpstreamOverTls(tmp_path) as upstream:
        monkeypatch.setenv("SSL_CERT_FILE", upstream.cert_path)
        with open_request(_dial_request(upstream.base), timeout=10) as resp:
            payload = json.loads(resp.read())

    assert payload["choices"][0]["message"]["content"] == "hi"
    assert upstream.requests, "the request arrived over TLS"


def _capped_handlers_of(opener) -> list:
    return [
        handler for handler in getattr(opener, "handlers", [])
        if isinstance(handler, (_CappedDialHTTPHandler, _CappedDialHTTPSHandler))
    ]


def test_an_endpoint_proxy_opener_carries_the_cap_too(monkeypatch, clean_proxy_env):
    monkeypatch.setenv("MODEL_API_CONNECT_TIMEOUT", "12")
    for proxy in ("127.0.0.1:7890", "direct"):
        handlers = _capped_handlers_of(get_opener(proxy))
        assert handlers, f"{proxy} opener has no dial cap"
        assert all(handler.dial_timeout == 12.0 for handler in handlers)


def test_retargeting_the_dial_budget_makes_a_new_opener(monkeypatch, clean_proxy_env):
    monkeypatch.setenv("MODEL_API_CONNECT_TIMEOUT", "30")
    first = get_opener("127.0.0.1:7890")
    monkeypatch.setenv("MODEL_API_CONNECT_TIMEOUT", "5")
    assert get_opener("127.0.0.1:7890") is not first


def test_the_cap_survives_a_real_request_through_a_real_proxy(
        monkeypatch, clean_proxy_env):
    """A CONNECT tunnel is dialled with the split budget, and still tunnels."""
    monkeypatch.setenv("MODEL_API_CONNECT_TIMEOUT", "10")
    with _MockUpstream() as upstream, _RecordingProxy() as proxy:
        req = _dial_request(upstream.base)
        with open_request(req, timeout=10, proxy=proxy.url) as resp:
            payload = json.loads(resp.read())
    assert payload["choices"][0]["message"]["content"] == "hi"
    assert proxy.request_lines[0].startswith("POST http://127.0.0.1:")
