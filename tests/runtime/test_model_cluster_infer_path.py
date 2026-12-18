"""The model choice, end to end: which endpoint a request actually reached.

Selection happens deep inside the runtime -- it is the only place that knows which
pool member won -- and taking the model is the whole of the accounting: the winner
is stamped as used, a failure a resend cannot change stamps the bench.  Nothing is
reserved for the duration of an inference, so no caller has to hand anything back
and no path can leave a model looking busy.  These tests drive the real HTTP path
against a scripted model endpoint and pin that loop, including both halves of
what a pool of endpoints is for: the round whose endpoint could not answer it, and
the next request that steers away from it:

  * the endpoint that ran a request is the one stamped as used, and nothing else
    in the pool is;
  * an endpoint that answers with a reason a resend cannot change is benched, and
    the next request lands on a pool sibling -- without the caller changing
    anything, because it asked for a label, not a model;
  * an endpoint that fails with something a resend might fix (502) is not benched:
    a transient failure must not take a healthy model out of rotation;
  * and a model round that its endpoint left without an answer is replayed on a
    sibling inside the same request -- each member asked at most once per round,
    whether the round died at its connection, came back with no output at all, had
    its stream cut short, or timed out on every send without accepting a token; a
    round that was simply answered is never replayed, and neither is one that
    timed out after it started producing text (that one benches its endpoint and
    ends there);
  * a refusal is cheap and silence is not, so a round whose members refused keeps
    moving until the pool itself is asked, while a round whose members went quiet
    counts moves against ``MODEL_CLUSTER_FAILOVER`` -- and if it stops with
    members still standing, the error says who was left and why.
"""

import io
import json
import os
import socket
import urllib.error
import urllib.request
from unittest.mock import MagicMock, patch

import pytest

from runtime.models import InferenceRequest, Message, ModelConfig
from runtime.proxy_transport import DialTimeout
from runtime.registry import ModelRegistry, ToolRegistry
from runtime.runtime import Runtime
from runtime.server import RuntimeHTTPServer

# Scripted-model server harness, shared with the persistence tests.
from tests.runtime.test_incremental_persist_and_continue import (
    _make_resp,
    _openai_sse_text,
    _post_stream,
)


@pytest.fixture()
def pool_server(tmp_path, monkeypatch):
    """Real HTTP server whose label pool holds two scripted endpoints.

    ``MODEL_API_MAX_RETRIES=0`` keeps one send per model round, and
    ``MODEL_CLUSTER_USE_COOLDOWN=0`` keeps the use stamps out of the way: these
    tests are about which endpoint a request lands on and what a failure costs it,
    so the pool is ranked by nothing but the bench here.
    """
    monkeypatch.setenv("MODEL_API_MAX_RETRIES", "0")
    monkeypatch.setenv("MODEL_API_RETRY_DELAY", "0")
    monkeypatch.setenv("MODEL_CLUSTER_USE_COOLDOWN", "0")
    monkeypatch.setenv("MODEL_CLUSTER_COOLDOWN", "3600")

    model_reg = ModelRegistry()
    for model_id in ("pool-a", "pool-b"):
        model_reg.register(ModelConfig(
            model_id=model_id,
            api_base="http://localhost:9999",
            model_name=model_id,
            api_protocol="openai",
            labels=["pool"],
        ))
    runtime = Runtime(model_registry=model_reg, tool_registry=ToolRegistry())

    with patch.dict(os.environ, {"AGENTS_RUNTIME_DIR": str(tmp_path)}), \
         patch("runtime.server._MODELS_PATH", str(tmp_path / "models.json")), \
         patch("runtime.server._TOOLS_PATH", str(tmp_path / "tools.json")), \
         patch("runtime.server._PROMPT_TEMPLATES_PATH", str(tmp_path / "prompt_templates.json")), \
         patch("runtime.server._DATA_DIR", str(tmp_path)):
        srv = RuntimeHTTPServer(runtime, chats_dir=str(tmp_path / "chat_data"))
        srv.start_background(host="127.0.0.1", port=0)
        yield srv
        srv.stop()


def _registry(server) -> ModelRegistry:
    return server._runtime._model_registry


def _body_of(request) -> dict:
    return json.loads(request.data.decode("utf-8"))


def _session_id_of(body: str) -> str:
    """The session id the stream's init frame created (session ids are
    second-precision, so a second request has to join the first one's)."""
    return json.loads(
        next(line.removeprefix("data: ") for line in body.splitlines()
             if line.startswith("data: {") and '"type": "init"' in line)
    )["session_id"]


def test_the_endpoint_that_ran_the_request_is_the_one_stamped(pool_server):
    """Stamped before the endpoint is contacted; its sibling stays untouched."""
    srv = pool_server
    registry = _registry(srv)
    seen: list = []

    def model_urlopen(request, **kwargs):
        seen.append({
            "model": _body_of(request)["model"],
            "used": {
                mid: registry.get(mid).last_used_at > 0
                for mid in ("pool-a", "pool-b")
            },
        })
        return _make_resp(_openai_sse_text("Answer."))

    status, body = _post_stream(srv, {
        "session_id": "new",
        "model_id": "pool",
        "messages": [{"role": "user", "content": "hello"}],
    }, model_urlopen)

    assert status == 200
    assert "Answer." in body
    # Both pool members were eligible; the first of them (tie -> model_id order)
    # ran it, and it is the only one the registry now counts as recently used.
    assert len(seen) == 1
    assert seen[0]["model"] == "pool-a"
    assert seen[0]["used"] == {"pool-a": True, "pool-b": False}
    # The request is over and nothing else was recorded: an inference that ended
    # leaves no occupancy behind, only the record that this endpoint ran it.
    stats = registry.cluster_stats(registry.get("pool-a"))
    assert stats["last_used_at"] is not None
    assert stats["last_failure_at"] is None
    assert stats["cooling"] is False
    assert registry.get("pool-b").last_used_at == 0.0


def test_non_retryable_failure_benches_and_the_next_request_fails_over(
    pool_server,
):
    """A benched endpoint also steers the *next* request, not only the round that
    was replayed on a sibling: the caller keeps asking for the same label."""
    srv = pool_server
    registry = _registry(srv)
    used: list = []

    def sometimes_broken_urlopen(request, **kwargs):
        used.append(_body_of(request)["model"])
        if len(used) == 1:
            raise urllib.error.HTTPError(
                url=request.full_url, code=401, msg="Unauthorized", hdrs={},
                fp=io.BytesIO(b'{"error":{"message":"Incorrect API key provided"}}'),
            )
        return _make_resp(_openai_sse_text("Recovered elsewhere."))

    _, body0 = _post_stream(srv, {
        "session_id": "new",
        "model_id": "pool",
        "messages": [{"role": "user", "content": "hello"}],
    }, sometimes_broken_urlopen)

    benched = registry.cluster_stats(registry.get("pool-a"))
    assert benched["cooling"] is True
    assert benched["last_failure_at"] is not None

    status, body = _post_stream(srv, {
        "session_id": _session_id_of(body0),
        "model_id": "pool",
        "messages": [{"role": "user", "content": "again"}],
    }, sometimes_broken_urlopen)

    assert "Recovered elsewhere." in body
    # The first request's round moved to pool-b by itself (see the failover tests
    # below); the second request lands there too, because pool-a is benched.
    # With the use window off, the bench is the only reason it stayed there.
    assert used == ["pool-a", "pool-b", "pool-b"]
    assert registry.cluster_stats(registry.get("pool-a"))["cooling"] is True
    assert registry.cluster_stats(registry.get("pool-b"))["cooling"] is False


