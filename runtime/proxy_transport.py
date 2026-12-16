"""Per-endpoint HTTP proxy selection for outbound model requests.

Why this exists next to ``protocols.py`` rather than inside it: a protocol
adapter decides *what* bytes go to an endpoint, and this module decides *how*
they get there.  Nothing else in the request path touches the transport, so the
two concerns never have to meet.

``ModelConfig.proxy`` is the operator-facing setting.  Three kinds of value are
meaningful:

    ""                     follow the process environment -- ``HTTP_PROXY`` /
                           ``HTTPS_PROXY`` / ``NO_PROXY`` as usual, which is
                           what a machine that proxies everything wants.
    "http://host:port"     dial this endpoint through that proxy, whatever the
                           environment says.  ``https://`` proxies (the proxy
                           itself speaks TLS) and a bare ``host:port`` (http
                           assumed) are accepted too.
    "direct"               ignore the environment proxies for this endpoint.
                           ``none`` / ``off`` / ``no`` are aliases.  This is the
                           setting a LAN-only Ollama needs on a machine whose
                           shell exports a corporate proxy.

A ``socks*://`` value is understood by ``curl`` but not by ``urllib`` (which has
no SOCKS client in the standard library).  Such a value is reported once on the
log and then ignored -- falling back to the environment is the least surprising
answer for a setting nobody can honour.

Tunnelling: for an ``https://`` target through an ``http://`` proxy, urllib
issues ``CONNECT`` and the TLS handshake ends at the api_base host, so the proxy
never sees the request body or the key in the headers.  Certificate verification
stays on -- this module deliberately has no "insecure" switch, because a proxy
is not a reason to trust a bad certificate.

Timeouts are the other half of this module.  ``urlopen(timeout=...)`` hands one
number to the socket, and that number then governs the dial (TCP, TLS, any
proxy CONNECT) *and* every read -- so a link that is down and a model that is
still computing surface as the same exception after the same wait.
``MODEL_API_CONNECT_TIMEOUT`` separates them for the sends this module makes:
the dial gets a short budget of its own, and a dial that expires is reported as
a :class:`DialTimeout`, because nothing was sent and nothing can be running on
the other end.  Other urllib users in this process (MCP, ASR, the tunnel) keep
the single-budget behaviour they were written against.

"""

from __future__ import annotations

import contextlib
import http.client
import logging
import os
import socket
import threading
import urllib.request

_logger = logging.getLogger(__name__)

#: Environment variable naming the dial budget, in seconds.  ``0`` (or a
#  negative value) puts the dial back under the caller's single timeout.
CONNECT_TIMEOUT_ENV = "MODEL_API_CONNECT_TIMEOUT"

#: Dial budget used when the environment says nothing.  Deliberately generous
#  for a healthy endpoint -- a TCP+TLS round trip is milliseconds even across
#  continents -- and short enough that a dead endpoint stops costing the whole
#  read budget, send after send.
DEFAULT_CONNECT_TIMEOUT = 30.0

#: ``ModelConfig.proxy`` values that mean "do not use a proxy at all".
DIRECT_VALUES = frozenset({"direct", "none", "off", "no", "noproxy"})

#: Schemes urllib can dial.  Anything else (socks4/socks5) is reported and
#  ignored -- see the module docstring.
SUPPORTED_SCHEMES = frozenset({"http", "https"})

#: Assumed by a bare ``host:port`` setting, the shape people type into a form.
DEFAULT_SCHEME = "http"

# One opener per distinct proxy value, cached for the life of the process:
# building an OpenerDirector is cheap but not free, and a model list holds a
# handful of proxy strings at most.
_openers: dict = {}
_openers_lock = threading.Lock()

# Values whose unsupported scheme has already been logged: an endpoint that
# cannot be dialled this way fails every round, and the advice does not change.
_unsupported_warned: set = set()

# The dial cap installed into urllib's process-wide default opener, and which
# cap that was: see ``_cap_the_default_opener``.
_default_opener: object = None
_default_opener_dial: float = -1.0
_default_opener_lock = threading.Lock()


#: Whether the socket this thread is dialling belongs to a model-API send.
#: ``build_opener`` hands the capped handlers to every ``urlopen`` in the process,
#: including MCP servers, ASR and the tunnel -- callers that brought their own
#: budgets and their own idea of what a timeout means.  The budget is named for
#: model APIs, so only a send made through ``open_request`` below gets it; the
#: rest keep urllib's single-timeout behaviour untouched.
_dial_scope = threading.local()


@contextlib.contextmanager
def _model_dial_send():
    """Mark this thread's outbound sends as model traffic."""
    previous = getattr(_dial_scope, "on", False)
    _dial_scope.on = True
    try:
        yield
    finally:
        _dial_scope.on = previous


