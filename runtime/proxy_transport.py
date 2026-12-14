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
"""

from __future__ import annotations

import logging
import threading
import urllib.request

_logger = logging.getLogger(__name__)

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
    """
    mode = proxy_mode(proxy)
    if mode == "env":
        return None
    if mode == "unsupported":
        _warn_unsupported(proxy)
        return None
    normalized = normalize_proxy(proxy)
    with _openers_lock:
        opener = _openers.get(normalized)
        if opener is None:
            # ``direct`` installs an empty proxy map, which also suppresses the
            # environment variables; a real proxy is registered for both client
            # schemes so an http and an https endpoint share one setting.
            proxies = {} if normalized == "direct" else {
                "http": normalized,
                "https": normalized,
            }
            opener = urllib.request.build_opener(
                urllib.request.ProxyHandler(proxies)
            )
            _openers[normalized] = opener
    return opener


def open_request(request, timeout=None, proxy=None):
    """``urllib.request.urlopen`` that honours a per-endpoint *proxy*.

    The caller closes the returned response (``with``), exactly as it would
    around ``urlopen``.
    """
    opener = get_opener(proxy)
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