def test_retryable_failure_keeps_every_endpoint_in_rotation(pool_server):
    """A 502 is transient: benching on it would take a healthy model out of use."""
    srv = pool_server
    registry = _registry(srv)
    used: list = []

    def failing_urlopen(request, **kwargs):
        used.append(_body_of(request)["model"])
        raise urllib.error.HTTPError(
            url=request.full_url, code=502, msg="Bad Gateway",
            hdrs={}, fp=io.BytesIO(b"error code: 502"),
        )

    _, body0 = _post_stream(srv, {
        "session_id": "new",
        "model_id": "pool",
        "messages": [{"role": "user", "content": "hello"}],
    }, failing_urlopen)
    _post_stream(srv, {
        "session_id": _session_id_of(body0),
        "model_id": "pool",
        "messages": [{"role": "user", "content": "hello again"}],
    }, failing_urlopen)

    for model_id in ("pool-a", "pool-b"):
        stats = registry.cluster_stats(registry.get(model_id))
        assert stats["cooling"] is False
        assert stats["last_failure_at"] is None
    # Nothing was benched, so the pool ranks as it always did: the second request
    # starts from pool-a again, even though each request's round was handed to
    # pool-b once its own retries ran out.  A transient failure costs a round, not
    # a place in the rotation.
    assert used == ["pool-a", "pool-b", "pool-a", "pool-b"]
    assert registry.cluster_stats(registry.get("pool-a"))["last_used_at"] is not None


# --------------------------------------------------------------------------
# The other entry point: a helper calling infer() directly.  There is no HTTP
# request, no session and no cleanup block around those calls -- right-click a
# label and the summary/memory text is produced exactly this way -- so infer()
# itself has to do the stamping its selection implies.  A helper that resolved a
# label down to one endpoint would sit outside the pool entirely: no failover, no
# spreading, no record of the traffic it caused.
# --------------------------------------------------------------------------


def _summary_runtime(monkeypatch) -> tuple[Runtime, ModelRegistry]:
    monkeypatch.setenv("MODEL_API_MAX_RETRIES", "0")
    monkeypatch.setenv("MODEL_API_RETRY_DELAY", "0")
    registry = ModelRegistry()
    registry.register(ModelConfig(
        model_id="summary-node",
        api_base="http://localhost:9999",
        model_name="summary",
        api_protocol="openai",
        labels=["summary"],
    ))
    return Runtime(model_registry=registry, tool_registry=ToolRegistry()), registry


def test_a_plain_infer_call_stamps_the_endpoint_it_used(monkeypatch):
    """No rollout, no cleanup block: the round itself is all there is."""
    runtime, registry = _summary_runtime(monkeypatch)
    seen: list = []

    def model_urlopen(request, **kwargs):
        seen.append(json.loads(request.data.decode("utf-8"))["model"])
        return _make_resp(json.dumps({
            "choices": [{"message": {"role": "assistant", "content": "概要"}}],
        }).encode("utf-8"))

    with patch("urllib.request.urlopen", side_effect=model_urlopen):
        result = runtime.infer(InferenceRequest(
            model_id="summary",
            messages=[Message(role="user", content="材料")],
            stream=False,
        ))

    assert result.success, result.error
    # The outbound call carries the endpoint name of the pool member that won;
    # the stamp landed on that member (model_id ``summary-node``).
    assert seen == ["summary"]
    stats = registry.cluster_stats(registry.get("summary-node"))
    assert stats["last_used_at"] is not None
    assert stats["last_failure_at"] is None
    assert stats["cooling"] is False


def test_a_failed_infer_call_does_not_bench_the_endpoint(monkeypatch):
    """A refused connection is not something the endpoint named as unfixable, so
    it must not be benched -- the next helper call goes to the same model."""
    runtime, registry = _summary_runtime(monkeypatch)

    def refusing_urlopen(request, **kwargs):
        raise urllib.error.URLError("connection refused")

    with patch("urllib.request.urlopen", side_effect=refusing_urlopen):
        result = runtime.infer(InferenceRequest(
            model_id="summary",
            messages=[Message(role="user", content="材料")],
            stream=False,
        ))

    assert not result.success
    stats = registry.cluster_stats(registry.get("summary-node"))
    assert stats["last_used_at"] is not None   # it was tried
    assert stats["last_failure_at"] is None    # and it costs the endpoint nothing
    assert stats["cooling"] is False


def test_summary_naming_asks_the_label_and_not_one_endpoint(monkeypatch):
    """``make_summary_llm`` must leave the label for the pool to resolve.

    Resolving SUMMARY_MODEL_ID to a single model_id in the helper would pin that
    endpoint: a summary model benched because it named a reason resending cannot
    fix would have nowhere to fail over to -- and the call would stop being
    visible to the pool's ranking at all.
    """
    from runtime.category_tree_builder import _CliSessionShim, make_summary_llm

    monkeypatch.setenv("MODEL_API_MAX_RETRIES", "0")
    monkeypatch.setenv("MODEL_CLUSTER_USE_COOLDOWN", "0")
    monkeypatch.setenv("MODEL_CLUSTER_COOLDOWN", "3600")
    monkeypatch.setenv("SUMMARY_MODEL_ID", "summary")
    registry = ModelRegistry()
    for model_id in ("summary-a", "summary-b"):
        registry.register(ModelConfig(
            model_id=model_id,
            api_base="http://localhost:9999",
            model_name=model_id,
            api_protocol="openai",
            labels=["summary"],
        ))
    runtime = Runtime(model_registry=registry, tool_registry=ToolRegistry())

    used: list = []

    def model_urlopen(request, **kwargs):
        used.append(json.loads(request.data.decode("utf-8"))["model"])
        if len(used) == 1:
            # A reason replaying the request cannot change: bad credentials.
            raise urllib.error.HTTPError(
                url=request.full_url, code=401, msg="Unauthorized",
                hdrs={}, fp=io.BytesIO(b'{"error": {"message": "Invalid API key"}}'),
            )
        return _make_resp(json.dumps({
            "choices": [{"message": {"role": "assistant", "content": "概要"}}],
        }).encode("utf-8"))

    llm = make_summary_llm(_CliSessionShim(runtime.infer, registry, ""))
    with patch("urllib.request.urlopen", side_effect=model_urlopen):
        # The first call never reached a healthy answer on summary-a, and it did
        # not have to: the round moved to the label's other member inside the
        # same call, which is what keeping the label unresolved buys a helper
        # that has no failover logic of its own.
        assert llm("材料") == "概要"
        assert llm("材料") == "概要"

    # The helper asks for the label instead of resolving it to one endpoint, so
    # the round can move and the benched member is skipped the next time round.
    assert used == ["summary-a", "summary-b", "summary-b"]
    assert registry.cluster_stats(registry.get("summary-a"))["cooling"] is True
    assert registry.cluster_stats(registry.get("summary-b"))["cooling"] is False