class DialTimeout(socket.timeout):
    """A dial that never completed: ``MODEL_API_CONNECT_TIMEOUT`` expired.

    It subclasses ``socket.timeout`` so every existing "is this a timeout?"
    answer stays the same, and it carries the phase that expired so the caller
    can name what actually happened instead of quoting the read budget.  The
    difference matters for judgement: on a dial nothing was sent, so nothing can
    be running -- and nothing can have been billed -- on the other end.
    """

    def __init__(self, host, port, seconds):
        self.host = host
        self.port = port
        self.seconds = seconds
        # One sentence, phrased here because this is the only place that knows
        # which phase expired and what it was allowed to cost.
        super().__init__(
            "no connection to %s:%s within %gs" % (host, port, seconds)
        )


class _CappedDialHTTPConnection(http.client.HTTPConnection):
    """A connection whose dial budget is shorter than its read budget.

    urllib gives the socket one timeout, which is why a black hole costs exactly
    as much as a slow answer.  Here the short budget is in place for
    ``connect()`` -- TCP connect, TLS handshake and any proxy CONNECT all happen
    inside it -- and the caller's full budget is put back the moment a connection
    exists, so a patient answer is still a patient answer.

    Only a send marked as model traffic gets that cap (see ``_dial_scope``); for
    anything else this class dials with the caller's own timeout, which is what
    urllib would have done.
    """

    #: Installed by the handler that built the connection.  ``None`` means no
    #  cap, which is urllib's own behaviour.
    dial_timeout = None

    def connect(self):
        read_timeout = _seconds_or_none(self.timeout)
        dial_timeout = self.dial_timeout
        if not dial_timeout or not getattr(_dial_scope, "on", False):
            # No cap in force: urllib's one-number behaviour, unchanged.
            super().connect()
            return
        # The number the caller meant for the answer is what http.client would
        # have put on the socket here; swapping it for the dial budget is the
        # whole point, and the answer's budget is put back below.
        self.timeout = dial_timeout
        try:
            super().connect()
        except (socket.timeout, TimeoutError) as exc:
            # A connection is opened on the first send, so this expires inside
            # the request and reaches the caller wrapped in URLError exactly as
            # a refused port or an unresolvable host does.
            raise DialTimeout(
                self.host, self.port or self.default_port, dial_timeout
            ) from exc
        finally:
            self.timeout = read_timeout
        if self.sock is not None:
            # Back to what the caller asked for.  ``None`` here means "whatever
            # the process default is", not "wait forever".
            self.sock.settimeout(
                read_timeout if read_timeout is not None
                else socket.getdefaulttimeout()
            )


class _CappedDialHTTPSConnection(_CappedDialHTTPConnection,
                                 http.client.HTTPSConnection):
    """The same split, counting the TLS handshake as part of the dial."""

    # Spelled out rather than inherited: the class above derives from
    # ``HTTPConnection``, and a port-less https URL has to dial 443.
    default_port = http.client.HTTPSConnection.default_port


def _seconds_or_none(value):
    """A timeout as a number, or ``None`` for urllib's global-default marker.

    ``urlopen`` without a timeout hands the connection a sentinel rather than a
    number, and that sentinel cannot be compared with a budget or handed to
    ``socket.settimeout``.
    """
    return value if isinstance(value, (int, float)) else None


def _capped_dial_connection_class(connection_class, dial_timeout):
    """What ``do_open`` should instantiate: a connection plus its dial cap.

    ``AbstractHTTPHandler.do_open`` builds the connection itself and passes the
    caller's timeout to it, so the cap rides along with the factory instead of
    with the constructor signature.
    """

    def build(host, **kwargs):
        connection = connection_class(host, **kwargs)
        dial = dial_timeout
        read = _seconds_or_none(kwargs.get("timeout"))
        if dial and read is not None and read < dial:
            # A caller with an overall deadline shorter than the dial budget
            # stays authoritative: nothing may spend 30s dialling a round that
            # has 5s left to live.
            dial = read
        connection.dial_timeout = dial
        return connection

    return build


class _CappedDialHTTPHandler(urllib.request.HTTPHandler):
    """``HTTPHandler`` for endpoints that have a dial budget of their own."""

    dial_timeout = None

    def http_open(self, req):
        return self.do_open(
            _capped_dial_connection_class(_CappedDialHTTPConnection,
                                          self.dial_timeout),
            req,
        )


