"""The two runtime stamps a model carries: when it was used, when it failed.

Label-pool ranking rests on exactly two numbers per endpoint, both written on one
side only -- by the registry when it picks the model, and by the model round when
it hits a failure a resend cannot change:

  * ``last_used_at`` -- a model used within ``MODEL_CLUSTER_USE_COOLDOWN`` goes to
    the back of its pool, which is the whole of the load spreading.  Nothing is
    reserved for the duration of an inference, so there is nothing to hand back:
    a caller that aborts, dies or forgets cannot skew a ranking, and the registry
    makes no claim to know how many requests an endpoint is serving (it may be
    serving other callers too);
  * ``last_failure_at`` -- the failover bench.  While it is inside
    ``MODEL_CLUSTER_COOLDOWN`` the model ranks behind its pool siblings; after
    that it is back in rotation on its own, with the timestamp kept.

Both are runtime state: never in ``to_dict()``/``models.json``, and they survive
replacing a model's object -- editing one model, or reloading the whole file over
a registry that is serving requests.
"""

import threading
import time

import pytest

from runtime.models import InferenceRequest, Message, ModelConfig
from runtime.registry import ModelRegistry, ToolRegistry
from runtime.runtime import Runtime


def _model(model_id: str, labels=None, **kwargs) -> ModelConfig:
    return ModelConfig(
        model_id=model_id,
        api_base="http://localhost:11434",
        model_name=model_id,
        labels=labels or [],
        **kwargs,
    )


def _registry(*configs: ModelConfig) -> ModelRegistry:
    reg = ModelRegistry()
    for config in configs:
        reg.register(config)
    return reg


class TestUseStamp:
    def test_selecting_a_model_stamps_it(self):
        """Selection is the accounting: the winner gets a timestamp, nothing else."""
        reg = _registry(_model("node-a", labels=["pool"]))
        assert reg.get("node-a").last_used_at == 0.0
        reg.select("pool")
        assert reg.get("node-a").last_used_at == pytest.approx(time.time(), abs=5)

    def test_a_named_model_is_stamped_too(self):
        """"When did this endpoint last run something" is worth knowing for a
        directly named model as well -- naming only skips the pool rules."""
        reg = _registry(_model("node-a", labels=["pool"]))
        reg.select("node-a")
        assert reg.get("node-a").last_used_at > 0

    def test_nothing_is_stamped_when_no_model_matches(self):
        reg = _registry(_model("other", labels=["pool"]))
        assert reg.select("nope") is None
        assert reg.get("other").last_used_at == 0.0

    def test_mark_used_moves_the_stamp_forward(self):
        """A long rollout restamps at every accepted round, so it stays at the
        back of its pool while it is working rather than for one window."""
        reg = _registry(_model("node-a", labels=["pool"]))
        config = reg.get("node-a")
        config.last_used_at = time.time() - 3600
        reg.mark_used(config)
        assert config.last_used_at == pytest.approx(time.time(), abs=5)

    def test_mark_used_without_a_model_is_a_no_op(self):
        """A runtime whose selection found nothing has nothing to stamp."""
        reg = _registry(_model("node-a", labels=["pool"]))
        reg.mark_used(None)
        assert reg.get("node-a").last_used_at == 0.0


class TestUseWindowRanking:
    def test_a_just_used_model_loses_to_an_idle_sibling(self):
        reg = _registry(_model("a-first", labels=["pool"]), _model("b-live", labels=["pool"]))
        assert reg.select("pool").model_id == "a-first"
        assert reg.select("pool").model_id == "b-live"

    def test_a_burst_walks_around_the_pool(self):
        """Within the window every member is "just used", so ordering by when it
        was used is what keeps a burst from hammering the lowest id."""
        reg = _registry(
            _model("a-node", labels=["pool"]),
            _model("b-node", labels=["pool"]),
            _model("c-node", labels=["pool"]),
        )
        picked = [reg.select("pool").model_id for _ in range(6)]
        assert picked == ["a-node", "b-node", "c-node", "a-node", "b-node", "c-node"]

    def test_a_stamp_outside_the_window_stops_counting(self):
        """A use this old no longer deprioritises anything: the window is what
        makes a stamp count, not the bare fact that the endpoint was used once."""
        reg = _registry(
            _model("a-recent", labels=["pool"]),
            _model("z-long-ago", labels=["pool"]),
        )
        now = time.time()
        reg.get("a-recent").last_used_at = now - 5      # inside the window
        reg.get("z-long-ago").last_used_at = now - 300  # outside it
        assert reg.select("pool").model_id == "z-long-ago"

    def test_use_cooldown_zero_stops_the_spreading(self, monkeypatch):
        """The knob means what it says: with no window, nothing is deprioritised."""
        monkeypatch.setenv("MODEL_CLUSTER_USE_COOLDOWN", "0")
        reg = _registry(_model("a-first", labels=["pool"]), _model("b-live", labels=["pool"]))
        assert [reg.select("pool").model_id for _ in range(3)] == ["a-first"] * 3