# --------------------------------------------------------------------------
# Inside one rollout: MODEL_CLUSTER_PER_ROUND (on by default) asks the pool
# again before every model round, so a tool loop is not one long appointment on
# a single endpoint.  The pre-loop pick still covers the first round -- asking
# again for the request that was just measured would stamp a second endpoint for
# nothing -- and every later round is measured on its own, which is the part the
# pre-loop pick could never do: a tool loop's prompt at round 20 is not the one
# that was small enough for everyone at round 1.
# --------------------------------------------------------------------------


@pytest.fixture()
def rollout_server(tmp_path, monkeypatch):
    """Three endpoints under one label plus an echo tool, so a rollout has
    somewhere to move to and a reason to run more than one model round.

    Unlike the pool fixture above, this one leaves the use window live (set long,
    so a stamp keeps its effect for the whole rollout): which member takes the
    next round *is* the thing under test.
    """
    from runtime.models import ToolConfig
    from runtime.registry import ToolRegistry

    monkeypatch.setenv("MODEL_API_MAX_RETRIES", "0")
    monkeypatch.setenv("MODEL_API_RETRY_DELAY", "0")
    monkeypatch.setenv("MODEL_CLUSTER_USE_COOLDOWN", "3600")
    monkeypatch.setenv("MODEL_CLUSTER_COOLDOWN", "3600")

    model_reg = ModelRegistry()
    for model_id in ("pool-a", "pool-b", "pool-c"):
        model_reg.register(ModelConfig(
            model_id=model_id,
            api_base="http://localhost:9999",
            model_name=model_id,
            api_protocol="openai",
            labels=["pool"],
        ))
    tool_reg = ToolRegistry()
    tool_reg.register(
        ToolConfig(
            tool_id="echo", tool_type="function", name="echo",
            description="echo tool", parameters={},
        ),
        callable_fn=lambda **kw: "echo result",
    )
    runtime = Runtime(model_registry=model_reg, tool_registry=tool_reg)

    with patch.dict(os.environ, {"AGENTS_RUNTIME_DIR": str(tmp_path)}), \
         patch("runtime.server._MODELS_PATH", str(tmp_path / "models.json")), \
         patch("runtime.server._TOOLS_PATH", str(tmp_path / "tools.json")), \
         patch("runtime.server._PROMPT_TEMPLATES_PATH", str(tmp_path / "prompt_templates.json")), \
         patch("runtime.server._DATA_DIR", str(tmp_path)):
        srv = RuntimeHTTPServer(runtime, chats_dir=str(tmp_path / "chat_data"))
        srv.start_background(host="127.0.0.1", port=0)
        # Title/summary helpers would add model rounds of their own to this
        # session and land on pool members, blurring which round reached which.
        srv._session_manager._infer_fn = MagicMock()
        yield srv
        srv.stop()


def _three_round_rollout(srv, used):
    """Two tool rounds then an answer: three model rounds, one rollout."""
    responses = [
        _openai_sse_text("", tool_calls=[("echo", "{}")]),
        _openai_sse_text("", tool_calls=[("echo", "{}")]),
        _openai_sse_text("Done."),
    ]
    send = iter(responses)

    def model_urlopen(request, **kwargs):
        used.append(_body_of(request)["model"])
        return _make_resp(next(send))

    status, body = _post_stream(srv, {
        "session_id": "new",
        "model_id": "pool",
        "tool_ids": ["echo"],
        "messages": [{"role": "user", "content": "use echo twice"}],
    }, model_urlopen)
    assert status == 200
    assert "Done." in body
    return used


def test_one_rollout_walks_across_its_pool_as_its_rounds_go(rollout_server):
    """Three rounds of one session's turn reach three endpoints of one label."""
    used: list = []
    _three_round_rollout(rollout_server, used)

    assert used == ["pool-a", "pool-b", "pool-c"]
    registry = _registry(rollout_server)
    for model_id in ("pool-a", "pool-b", "pool-c"):
        assert registry.get(model_id).last_used_at > 0


def test_per_round_switching_can_be_turned_off(rollout_server, monkeypatch):
    """``MODEL_CLUSTER_PER_ROUND=0`` gives the rollout back to one endpoint.

    The other side of the trade: a provider's prompt cache lives on the endpoint
    that built the prefix, so a rollout that never moves never pays for its own
    context again.  The use window keeps its stamps either way -- what stops is
    the re-asking, not the record.
    """
    monkeypatch.setenv("MODEL_CLUSTER_PER_ROUND", "0")
    used: list = []
    _three_round_rollout(rollout_server, used)

    assert used == ["pool-a", "pool-a", "pool-a"]


# --------------------------------------------------------------------------
# The reason a label names several endpoints in the first place: one member's
# bad day should not end the session.  A model round that its endpoint answered
# with something a resend cannot change -- or that refused the connection outright
# -- is replayed on a member this round has not asked yet, bounded per round by
# MODEL_CLUSTER_FAILOVER and by the pool itself.  Two properties keep that honest:
# a round asks each member at most once (the failed one is excluded outright, not
# merely benched, so MODEL_CLUSTER_COOLDOWN=0 cannot turn the replay into a loop),
# and a round that already reached the caller with content is never replayed.
# --------------------------------------------------------------------------


