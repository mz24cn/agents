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
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest.mock import patch

import pytest

from runtime.models import ModelConfig
from runtime.proxy_transport import (
    describe_proxy,
    get_opener,
    normalize_proxy,
    open_request,
    proxy_mode,
)
from runtime.registry import ModelRegistry, ToolRegistry
from runtime.runtime import InferenceRequest, Runtime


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