class TestFailoverBench:
    def test_an_unrecoverable_failure_benches_the_model(self, monkeypatch):
        monkeypatch.setenv("MODEL_CLUSTER_COOLDOWN", "3600")
        reg = _registry(_model("node-a", labels=["pool"]))
        reg.mark_failure(reg.get("node-a"))
        stats = reg.cluster_stats(reg.get("node-a"))
        assert stats["cooling"] is True
        assert stats["last_failure_at"] == pytest.approx(time.time(), abs=5)
        # Benching is a ranking state; it leaves no request-shaped residue behind.
        assert reg.cluster_stats(reg.get("node-a")).get("active_requests") is None

    def test_a_benched_model_loses_the_pool_to_its_sibling(self, monkeypatch):
        """This is the failover: the next label request goes elsewhere."""
        monkeypatch.setenv("MODEL_CLUSTER_COOLDOWN", "3600")
        reg = _registry(
            _model("a-broken", labels=["pool"]),
            _model("b-live", labels=["pool"]),
        )
        reg.select("pool")                        # a-broken (id order)
        reg.mark_failure(reg.get("a-broken"))
        assert reg.select("pool").model_id == "b-live"

    def test_repeated_failures_move_the_window_not_the_depth(self, monkeypatch):
        """A model that keeps failing never digs itself deeper than one bench: the
        window slides forward, the ranking penalty stays the same."""
        monkeypatch.setenv("MODEL_CLUSTER_COOLDOWN", "3600")
        reg = _registry(
            _model("a-broken", labels=["pool"]),
            _model("b-live", labels=["pool"]),
        )
        config = reg.get("a-broken")
        for _ in range(4):
            # By explicit id: a label request would already have moved to the
            # sibling after the first failure.
            reg.select("a-broken")
            reg.mark_failure(config)
        assert reg.get("a-broken").last_failure_at > 0
        assert reg.select("pool").model_id == "b-live"

    def test_a_whole_pool_of_benched_models_still_runs(self, monkeypatch):
        """Benching deprioritises, it never refuses: when everything a label can
        reach is benched, the request still runs on one of them -- a model that
        might work beats a session that certainly fails."""
        monkeypatch.setenv("MODEL_CLUSTER_COOLDOWN", "3600")
        reg = _registry(
            _model("a-broken", labels=["pool"]),
            _model("b-broken", labels=["pool"]),
        )
        for model_id in ("a-broken", "b-broken"):
            reg.select(model_id)
            reg.mark_failure(reg.get(model_id))

        assert reg.select("pool").model_id == "a-broken"

    def test_a_retryable_failure_leaves_the_model_in_rotation(self, monkeypatch):
        """Only a reason a resend cannot change benches a model: a 429, a 5xx or a
        dead socket costs the endpoint nothing in the ranking."""
        monkeypatch.setenv("MODEL_CLUSTER_COOLDOWN", "3600")
        reg = _registry(_model("node-a", labels=["pool"]))
        reg.select("pool")                        # used, but no failure reported
        stats = reg.cluster_stats(reg.get("node-a"))
        assert stats["cooling"] is False
        assert stats["last_failure_at"] is None
        assert stats["last_used_at"] is not None

    def test_the_bench_expires_and_the_model_returns(self, monkeypatch):
        monkeypatch.setenv("MODEL_CLUSTER_COOLDOWN", "60")
        reg = _registry(
            _model("a-was-broken", labels=["pool"]),
            _model("b-live", labels=["pool"]),
        )
        reg.mark_failure(reg.get("a-was-broken"))
        reg.get("a-was-broken").last_failure_at -= 61   # the window has run out

        assert reg.cluster_stats(reg.get("a-was-broken"))["cooling"] is False
        # The timestamp stays: a model that failed an hour ago is not a model
        # that never failed, even though it is back in rotation.
        assert reg.cluster_stats(reg.get("a-was-broken"))["last_failure_at"]
        assert reg.select("pool").model_id == "a-was-broken"

    def test_cooldown_zero_records_without_benching(self, monkeypatch):
        monkeypatch.setenv("MODEL_CLUSTER_COOLDOWN", "0")
        reg = _registry(_model("node-a", labels=["pool"]))
        reg.mark_failure(reg.get("node-a"))
        stats = reg.cluster_stats(reg.get("node-a"))
        assert stats["cooling"] is False
        assert stats["last_failure_at"] is not None

    def test_mark_failure_without_a_model_is_a_no_op(self):
        reg = _registry(_model("node-a", labels=["pool"]))
        reg.mark_failure(None)
        assert reg.cluster_stats(reg.get("node-a"))["last_failure_at"] is None


