"""Which endpoint a label request lands on (ModelRegistry.select).

``get()`` answers "which model is called this"; a label does not name one model,
so choosing among the several that match is a decision with rules.  These tests
pin those rules:

  1. an exact ``model_id`` wins outright and is not filtered -- naming a model is
     an explicit intent, so even a ``disabled`` one is served when named -- and it
     is still stamped as used;
  2. a label pool skips ``disabled`` members (the backend half of the grey row
     the model list has always drawn); a label whose every match is disabled
     resolves to nothing, which is what "disabled" is for;
  3. a pool member is *demoted*, never dropped, when its context window plainly
     cannot hold the prompt or when images arrive for a model that cannot see
     them and no read_image transcription is available to bridge that;
  4. ranking is by the runtime stamps and nothing else: a model that failed
     unrecoverably ranks last (the failover, see the stamps test), then a model
     used inside the use window behind the rest, ties broken by model_id -- there
     is no hidden preference for what the registry guesses is a better endpoint,
     and reproducible order is what makes "why that model?" answerable.
"""

from runtime.models import Message, ModelConfig
from runtime.registry import ModelRegistry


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


def _big_prompt(messages: int = 40) -> list:
    """A context far past any small window: ~40 * 8000 characters."""
    return [
        Message(role="user", content="word " * 1600)
        for _ in range(messages)
    ]


class TestExactIdKeepsWorking:
    def test_named_model_is_returned_even_when_disabled(self):
        """Rule 1: a named model is served; steering applies to labels, not names."""
        reg = _registry(
            _model("broken-node", labels=["pool", "disabled"]),
            _model("good-node", labels=["pool"]),
        )
        assert reg.select("broken-node") is reg.get("broken-node")

    def test_named_model_is_stamped_as_used(self):
        """"When did this endpoint last run something" is worth knowing for a
        directly named model too; naming only skips the pool rules."""
        reg = _registry(_model("named", labels=["pool"]))
        reg.select("named")
        assert reg.get("named").last_used_at > 0
        assert reg.cluster_stats(reg.get("named"))["last_used_at"] is not None

    def test_env_placeholder_id_still_resolves(self, monkeypatch):
        """The ``{{ENV}}`` id form get() supports keeps resolving through select()."""
        monkeypatch.setenv("NODE_SUFFIX", "-live")
        reg = _registry(_model("prod-node-live", labels=["pool"]))
        assert reg.select("prod-node{{NODE_SUFFIX}}") is reg.get("prod-node-live")


class TestDisabledLabel:
    def test_disabled_member_is_skipped(self):
        reg = _registry(
            # Sorted first by id, so only the disabled rule can keep it out.
            _model("a-dead", labels=["pool", "disabled"]),
            _model("b-live", labels=["pool"]),
        )
        assert reg.select("pool").model_id == "b-live"

    def test_label_whose_every_match_is_disabled_resolves_to_nothing(self):
        reg = _registry(_model("a-dead", labels=["pool", "disabled"]))
        assert reg.select("pool") is None

    def test_disabled_model_still_findable_by_get(self):
        """Disabling steers selection; it does not unregister the endpoint."""
        reg = _registry(_model("a-dead", labels=["pool", "disabled"]))
        assert reg.get("a-dead") is not None


class TestRanking:
    def test_a_just_used_model_loses_to_the_idle_one(self):
        """The use stamp is the load signal: two requests go one each."""
        reg = _registry(_model("node-a", labels=["pool"]), _model("node-b", labels=["pool"]))
        assert reg.select("pool").model_id == "node-a"
        assert reg.select("pool").model_id == "node-b"

    def test_tie_breaks_on_model_id(self):
        reg = _registry(_model("z-last", labels=["pool"]), _model("a-first", labels=["pool"]))
        assert reg.select("pool").model_id == "a-first"

    def test_nothing_but_the_stamps_rank(self):
        """An endpoint's own properties -- different generation parameters, a
        bigger window -- decide nothing while both are idle: no preference the
        user never asked for."""
        reg = _registry(
            _model("a-cheap", labels=["pool"], generate_params={"temperature": 0.2}),
            _model("z-fast", labels=["pool"], max_context=1000000),
        )
        assert reg.select("pool").model_id == "a-cheap"

    def test_single_match_skips_the_ranking_log_path(self):
        reg = _registry(_model("only-one", labels=["pool"]))
        assert reg.select("pool").model_id == "only-one"


class TestPoolMembership:
    def test_every_requested_label_must_match(self):
        reg = _registry(
            _model("fast-only", labels=["fast"]),
            _model("cheap-only", labels=["cheap"]),
            _model("both", labels=["fast", "cheap"]),
        )
        assert reg.select("fast,cheap").model_id == "both"

    def test_unknown_label_resolves_to_nothing(self):
        reg = _registry(_model("other", labels=["pool"]))
        assert reg.select("nope") is None

    def test_empty_registry_resolves_to_nothing(self):
        assert ModelRegistry().select("pool") is None