def test_a_fatal_answer_is_answered_by_a_sibling_in_the_same_round(pool_server):
    """The 429 whose body says "insufficient balance": one member is out of money.

    Replaying the request there changes nothing, and the reason says nothing about
    its sibling's account -- so the session continues on that sibling, and the
    caller (a person watching one answer arrive) never sees the difference beyond
    a few seconds.
    """
    srv = pool_server
    registry = _registry(srv)
    used: list = []

    def one_wallet_empty(request, **kwargs):
        used.append(_body_of(request)["model"])
        if len(used) == 1:
            raise urllib.error.HTTPError(
                url=request.full_url, code=429, msg="Too Many Requests", hdrs={},
                fp=io.BytesIO(b'{"error":{"message":"insufficient balance",'
                              b'"request_id":"47dadfdb"}}'),
            )
        return _make_resp(_openai_sse_text("Answered by the solvent one."))

    status, body = _post_stream(srv, {
        "session_id": "new",
        "model_id": "pool",
        "messages": [{"role": "user", "content": "hello"}],
    }, one_wallet_empty)

    assert status == 200
    assert "Answered by the solvent one." in body
    # No error frame reached the caller: the round was replayed, not reported.
    assert "Error:" not in body
    assert used == ["pool-a", "pool-b"]
    # The failed member is benched for future requests as well as excluded for
    # this round -- otherwise the next request would walk straight back into it.
    assert registry.cluster_stats(registry.get("pool-a"))["cooling"] is True
    assert registry.cluster_stats(registry.get("pool-b"))["cooling"] is False


def test_a_round_asks_each_member_once_and_then_reports(pool_server):
    """Asked everyone, nobody answered: the round ends with the last error.

    The bound is the pool itself.  Without the outright exclusion, a pool of
    members that all refuse would be asked over and over -- and with
    MODEL_CLUSTER_COOLDOWN=0 nothing would ever be benched to break the loop.
    """
    srv = pool_server

    def all_dead(request, **kwargs):
        raise urllib.error.HTTPError(
            url=request.full_url, code=401, msg="Unauthorized", hdrs={},
            fp=io.BytesIO(b'{"error":{"message":"Incorrect API key provided"}}'),
        )

    status, body = _post_stream(srv, {
        "session_id": "new",
        "model_id": "pool",
        "messages": [{"role": "user", "content": "hello"}],
    }, all_dead)

    assert "Incorrect API key provided" in body
    registry = _registry(srv)
    asked = [
        mid for mid in ("pool-a", "pool-b")
        if registry.get(mid).last_used_at > 0
    ]
    assert asked == ["pool-a", "pool-b"]
    # Both were asked once; neither was asked twice.
    assert body.count("Incorrect API key provided") == 1


def test_a_refused_connection_also_moves_the_round(pool_server):
    """A member that is down is not a member that answered badly.

    No reason was named, so nothing is benched -- but the round has produced
    nothing worth keeping, and another member may well be listening.
    """
    srv = pool_server
    registry = _registry(srv)
    used: list = []

    def first_member_down(request, **kwargs):
        used.append(_body_of(request)["model"])
        if len(used) == 1:
            raise urllib.error.URLError("connection refused")
        return _make_resp(_openai_sse_text("The other one is listening."))

    status, body = _post_stream(srv, {
        "session_id": "new",
        "model_id": "pool",
        "messages": [{"role": "user", "content": "hello"}],
    }, first_member_down)

    assert "The other one is listening." in body
    assert used == ["pool-a", "pool-b"]
    # A refusal says nothing the endpoint named, so it costs it nothing in the
    # ranking: it is back in rotation for the next request.
    assert registry.cluster_stats(registry.get("pool-a"))["cooling"] is False


def test_an_endpoint_named_by_id_has_no_sibling(pool_server):
    """Naming an endpoint is an instruction, and a failover would overrule it.

    The request still fails the way it always did -- it just fails alone.
    """
    srv = pool_server
    used: list = []

    def broken(request, **kwargs):
        used.append(_body_of(request)["model"])
        raise urllib.error.HTTPError(
            url=request.full_url, code=401, msg="Unauthorized", hdrs={},
            fp=io.BytesIO(b'{"error":{"message":"Incorrect API key provided"}}'),
        )

    status, body = _post_stream(srv, {
        "session_id": "new",
        "model_id": "pool-a",
        "messages": [{"role": "user", "content": "hello"}],
    }, broken)

    assert "Incorrect API key provided" in body
    assert used == ["pool-a"]


def test_the_failover_can_be_turned_off(pool_server, monkeypatch):
    """``MODEL_CLUSTER_FAILOVER=0`` ends a round on its endpoint's answer, as
    before: some operators want a failure to be visible rather than absorbed."""
    monkeypatch.setenv("MODEL_CLUSTER_FAILOVER", "0")
    srv = pool_server
    used: list = []

    def broken(request, **kwargs):
        used.append(_body_of(request)["model"])
        raise urllib.error.HTTPError(
            url=request.full_url, code=429, msg="Too Many Requests", hdrs={},
            fp=io.BytesIO(b'{"error":{"message":"insufficient balance"}}'),
        )

    status, body = _post_stream(srv, {
        "session_id": "new",
        "model_id": "pool",
        "messages": [{"role": "user", "content": "hello"}],
    }, broken)

    assert "insufficient balance" in body
    assert used == ["pool-a"]
    # The bench is unaffected by the knob: it is a separate mechanism, and the
    # next request would still steer away from the endpoint that named the reason.
    assert _registry(srv).cluster_stats(_registry(srv).get("pool-a"))["cooling"] is True


def _make_stream_that_dies(data: bytes, error: Exception):
    """A streaming response that yields ``data`` and then dies like a reset socket.

    Two details make the difference between testing a midway death and testing an
    ordinary stream: the body must stop *before* the ``[DONE]`` frame (that frame
    ends the parser's loop, and a closed parser never sees the raise), and the
    raise must come from inside the iteration the parser drives -- a mock's
    ``__iter__`` on a non-iterable stand-in is not the same shape as a truncated
    body.
    """
    class _Truncated(io.BytesIO):
        def __iter__(self):
            for line in data.splitlines(keepends=True):
                yield line
            raise error

    resp = _Truncated(data)
    resp.status = 200
    resp.read = lambda *a, **k: data
    resp.close = lambda: None
    return resp


def _sse_without_done(content: str) -> bytes:
    """An SSE body that stops after the answer's frames, with no ``[DONE]``."""
    return _openai_sse_text(content).split(b"data: [DONE]")[0]


def test_a_stream_that_died_midway_is_replayed_on_a_sibling(pool_server):
    """Half an answer is not an answer, and none of that round's tools ran.

    This is the same ground the per-round re-roll already covers on one endpoint:
    a stream cut short is replayed with its partial output discarded, because a
    round's tool calls run only after its stream ended normally.  Once this
    endpoint had its chance, the round goes to a member that has not been asked.
    """
    srv = pool_server
    asked: list = []

    def dies_then_answers(request, **kwargs):
        asked.append(_body_of(request)["model"])
        if len(asked) == 1:
            return _make_stream_that_dies(
                _sse_without_done("Half an answer, then the peer went away."),
                ConnectionResetError("peer closed the stream"),
            )
        return _make_resp(_openai_sse_text("The sibling finished the round."))

    status, body = _post_stream(srv, {
        "session_id": "new",
        "model_id": "pool",
        "messages": [{"role": "user", "content": "hello"}],
    }, dies_then_answers)

    assert asked == ["pool-a", "pool-b"]
    assert "The sibling finished the round." in body