class TestStampsStayRuntime:
    def test_stamps_are_not_configuration(self):
        config = _model("node-a", labels=["pool"])
        config.last_used_at = 1234.0
        config.last_failure_at = 1234.5
        payload = config.to_dict()
        assert "last_used_at" not in payload
        assert "last_failure_at" not in payload
        assert ModelConfig.from_dict(payload).last_used_at == 0.0

    def test_a_loaded_registry_starts_from_blank(self, tmp_path):
        reg = _registry(_model("node-a", labels=["pool"]))
        reg.select("pool")
        reg.save(str(tmp_path / "models.json"))

        other = ModelRegistry()
        other.load(str(tmp_path / "models.json"))
        assert other.get("node-a").last_used_at == 0.0
        assert other.cluster_stats(other.get("node-a"))["cooling"] is False

    def test_reload_from_disk_keeps_the_history(self, tmp_path):
        """``GET /v1/models?from_disk=true`` loads the file into the registry that
        is already serving requests.  The file says how a model is configured; it
        does not say that this endpoint has never been used, or that its bench is
        over."""
        reg = _registry(
            _model("node-a", labels=["pool"], max_context=8000),
            _model("node-b", labels=["pool"]),
        )
        reg.select("node-a")
        reg.mark_failure(reg.get("node-b"))

        reg.register(_model("node-a", labels=["pool"], max_context=32000))
        path = str(tmp_path / "models.json")
        reg.save(path)
        reg.load(path)

        assert reg.get("node-a").max_context == 32000
        assert reg.get("node-a").last_used_at > 0
        assert reg.cluster_stats(reg.get("node-b"))["cooling"] is True

    def test_a_model_dropped_from_the_file_takes_its_stamps_with_it(self, tmp_path):
        """No side tables exist, so nothing is left to clean up: the stamps live on
        the config object, and that object is what the file no longer lists."""
        reg = _registry(
            _model("node-a", labels=["pool"]),
            _model("node-gone", labels=["pool"]),
        )
        reg.select("node-gone")
        reg.mark_failure(reg.get("node-gone"))

        only_a = ModelRegistry()
        only_a.register(_model("node-a", labels=["pool"]))
        path = str(tmp_path / "models.json")
        only_a.save(path)
        reg.load(path)

        assert reg.get("node-gone") is None
        assert reg.select("pool").model_id == "node-a"

    def test_editing_a_model_keeps_its_history(self):
        """PUT /v1/models replaces the object; the record of when it was last used
        and whether it is benched belongs to the model, not the object."""
        reg = _registry(_model("node-a", labels=["pool"], max_context=8000))
        reg.select("pool")
        reg.mark_failure(reg.get("node-a"))
        reg.register(_model("node-a", labels=["pool"], max_context=32000))

        assert reg.get("node-a").last_used_at > 0
        assert reg.cluster_stats(reg.get("node-a"))["cooling"] is True

    def test_cluster_reset_clears_the_board(self):
        reg = _registry(_model("node-a", labels=["pool"]))
        reg.select("pool")
        reg.mark_failure(reg.get("node-a"))
        reg.cluster_reset()
        config = reg.get("node-a")
        assert config.last_used_at == 0.0 and config.last_failure_at == 0.0
        assert reg.cluster_stats(config) == {
            "last_used_at": None, "last_failure_at": None, "cooling": False,
        }


class TestNoSharedAccounting:
    def test_concurrent_requests_share_nothing_to_hand_back(self):
        """One HTTP inference per thread, plus group-chat and sub-agent threads:
        with no leases, no counters and no sweeps, the worst a racing pair of
        stamp writes can cost is one slightly newer timestamp."""
        reg = _registry(_model("node-a", labels=["pool"]))
        errors: list = []

        def worker():
            try:
                for _ in range(25):
                    reg.select("node-a")
                    time.sleep(0)
                    reg.mark_failure(reg.get("node-a"))
            except Exception as exc:  # pragma: no cover - surfaced below
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        assert errors == []
        stats = reg.cluster_stats(reg.get("node-a"))
        assert stats["last_used_at"] == pytest.approx(time.time(), abs=5)
        assert stats["cooling"] is True