class _CappedDialHTTPSHandler(urllib.request.HTTPSHandler):
    """``HTTPSHandler`` for endpoints that have a dial budget of their own."""

    dial_timeout = None

    def https_open(self, req):
        return self.do_open(
            _capped_dial_connection_class(_CappedDialHTTPSConnection,
                                          self.dial_timeout),
            req,
            context=self._context,
        )


def get_connect_timeout() -> float:
    """Seconds an endpoint may take to answer a dial; 0 leaves it uncapped."""
    raw = os.environ.get(CONNECT_TIMEOUT_ENV)
    if raw is None or not str(raw).strip():
        return DEFAULT_CONNECT_TIMEOUT
    try:
        value = float(raw)
    except (TypeError, ValueError):
        _logger.warning(
            "%s=%r is not a number; dialling with %ss instead",
            CONNECT_TIMEOUT_ENV, raw, DEFAULT_CONNECT_TIMEOUT,
        )
        return DEFAULT_CONNECT_TIMEOUT
    return value if value > 0 else 0.0


def _dial_capped_handlers(dial_timeout) -> list:
    """The two transport handlers that stand in for urllib's stock ones.

    ``build_opener`` omits the stock ``HTTPHandler``/``HTTPSHandler`` when a
    subclass of one is passed to it -- the supported way to change *how* a
    connection is made without rebuilding the chain, so ``ProxyHandler`` keeps
    its place and a ``CONNECT`` tunnel is still asked for first.
    """
    http_handler = _CappedDialHTTPHandler()
    http_handler.dial_timeout = dial_timeout
    https_handler = _CappedDialHTTPSHandler()
    https_handler.dial_timeout = dial_timeout
    return [http_handler, https_handler]


#: What ``build_opener()`` installs when asked for nothing, read from urllib
#  itself rather than spelled out: an opener holding exactly these handlers is
#  urllib's own default, whoever built it, so capping it changes nothing but the
#  dial budget.  An opener with anything else in it belongs to whoever installed
#  it, and is left alone.
_stock_handler_names = None


def _is_stock_default_opener(opener) -> bool:
    """Whether this opener holds nothing but urllib's own handlers."""
    global _stock_handler_names
    handlers = list(getattr(opener, "handlers", []))
    if not handlers:
        return False
    if _stock_handler_names is None:
        _stock_handler_names = frozenset(
            type(handler).__name__
            for handler in urllib.request.build_opener().handlers
        )
    return all(type(handler).__name__ in _stock_handler_names for handler in handlers)


def _carries_dial_cap(opener) -> bool:
    """Whether this opener's transport handlers are the ones this module builds.

    Ownership is judged by what is in the chain rather than by remembering one
    object: an earlier capped opener is still ours to replace when the budget
    changes, while an opener somebody else configured is not.
    """
    return any(
        isinstance(handler, (_CappedDialHTTPHandler, _CappedDialHTTPSHandler))
        for handler in getattr(opener, "handlers", [])
    )


def _cap_the_default_opener(dial_timeout) -> None:
    """Give the opener ``urlopen`` uses the same dial cap as an explicit proxy.

    Environment-proxy sends go through ``urllib.request.urlopen`` and the
    process-wide default opener, which this module does not build -- and a model
    test double patches that very function, so routing around it would quietly
    unhook every one of them.  The cap therefore goes *into* the default opener.

    Which default opener that is cannot be assumed: anything in this process that
    calls ``urlopen`` once (an MCP server, an ASR health check) makes urllib build
    and keep one, so the cap has to be able to land on an opener that already
    exists.  urllib's own counts as ours to replace -- it holds nothing but its
    stock handlers -- while an opener someone configured with handlers of their own
    is left alone, and its sends keep urllib's single-timeout behaviour.  Turning
    the budget off hands our opener back, so ``urlopen`` rebuilds urllib's own.
    """
    global _default_opener, _default_opener_dial
    if (getattr(urllib.request, "_opener", None) is _default_opener
            and _default_opener_dial == dial_timeout):
        return                          # already exactly this budget
    with _default_opener_lock:
        existing = getattr(urllib.request, "_opener", None)
        ours = (
            existing is None
            or _carries_dial_cap(existing)
            or _is_stock_default_opener(existing)
        )
        if not dial_timeout:
            if ours or existing is _default_opener:
                urllib.request.install_opener(None)
            _default_opener = None
            _default_opener_dial = dial_timeout
            return
        if not ours:
            return                      # a foreign owner; not ours to replace
        opener = urllib.request.build_opener(*_dial_capped_handlers(dial_timeout))
        urllib.request.install_opener(opener)
        _default_opener = opener
        _default_opener_dial = dial_timeout