def test_a_round_that_timed_out_on_every_send_is_benched_and_handed_on(
    pool_server, monkeypatch
):
    """A node nobody can reach, which is the reason a pool gets a label.

    An endpoint whose link is down -- a dropped SYN, no route, a gateway that
    accepts the socket and never answers -- looks exactly like a merely slow model
    from here, so it used to be the one failure the pool refused to absorb: three
    sends of silence, then the round died with its endpoint still in good standing,
    and the next request walked into the same wall.  A whole transport retry budget
    of pure silence is evidence, so it now benches (MODEL_CLUSTER_COOLDOWN) like an
    answer that names a reason does, and the round -- which accepted no token, ran
    no tool and paid for nothing -- goes to a member that has not been asked.
    """
    monkeypatch.setenv("MODEL_API_MAX_RETRIES", "2")  # 3 sends, the shipped default
    srv = pool_server
    asked: list = []

    def unreachable(request, **kwargs):
        model = _body_of(request)["model"]
        asked.append(model)
        if model == "pool-a":
            raise socket.timeout("no response within the connect timeout")
        return _make_resp(_openai_sse_text("The sibling answered."))

    status, body = _post_stream(srv, {
        "session_id": "new",
        "model_id": "pool",
        "messages": [{"role": "user", "content": "hello"}],
    }, unreachable)

    assert asked == ["pool-a", "pool-a", "pool-a", "pool-b"]
    assert "The sibling answered." in body
    assert "timed out" not in body
    assert _registry(srv).cluster_stats(_registry(srv).get("pool-a"))["cooling"] is True


def test_a_dead_address_is_reported_as_a_dead_address(pool_server, monkeypatch):
    """The sentence has to name the thing the operator can go fix.

    "model API request timed out after 180s" pointed at model speed for a failure
    of the address, three times over.  With the dial budget separate
    (MODEL_API_CONNECT_TIMEOUT) the transport knows which half of the call ran
    out, and the round says so: unreachable, at the address, for the shorter wait.
    """
    srv = pool_server
    registry = _registry(srv)
    # A dead address spends the same retry budget as any other timeout -- a dial
    # that fails is often the network or an endpoint that is restarting, which is
    # what the retries exist for.  The separate dial budget changes the price of
    # each attempt, not the number of them.
    monkeypatch.setenv("MODEL_API_MAX_RETRIES", "2")
    monkeypatch.setenv("MODEL_API_RETRY_DELAY", "0")
    dead = DialTimeout("api.dead.example", 443, 30.0)
    dials: list = []

    def unreachable(request, **kwargs):
        dials.append(_body_of(request)["model"])
        raise urllib.error.URLError(dead)

    status, body = _post_stream(srv, {
        "session_id": "new",
        "model_id": "pool",
        "messages": [{"role": "user", "content": "hello"}],
    }, unreachable)

    assert "no connection to api.dead.example:443 within 30s" in body, body
    assert "timed out after" not in body, body
    # Three sends each, and both land in the cooldown: the budget is the evidence.
    assert dials == ["pool-a"] * 3 + ["pool-b"] * 3, dials
    # Still a timeout for every other decision: retryable, and benching.
    assert registry.cluster_stats(registry.get("pool-a"))["cooling"] is True
    assert registry.cluster_stats(registry.get("pool-b"))["cooling"] is True


def test_a_dead_address_is_retried_before_it_is_benched(pool_server, monkeypatch):
    """One failed dial is not a verdict.

    A read timeout is ambiguous -- the model may be thinking -- so it takes the
    round's retry budget before it counts as anything, and a dial timeout earns
    the same benefit of the doubt: a flaky link or an endpoint mid-restart
    recovers on the second or third try.  What the separate dial budget buys is
    the price of doubting it -- three short waits instead of three long ones.
    Spend the budget and the endpoint is benched, and a sibling takes the round
    inside the same request.
    """
    srv = pool_server
    registry = _registry(srv)
    monkeypatch.setenv("MODEL_API_MAX_RETRIES", "2")
    monkeypatch.setenv("MODEL_API_RETRY_DELAY", "0")
    dead = DialTimeout("api.dead.example", 443, 30.0)
    dials: list = []

    def dead_then_alive(request, **kwargs):
        model = _body_of(request)["model"]
        dials.append(model)
        if model == "pool-a":
            raise urllib.error.URLError(dead)
        return _make_resp(_openai_sse_text("Answered by the sibling."))

    status, body = _post_stream(srv, {
        "session_id": "new",
        "model_id": "pool",
        "messages": [{"role": "user", "content": "hello"}],
    }, dead_then_alive)

    assert "Answered by the sibling." in body, body
    assert dials == ["pool-a"] * 3 + ["pool-b"], dials
    assert registry.cluster_stats(registry.get("pool-a"))["cooling"] is True
    assert registry.cluster_stats(registry.get("pool-b"))["cooling"] is False


def test_a_dial_that_failed_once_is_simply_tried_again(pool_server, monkeypatch):
    """The shape the retries are there for: a link that blipped, an endpoint that
    was restarting.  The next send gets through, so nothing is benched and no
    sibling is asked -- one failed dial is a retry, a spent budget is a verdict.
    """
    srv = pool_server
    registry = _registry(srv)
    monkeypatch.setenv("MODEL_API_MAX_RETRIES", "2")
    monkeypatch.setenv("MODEL_API_RETRY_DELAY", "0")
    dead = DialTimeout("api.dead.example", 443, 30.0)
    dials: list = []

    def flaky(request, **kwargs):
        model = _body_of(request)["model"]
        dials.append(model)
        if len(dials) == 1:
            raise urllib.error.URLError(dead)
        return _make_resp(_openai_sse_text("Answered after one retry."))

    status, body = _post_stream(srv, {
        "session_id": "new",
        "model_id": "pool",
        "messages": [{"role": "user", "content": "hello"}],
    }, flaky)

    assert "Answered after one retry." in body, body
    assert dials == ["pool-a", "pool-a"], dials
    assert registry.cluster_stats(registry.get("pool-a"))["cooling"] is False