class TestMidRolloutRePick:
    """A rollout's later rounds ask the pool again; its first round does not.

    ``Runtime._cluster_round_pick`` is where that runs
    (``MODEL_CLUSTER_PER_ROUND``); these are its edges -- the round the pre-loop
    pick already covered, a pinned endpoint nobody re-picks, and a sibling that
    would change the protocol in the middle of a conversation.
    """

    def _runtime(self, *configs: ModelConfig) -> Runtime:
        return Runtime(model_registry=_registry(*configs), tool_registry=ToolRegistry())

    @staticmethod
    def _request(model_id: str, override: ModelConfig | None = None) -> InferenceRequest:
        return InferenceRequest(
            model_id=model_id,
            messages=[Message(role="user", content="hi")],
            model_config_override=override,
        )

    def _pick(self, runtime, request, incumbent, round_index):
        return runtime._cluster_round_pick(
            request, incumbent, incumbent.resolved_for_inference(), [], round_index,
        )

    def test_the_round_already_picked_is_not_asked_twice(self, monkeypatch):
        """Round 0 keeps the endpoint that started the rollout.

        Re-asking for the request that was measured seconds ago would stamp a
        second endpoint as "just used" for a request that never reached it.
        """
        monkeypatch.setenv("MODEL_CLUSTER_USE_COOLDOWN", "3600")
        runtime = self._runtime(
            _model("pool-a", labels=["pool"]),
            _model("pool-b", labels=["pool"]),
        )
        reg = runtime._model_registry
        first = reg.select("pool")
        assert first.model_id == "pool-a"

        chosen, _ = self._pick(runtime, self._request("pool"), first, 0)
        assert chosen is first
        assert reg.get("pool-b").last_used_at == 0.0

    def test_a_later_round_moves_to_an_idle_sibling(self, monkeypatch):
        """The rollout follows the same ranking a new request would get."""
        monkeypatch.setenv("MODEL_CLUSTER_USE_COOLDOWN", "3600")
        runtime = self._runtime(
            _model("pool-a", labels=["pool"]),
            _model("pool-b", labels=["pool"]),
            _model("pool-c", labels=["pool"]),
        )
        reg = runtime._model_registry
        first = reg.select("pool")
        assert first.model_id == "pool-a"

        chosen, live = self._pick(
            runtime, self._request("pool"), first, 1,
        )
        assert chosen.model_id == "pool-b"
        # The pair that comes back is (registry config, endpoint config): the
        # second one is what the request is actually sent with, placeholders and
        # all, and it belongs to whichever member won this round.
        assert live.model_id == chosen.model_id
        assert live.api_base == chosen.api_base
        assert reg.get("pool-b").last_used_at > 0

    def test_a_pinned_endpoint_is_never_re_picked(self, monkeypatch):
        """Naming an endpoint is an instruction, so no round wanders off it."""
        monkeypatch.setenv("MODEL_CLUSTER_USE_COOLDOWN", "3600")
        runtime = self._runtime(
            _model("pool-a", labels=["pool"]),
            _model("pool-b", labels=["pool"]),
        )
        reg = runtime._model_registry
        pinned = reg.get("pool-b")
        request = self._request("pool", override=pinned)

        chosen, live = self._pick(runtime, request, pinned, 3)
        assert chosen is pinned
        assert live is not pinned          # still an inference-only copy
        for model_id in ("pool-a", "pool-b"):
            assert reg.get(model_id).last_used_at == 0.0   # the pool was not asked

    def test_a_sibling_that_changes_the_protocol_waits_its_turn(self, monkeypatch):
        """The adapter was chosen when the rollout started, so it stays.

        The sibling is not disqualified -- it takes this rollout's *next* request
        -- it is only not a destination for a round already under way.
        """
        monkeypatch.setenv("MODEL_CLUSTER_USE_COOLDOWN", "3600")
        runtime = self._runtime(
            _model("pool-a", labels=["pool"], api_protocol="openai"),
            _model("pool-b", labels=["pool"], api_protocol="anthropic"),
        )
        reg = runtime._model_registry
        incumbent = reg.get("pool-a")
        reg.mark_failure(incumbent)        # now the pool wants pool-b

        chosen, _ = self._pick(
            runtime, self._request("pool"), incumbent, 2,
        )
        assert chosen is incumbent
        assert reg.select("pool").model_id == "pool-b"

    def test_the_knob_off_leaves_the_rollout_where_it_was(self, monkeypatch):
        """``MODEL_CLUSTER_PER_ROUND=0``: one endpoint per rollout, as before."""
        monkeypatch.setenv("MODEL_CLUSTER_USE_COOLDOWN", "3600")
        monkeypatch.setenv("MODEL_CLUSTER_PER_ROUND", "0")
        runtime = self._runtime(
            _model("pool-a", labels=["pool"]),
            _model("pool-b", labels=["pool"]),
        )
        reg = runtime._model_registry
        first = reg.select("pool")

        chosen, _ = self._pick(runtime, self._request("pool"), first, 5)
        assert chosen is first
        assert reg.get("pool-b").last_used_at == 0.0