class TestContextFit:
    def test_model_whose_window_cannot_hold_the_prompt_is_demoted(self):
        reg = _registry(
            # Lower id, tiny window: only the fit rule can lose it the choice.
            _model("a-tiny", labels=["pool"], max_context=1000),
            _model("b-large", labels=["pool"], max_context=200000),
        )
        assert reg.select("pool", prompt_messages=_big_prompt()).model_id == "b-large"

    def test_short_prompt_leaves_the_ranking_alone(self):
        reg = _registry(
            _model("a-tiny", labels=["pool"], max_context=1000),
            _model("b-large", labels=["pool"], max_context=200000),
        )
        short = [Message(role="user", content="hi")]
        assert reg.select("pool", prompt_messages=short).model_id == "a-tiny"

    def test_window_observed_smaller_than_configured_is_used(self):
        """An endpoint that once refused a request enforces the smaller number."""
        from runtime.common import record_context_window_observation

        reg = _registry(
            _model("a-claims-big", labels=["pool"], max_context=200000),
            _model("b-large", labels=["pool"], max_context=200000),
        )
        record_context_window_observation("a-claims-big", 4000)
        try:
            assert reg.select("pool", prompt_messages=_big_prompt()).model_id == "b-large"
        finally:
            from runtime.common import clear_context_window_observations

            clear_context_window_observations("a-claims-big")

    def test_demoting_everyone_never_refuses_the_request(self):
        """"Too small for this prompt" is a reason to prefer another model, not to
        end the session: when every candidate is demoted one still takes it."""
        reg = _registry(
            _model("a-tiny", labels=["pool"], max_context=1000),
            _model("b-tiny", labels=["pool"], max_context=1000),
        )
        assert reg.select("pool", prompt_messages=_big_prompt()).model_id == "a-tiny"

    def test_unknown_window_is_never_guessed_against(self):
        reg = _registry(_model("no-window", labels=["pool"], max_context=0))
        assert reg.select("pool", prompt_messages=_big_prompt()).model_id == "no-window"


class TestVisionEligibility:
    def _pool(self) -> ModelRegistry:
        # The text endpoint sorts first, so only vision can lose it the choice.
        return _registry(
            _model("a-text", labels=["pool"]),
            _model("z-vlm", labels=["pool", "vlm"]),
        )

    def _image_message(self) -> list:
        return [Message(role="user", content="what is in this image?",
                         images=["aGVsbG8="])]

    def test_images_go_to_the_vlm_member_without_a_bridge(self):
        reg = self._pool()
        assert reg.select("pool", prompt_messages=self._image_message(),
                          vision_fallback_available=False).model_id == "z-vlm"

    def test_read_image_bridge_keeps_the_text_member_eligible(self):
        """The built-in transcription turns images into text, so a text endpoint
        is not disqualified by an attachment when that tool exists."""
        reg = self._pool()
        assert reg.select("pool", prompt_messages=self._image_message(),
                          vision_fallback_available=True).model_id == "a-text"

    def test_text_only_request_ignores_vision_entirely(self):
        reg = self._pool()
        short = [Message(role="user", content="hi")]
        assert reg.select("pool", prompt_messages=short,
                          vision_fallback_available=False).model_id == "a-text"

    def test_images_alone_never_empty_the_pool(self):
        reg = _registry(_model("a-text", labels=["pool"]))
        assert reg.select("pool", prompt_messages=self._image_message(),
                          vision_fallback_available=False).model_id == "a-text"

    def test_images_on_an_assistant_message_are_not_attachments(self):
        reg = self._pool()
        messages = [Message(role="assistant", content="ok", images=["aGVsbG8="])]
        assert reg.select("pool", prompt_messages=messages,
                          vision_fallback_available=False).model_id == "a-text"


class TestRoundMayExcludeMembers:
    """``exclude_ids``: how a caller says *this request already asked that one*.

    A round that its endpoint left without an answer replays itself on a sibling,
    and the sibling search must not land back on the endpoint that just failed.
    The bench cannot carry that guarantee on its own -- it depends on
    ``MODEL_CLUSTER_COOLDOWN`` being non-zero and it is a statement about future
    requests -- so the exclusion is absolute and lasts only for the caller that
    asked.
    """

    def test_an_excluded_member_loses_to_the_rest_of_the_pool(self):
        reg = _registry(
            _model("node-a", labels=["pool"]),
            _model("node-b", labels=["pool"]),
        )
        assert reg.select("pool").model_id == "node-a"
        assert reg.select("pool", exclude_ids={"node-a"}).model_id == "node-b"

    def test_excluding_the_whole_pool_resolves_to_nothing(self):
        """The caller asked everyone: it reports the failure itself rather than
        handing the request back to a member it already tried."""
        reg = _registry(
            _model("node-a", labels=["pool"]),
            _model("node-b", labels=["pool"]),
        )
        assert reg.select("pool", exclude_ids={"node-a", "node-b"}) is None

    def test_an_exclusion_cannot_turn_a_name_into_a_label(self):
        """Rule 1 stays intact: a named model has no siblings, so excluding it is
        the end of the search, not a licence to substitute another member."""
        reg = _registry(
            _model("node-a", labels=["pool"]),
            _model("node-b", labels=["pool"]),
        )
        assert reg.select("node-a", exclude_ids={"node-a"}) is None

    def test_an_excluded_member_is_absent_from_the_ranking_too(self):
        """The ranking is what the pool log prints; a member the round already
        asked must not show up in it as though it were still a candidate."""
        reg = _registry(
            _model("node-a", labels=["pool"]),
            _model("node-b", labels=["pool"]),
            _model("node-c", labels=["pool"]),
        )
        winner, ranked = reg._pick(
            "pool", None, False, 0.0, frozenset({"node-b"}),
        )
        assert winner.model_id == "node-a"
        assert [config.model_id for config in ranked] == ["node-a", "node-c"]

    def test_an_excluded_member_is_still_not_stamped_as_used(self):
        reg = _registry(
            _model("node-a", labels=["pool"]),
            _model("node-b", labels=["pool"]),
        )
        reg.select("pool", exclude_ids={"node-a"})
        assert reg.get("node-a").last_used_at == 0.0
        assert reg.get("node-b").last_used_at > 0