def test_infer_retries_a_dial_that_failed_once(monkeypatch):
    """The same budget on the non-streaming entry point, where titles, summaries
    and skill steps live: they have no retry logic of their own, so this is the
    only thing standing between a restarting endpoint and an empty answer.
    """
    monkeypatch.setenv("MODEL_API_MAX_RETRIES", "2")
    monkeypatch.setenv("MODEL_API_RETRY_DELAY", "0")
    registry = ModelRegistry()
    registry.register(ModelConfig(
        model_id="solo-a",
        api_base="http://localhost:9999",
        model_name="solo-a",
        api_protocol="openai",
        labels=["solo"],
    ))
    runtime = Runtime(model_registry=registry, tool_registry=ToolRegistry())
    dead = DialTimeout("api.dead.example", 443, 30.0)
    asked: list = []

    def flaky(request, **kwargs):
        asked.append(json.loads(request.data.decode("utf-8"))["model"])
        if len(asked) == 1:
            raise urllib.error.URLError(dead)
        return _make_resp(json.dumps({
            "choices": [{"message": {"role": "assistant", "content": "答案"}}],
        }).encode("utf-8"))

    with patch("urllib.request.urlopen", side_effect=flaky):
        result = runtime.infer(InferenceRequest(
            model_id="solo",
            messages=[Message(role="user", content="材料")],
            stream=False,
        ))

    assert result.success, result.error
    assert asked == ["solo-a", "solo-a"], asked
    assert registry.cluster_stats(registry.get("solo-a"))["cooling"] is False


def test_a_dead_address_reports_every_send_it_made(monkeypatch):
    """No pool to move to, so the chat at least learns what the wait cost: the
    attempt count is what makes the sentence actionable, and the cooldown is what
    keeps the next request from paying it again.
    """
    monkeypatch.setenv("MODEL_API_MAX_RETRIES", "2")
    monkeypatch.setenv("MODEL_API_RETRY_DELAY", "0")
    registry = ModelRegistry()
    registry.register(ModelConfig(
        model_id="solo-a",
        api_base="http://localhost:9999",
        model_name="solo-a",
        api_protocol="openai",
        labels=["solo"],
    ))
    runtime = Runtime(model_registry=registry, tool_registry=ToolRegistry())
    dead = DialTimeout("api.dead.example", 443, 30.0)
    dials: list = []

    def unreachable(request, **kwargs):
        dials.append(json.loads(request.data.decode("utf-8"))["model"])
        raise urllib.error.URLError(dead)

    with patch("urllib.request.urlopen", side_effect=unreachable):
        result = runtime.infer(InferenceRequest(
            model_id="solo",
            messages=[Message(role="user", content="你好")],
            stream=False,
        ))

    assert not result.success
    # The error field is a sentence, so it starts with a capital.
    assert "no connection to api.dead.example:443 within 30s" in result.error.lower()
    assert "(3 attempts, 2 retried after backoff)" in result.error, result.error
    assert dials == ["solo-a"] * 3, dials
    assert registry.cluster_stats(registry.get("solo-a"))["cooling"] is True


def test_infer_cools_a_dead_address_after_its_retry_budget(monkeypatch):
    """Same budget on the non-streaming entry point.

    Titles, summaries, memories and skill steps all come through here with no
    retry logic of their own: they get the transport's retries, and when those
    are spent without ever reaching the endpoint the pool moves on for the next
    round instead of walking into the same dead address again.
    """
    monkeypatch.setenv("MODEL_API_MAX_RETRIES", "2")
    monkeypatch.setenv("MODEL_API_RETRY_DELAY", "0")
    monkeypatch.setenv("MODEL_CLUSTER_USE_COOLDOWN", "0")
    monkeypatch.setenv("MODEL_CLUSTER_COOLDOWN", "3600")
    registry = ModelRegistry()
    for model_id in ("helper-a", "helper-b"):
        registry.register(ModelConfig(
            model_id=model_id,
            api_base="http://localhost:9999",
            model_name=model_id,
            api_protocol="openai",
            labels=["helper"],
        ))
    runtime = Runtime(model_registry=registry, tool_registry=ToolRegistry())
    dead = DialTimeout("api.dead.example", 443, 30.0)
    asked: list = []

    def dead_then_answer(request, **kwargs):
        model = json.loads(request.data.decode("utf-8"))["model"]
        asked.append(model)
        if model == "helper-a":
            raise urllib.error.URLError(dead)
        return _make_resp(json.dumps({
            "choices": [{"message": {"role": "assistant", "content": "答案"}}],
        }).encode("utf-8"))

    with patch("urllib.request.urlopen", side_effect=dead_then_answer):
        result = runtime.infer(InferenceRequest(
            model_id="helper",
            messages=[Message(role="user", content="材料")],
            stream=False,
        ))

    assert result.success, result.error
    assert asked == ["helper-a"] * 3 + ["helper-b"], asked
    assert registry.cluster_stats(registry.get("helper-a"))["cooling"] is True


def test_one_timeout_leaves_the_endpoint_in_rotation(pool_server, monkeypatch):
    """The budget is the evidence, not the timeout: a stall that is answered on
    the next send says nothing about the endpoint, so nothing is benched and the
    round never moves."""
    monkeypatch.setenv("MODEL_API_MAX_RETRIES", "2")
    srv = pool_server
    asked: list = []

    def slow_once(request, **kwargs):
        asked.append(_body_of(request)["model"])
        if len(asked) == 1:
            raise socket.timeout("first send ran out of time")
        return _make_resp(_openai_sse_text("Answered after one stall."))

    status, body = _post_stream(srv, {
        "session_id": "new",
        "model_id": "pool",
        "messages": [{"role": "user", "content": "hello"}],
    }, slow_once)

    assert asked == ["pool-a", "pool-a"]
    assert "Answered after one stall." in body
    assert _registry(srv).cluster_stats(_registry(srv).get("pool-a"))["cooling"] is False


def test_a_stream_that_timed_out_after_answering_is_benched_but_not_replayed(
    pool_server
):
    """Half an answer, then silence: bench the endpoint, keep the round on it.

    The other half of the policy.  An endpoint that accepted tokens and then
    stalled out had the request served, so replaying the round on a sibling buys
    the same output twice -- the round ends here, on its own endpoint, with what
    it produced kept -- but the endpoint itself is benched, because it took the
    round's whole budget to find that out.
    """
    srv = pool_server
    asked: list = []

    def stalls(request, **kwargs):
        asked.append(_body_of(request)["model"])
        return _make_stream_that_dies(
            _sse_without_done("Half an answer, then the endpoint stopped talking."),
            socket.timeout("no token within the read timeout"),
        )

    status, body = _post_stream(srv, {
        "session_id": "new",
        "model_id": "pool",
        "messages": [{"role": "user", "content": "hello"}],
    }, stalls)

    assert asked == ["pool-a"]
    # What the endpoint did produce stays (it was paid for) and the round ends
    # with its error -- exactly as before, and the reason a sibling is not asked.
    assert "Half an answer" in body
    assert "stream parse" in body
    assert _registry(srv).cluster_stats(_registry(srv).get("pool-a"))["cooling"] is True