def normalize_proxy(proxy) -> str:
    """Return the canonical form of a ``ModelConfig.proxy`` value.

    ``None``/blank → ``""`` (follow the environment), a bare ``host:port`` gains
    the ``http://`` scheme, and the "no proxy at all" spellings collapse onto the
    single token ``direct``.
    """
    raw = str(proxy or "").strip()
    if not raw:
        return ""
    if raw.lower() in DIRECT_VALUES:
        return "direct"
    if "://" not in raw:
        return "%s://%s" % (DEFAULT_SCHEME, raw)
    scheme, _, rest = raw.partition("://")
    if not rest.strip():
        # "http://" alone names no host; treat it as unset rather than as a
        # proxy that would fail every request.
        return ""
    return "%s://%s" % (scheme.strip().lower(), rest.strip())


def proxy_mode(proxy) -> str:
    """One of ``"env"`` / ``"direct"`` / ``"proxy"`` / ``"unsupported"``."""
    normalized = normalize_proxy(proxy)
    if not normalized:
        return "env"
    if normalized == "direct":
        return "direct"
    if normalized.split("://", 1)[0] not in SUPPORTED_SCHEMES:
        return "unsupported"
    return "proxy"


def describe_proxy(proxy) -> str:
    """Human-readable transport note for logs and error messages."""
    mode = proxy_mode(proxy)
    if mode == "env":
        return "environment proxies"
    if mode == "direct":
        return "direct connection (proxy settings ignored)"
    if mode == "unsupported":
        normalized = normalize_proxy(proxy)
        return "%s (scheme urllib cannot dial, ignored)" % normalized
    return normalize_proxy(proxy)


def get_opener(proxy):
    """An ``urllib.request.OpenerDirector`` for *proxy*, or ``None``.

    ``None`` means "follow the environment": the caller then uses
    ``urllib.request.urlopen``, keeping the process-wide default opener -- and
    with it every test double and installed handler that already relies on it.
    The dial cap still applies there, because it is installed into that opener
    rather than routed around it; see ``_cap_the_default_opener``.
    """
    dial_timeout = get_connect_timeout()
    mode = proxy_mode(proxy)
    if mode == "env":
        # Ask even when the budget is off: switching it off has to hand urllib's
        # own opener back, not leave a capped one installed from before.
        _cap_the_default_opener(dial_timeout)
        return None
    if mode == "unsupported":
        _warn_unsupported(proxy)
        _cap_the_default_opener(dial_timeout)
        return None
    normalized = normalize_proxy(proxy)
    # The dial cap is part of the key: an endpoint moved to a slower region, or
    # an operator retuning the budget, takes effect on the next send.
    key = "%s@%s" % (normalized, dial_timeout)
    with _openers_lock:
        opener = _openers.get(key)
        if opener is None:
            # ``direct`` installs an empty proxy map, which also suppresses the
            # environment variables; a real proxy is registered for both client
            # schemes so an http and an https endpoint share one setting.
            proxies = {} if normalized == "direct" else {
                "http": normalized,
                "https": normalized,
            }
            handlers = [urllib.request.ProxyHandler(proxies)]
            if dial_timeout:
                handlers.extend(_dial_capped_handlers(dial_timeout))
            opener = urllib.request.build_opener(*handlers)
            _openers[key] = opener
    return opener


def open_request(request, timeout=None, proxy=None):
    """``urllib.request.urlopen`` that honours a per-endpoint *proxy*.

    *timeout* is the **read** budget -- how long to wait for an answer once the
    endpoint is connected.  Getting there is capped separately by
    ``MODEL_API_CONNECT_TIMEOUT``, so an endpoint whose address is dead costs
    that shorter number instead of the whole read budget, send after send, and
    fails with a :class:`DialTimeout` that says which phase expired.

    The caller closes the returned response (``with``), exactly as it would
    around ``urlopen``.
    """
    opener = get_opener(proxy)
    # The dial cap lives in handlers that every urlopen in this process passes
    # through, so the send is marked as model traffic here -- the one place that
    # knows it.  MCP, ASR and the tunnel keep their own single-budget timeouts.
    with _model_dial_send():
        if opener is None:
            return urllib.request.urlopen(request, timeout=timeout)
        return opener.open(request, timeout=timeout)


def _warn_unsupported(proxy) -> None:
    """Say once per value that a SOCKS proxy cannot be honoured here."""
    normalized = normalize_proxy(proxy)
    if normalized in _unsupported_warned:
        return
    _unsupported_warned.add(normalized)
    _logger.warning(
        "model proxy %r uses a scheme urllib cannot dial (SOCKS is not in the "
        "standard library); falling back to the process environment. Set the "
        "endpoint's proxy to an http:// or https:// URL, or to 'direct'.",
        proxy,
    )