def test_a_round_that_produced_no_output_at_all_moves_to_a_sibling(
    pool_server, monkeypatch
):
    """HTTP 200 and then nothing: retried on its endpoint, then handed on.

    The common shape of a dead node behind a healthy-looking gateway -- it accepts
    the request, sends no token, and closes.  Two knobs are pinned to keep the two
    mechanisms distinguishable: ``MODEL_API_MAX_RETRIES=1`` makes the local
    re-roll visible, and ``MODEL_CLUSTER_PER_ROUND=0`` keeps that re-roll on the
    silent endpoint instead of letting per-round re-selection carry it to a
    sibling -- with the default, the retry itself already rotates, and this
    hand-off is the last-chance path.
    """
    monkeypatch.setenv("MODEL_API_MAX_RETRIES", "1")
    monkeypatch.setenv("MODEL_CLUSTER_PER_ROUND", "0")
    srv = pool_server
    asked: list = []

    def silence_then_answer(request, **kwargs):
        asked.append(_body_of(request)["model"])
        if _body_of(request)["model"] == "pool-a":
            return _make_resp(b"data: [DONE]\n\n")
        return _make_resp(_openai_sse_text("A sibling had something to say."))

    status, body = _post_stream(srv, {
        "session_id": "new",
        "model_id": "pool",
        "messages": [{"role": "user", "content": "hello"}],
    }, silence_then_answer)

    assert asked == ["pool-a", "pool-a", "pool-b"]
    assert "A sibling had something to say." in body
    assert "empty response" not in body
    # The sends of silence say something about the endpoint itself, so it is
    # benched as well as skipped by this round: the next request steers around it.
    assert _registry(srv).cluster_stats(_registry(srv).get("pool-a"))["cooling"] is True


def test_a_round_with_no_answer_lets_a_sibling_try_it(pool_server, monkeypatch):
    """Tool-call markup that leaked into the text channel is a no-answer round.

    Re-rolled on its own endpoint first; then, before the client is handed markup
    as a reply, put to a member whose chat template may put the call where this
    client can read it.  Not benched: markup like that is usually about the prompt
    and template pair, not evidence the endpoint is down.
    """
    monkeypatch.setenv("MODEL_API_MAX_RETRIES", "0")
    monkeypatch.setenv("MODEL_CLUSTER_PER_ROUND", "0")
    srv = pool_server
    asked: list = []

    def markup_then_answer(request, **kwargs):
        asked.append(_body_of(request)["model"])
        if _body_of(request)["model"] == "pool-a":
            return _make_resp(_openai_sse_text("<response></response>"))
        return _make_resp(_openai_sse_text("A real answer with room to keep going."))

    status, body = _post_stream(srv, {
        "session_id": "new",
        "model_id": "pool",
        "messages": [{"role": "user", "content": "hello"}],
    }, markup_then_answer)

    assert asked == ["pool-a", "pool-b"]
    assert "A real answer with room to keep going." in body
    assert _registry(srv).cluster_stats(_registry(srv).get("pool-a"))["cooling"] is False


def test_infer_replays_a_failed_round_on_a_sibling(monkeypatch):
    """The non-streaming entry point fails over too, and its callers are helpers
    that have no retry logic whatsoever (titles, summaries, memories, skill
    steps): for them this is the only failover there is."""
    monkeypatch.setenv("MODEL_API_MAX_RETRIES", "0")
    monkeypatch.setenv("MODEL_API_RETRY_DELAY", "0")
    monkeypatch.setenv("MODEL_CLUSTER_USE_COOLDOWN", "0")
    monkeypatch.setenv("MODEL_CLUSTER_COOLDOWN", "3600")
    registry = ModelRegistry()
    for model_id in ("summary-a", "summary-b"):
        registry.register(ModelConfig(
            model_id=model_id,
            api_base="http://localhost:9999",
            model_name=model_id,
            api_protocol="openai",
            labels=["summary"],
        ))
    runtime = Runtime(model_registry=registry, tool_registry=ToolRegistry())
    used: list = []

    def one_key_bad(request, **kwargs):
        used.append(json.loads(request.data.decode("utf-8"))["model"])
        if len(used) == 1:
            raise urllib.error.HTTPError(
                url=request.full_url, code=401, msg="Unauthorized", hdrs={},
                fp=io.BytesIO(b'{"error": {"message": "Invalid API key"}}'),
            )
        return _make_resp(json.dumps({
            "choices": [{"message": {"role": "assistant", "content": "概要"}}],
        }).encode("utf-8"))

    with patch("urllib.request.urlopen", side_effect=one_key_bad):
        result = runtime.infer(InferenceRequest(
            model_id="summary",
            messages=[Message(role="user", content="材料")],
            stream=False,
        ))

    assert result.success, result.error
    assert used == ["summary-a", "summary-b"]
    assert registry.cluster_stats(registry.get("summary-a"))["cooling"] is True


def test_an_empty_non_streaming_answer_moves_the_round(monkeypatch):
    """The same gap on the non-streaming entry point: a 200 that carried no
    answer at all used to end the call, though a sibling was sitting right there.

    Its callers (titles, summaries, memories, skill steps) have no retry logic of
    their own, so for them this is the only failover there is.
    """
    monkeypatch.setenv("MODEL_API_MAX_RETRIES", "0")
    monkeypatch.setenv("MODEL_API_RETRY_DELAY", "0")
    monkeypatch.setenv("MODEL_CLUSTER_USE_COOLDOWN", "0")
    monkeypatch.setenv("MODEL_CLUSTER_COOLDOWN", "3600")
    monkeypatch.setenv("MODEL_CLUSTER_PER_ROUND", "0")
    registry = ModelRegistry()
    for model_id in ("title-a", "title-b"):
        registry.register(ModelConfig(
            model_id=model_id,
            api_base="http://localhost:9999",
            model_name=model_id,
            api_protocol="openai",
            labels=["title"],
        ))
    runtime = Runtime(model_registry=registry, tool_registry=ToolRegistry())
    asked: list = []

    def silence_then_answer(request, **kwargs):
        model = json.loads(request.data.decode("utf-8"))["model"]
        asked.append(model)
        if model == "title-a":
            # Not an empty answer: no answer frame whatsoever.
            return _make_resp(json.dumps({"choices": []}).encode("utf-8"))
        return _make_resp(json.dumps({
            "choices": [{"message": {"role": "assistant", "content": "标题"}}],
        }).encode("utf-8"))

    with patch("urllib.request.urlopen", side_effect=silence_then_answer):
        result = runtime.infer(InferenceRequest(
            model_id="title",
            messages=[Message(role="user", content="材料")],
            stream=False,
        ))

    assert result.success, result.error
    assert asked == ["title-a", "title-b"]
    assert registry.cluster_stats(registry.get("title-a"))["cooling"] is True


def test_infer_benches_and_hands_over_a_round_that_never_got_an_answer(monkeypatch):
    """The non-streaming entry point, same verdict: the retry budget spent on
    silence benches its endpoint, and a sibling takes the round.

    Matters most for the callers that have no retry logic of their own (titles,
    summaries, memories, skill steps): for them a timed-out endpoint used to mean
    an empty title and no second chance until the next turn.
    """
    monkeypatch.setenv("MODEL_API_MAX_RETRIES", "1")  # 2 sends per endpoint
    monkeypatch.setenv("MODEL_API_RETRY_DELAY", "0")
    monkeypatch.setenv("MODEL_CLUSTER_USE_COOLDOWN", "0")
    monkeypatch.setenv("MODEL_CLUSTER_COOLDOWN", "3600")
    registry = ModelRegistry()
    for model_id in ("helper-a", "helper-b"):
        registry.register(ModelConfig(
            model_id=model_id,
            api_base="http://localhost:9999",
            model_name=model_id,
            api_protocol="openai",
            labels=["helper"],
        ))
    runtime = Runtime(model_registry=registry, tool_registry=ToolRegistry())
    asked: list = []

    def unreachable_then_answer(request, **kwargs):
        model = json.loads(request.data.decode("utf-8"))["model"]
        asked.append(model)
        if model == "helper-a":
            raise socket.timeout("no response within the connect timeout")
        return _make_resp(json.dumps({
            "choices": [{"message": {"role": "assistant", "content": "答案"}}],
        }).encode("utf-8"))

    with patch("urllib.request.urlopen", side_effect=unreachable_then_answer):
        result = runtime.infer(InferenceRequest(
            model_id="helper",
            messages=[Message(role="user", content="材料")],
            stream=False,
        ))

    assert result.success, result.error
    assert asked == ["helper-a", "helper-a", "helper-b"]
    assert registry.cluster_stats(registry.get("helper-a"))["cooling"] is True


def test_a_refusal_walks_the_whole_pool_before_giving_up(pool_server):
    """Every eligible member broke, and the round still got an answer.

    The shape this pool exists for: a label whose eligible members are all out of
    balance (402 / 429 "insufficient balance"), while one more member sits at the
    back of the ranking because it is not a first choice for *this* request -- a
    text-only endpoint under a request carrying an image.  A refusal costs about a
    second, so counting moves against a constant of 2 ended the round one member
    short of the endpoint that could answer it; the bound that matters is the pool
    itself, which asking each member once already enforces.
    """
    srv = pool_server
    registry = _registry(srv)
    # pool-d is the member this request demotes (no "vlm", and no read_image
    # bridge here): it is last in the ranking, not out of it.
    for model_id in ("pool-c", "pool-d"):
        registry.register(ModelConfig(
            model_id=model_id,
            api_base="http://localhost:9999",
            model_name=model_id,
            api_protocol="openai",
            labels=["pool"],
        ))
    for model_id in ("pool-a", "pool-b", "pool-c"):
        registry.get(model_id).labels = ["pool", "vlm"]
    asked: list = []

    def broke_then_answer(request, **kwargs):
        model = _body_of(request)["model"]
        asked.append(model)
        if model != "pool-d":
            raise urllib.error.HTTPError(
                url=request.full_url, code=429, msg="Too Many Requests", hdrs={},
                fp=io.BytesIO(b'{"error":{"message":"insufficient balance"}}'),
            )
        return _make_resp(_openai_sse_text("The last one had credit."))

    status, body = _post_stream(srv, {
        "session_id": "new",
        "model_id": "pool",
        "messages": [{
            "role": "user", "content": "what is in this picture?",
            "images": ["data:image/png;base64,AAAA"],
        }],
    }, broke_then_answer)

    assert "The last one had credit." in body, body
    # Each member exactly once, in ranking order, ending on the demoted one.
    assert asked == ["pool-a", "pool-b", "pool-c", "pool-d"]
    # The three that named a reason are benched; the one that answered is not.
    cooling = {
        mid: registry.cluster_stats(registry.get(mid))["cooling"]
        for mid in ("pool-a", "pool-b", "pool-c", "pool-d")
    }
    assert cooling == {
        "pool-a": True, "pool-b": True, "pool-c": True, "pool-d": False,
    }


def test_a_quiet_round_still_stops_at_the_failover_cap(pool_server, monkeypatch):
    """Silence is different: every further ask risks another full timeout.

    Same pool, same bound as before this change -- MODEL_CLUSTER_FAILOVER counts
    these moves, because a pool of quiet endpoints costs a MODEL_API_TIMEOUT each
    rather than a second.
    """
    monkeypatch.setenv("MODEL_CLUSTER_FAILOVER", "1")
    srv = pool_server
    registry = _registry(srv)
    for model_id in ("pool-c", "pool-d"):
        registry.register(ModelConfig(
            model_id=model_id,
            api_base="http://localhost:9999",
            model_name=model_id,
            api_protocol="openai",
            labels=["pool"],
        ))
    asked: list = []

    def all_quiet(request, **kwargs):
        asked.append(_body_of(request)["model"])
        raise socket.timeout("no response")

    status, body = _post_stream(srv, {
        "session_id": "new",
        "model_id": "pool",
        "messages": [{"role": "user", "content": "hello"}],
    }, all_quiet)

    # One move: two endpoints asked out of a pool of four.
    assert asked == ["pool-a", "pool-b"], asked
    assert "timed out" in body


def test_a_round_that_stopped_early_says_who_was_left(pool_server, monkeypatch):
    """The error answers the question a dead pool always raises.

    "The Setup page says three endpoints are healthy -- why did this die?"  A
    round that gave up at its failover cap has to say that, rather than leaving
    the reader to tell it apart from a label that had nothing left.
    """
    monkeypatch.setenv("MODEL_CLUSTER_FAILOVER", "0")
    srv = pool_server
    registry = _registry(srv)
    registry.register(ModelConfig(
        model_id="pool-c",
        api_base="http://localhost:9999",
        model_name="pool-c",
        api_protocol="openai",
        labels=["pool"],
    ))

    def all_broke(request, **kwargs):
        raise urllib.error.HTTPError(
            url=request.full_url, code=402, msg="Payment Required", hdrs={},
            fp=io.BytesIO(b'{"error":{"message":"no prepaid balance"}}'),
        )

    status, body = _post_stream(srv, {
        "session_id": "new",
        "model_id": "pool",
        "messages": [{"role": "user", "content": "hello"}],
    }, all_broke)

    assert "no prepaid balance" in body
    # Two members stood unasked and were perfectly eligible for this request:
    # the sentence says so, and names the knob that stopped the round.
    assert "Left unasked: pool-b, pool-c" in body, body
    assert len(registry.unasked_members(
        "pool", exclude_ids=frozenset({"pool-a"}),
    )) == 2
