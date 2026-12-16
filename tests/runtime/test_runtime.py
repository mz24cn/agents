# Feature: agent-service, Property 5: 输入格式归一化
"""Property-based tests for Runtime input format normalization.

Verifies that Runtime._normalize_messages() produces a consistent message
format regardless of whether the input is plain text or a pre-built
messages list.
"""

from hypothesis import given, settings
from hypothesis import strategies as st
import pytest

import os
import time
from runtime.models import InferenceRequest, Message, ModelConfig
from runtime.runtime import Runtime
from runtime.registry import ModelRegistry, ToolRegistry


def test_ensure_tool_call_results_repairs_dangling_and_malformed_call():
    from runtime.runtime import _ensure_tool_call_results

    messages = [
        Message(role="user", content="inspect"),
        Message(role="assistant", tool_calls=[{
            "id": "call-1",
            "name": "read_image",
            "arguments": "{\"path\": \"partial",
        }]),
    ]

    repaired = _ensure_tool_call_results(messages)
    assert [message.role for message in repaired] == ["user", "assistant", "tool"]
    assert repaired[1].tool_calls[0]["arguments"] == "{}"
    assert repaired[2].tool_use_id == "call-1"
    assert "[interrupted]" in repaired[2].content


def test_ensure_tool_call_results_drops_orphan_tool_result():
    from runtime.runtime import _ensure_tool_call_results

    repaired = _ensure_tool_call_results([
        Message(role="user", content="hello"),
        Message(role="tool", name="read_file", tool_use_id="orphan", content="x"),
        Message(role="assistant", content="done"),
    ])
    assert [message.role for message in repaired] == ["user", "assistant"]


def test_prepare_reasoning_for_tool_rounds_repairs_request_copy_only():
    from runtime.runtime import _prepare_reasoning_for_tool_rounds

    original = Message(role="assistant", content="", tool_calls=[{
        "id": "call-1", "name": "lookup", "arguments": "{}",
    }])
    messages = [
        Message(role="assistant", content="old answer"),
        Message(role="user", content="look it up"),
        original,
        Message(role="tool", content="result", name="lookup", tool_use_id="call-1"),
    ]
    config = ModelConfig(
        model_id="deepseek",
        api_base="https://example.test",
        model_name="deepseek",
        labels=["require-thinking"],
    )

    prepared = _prepare_reasoning_for_tool_rounds(messages, config)

    assert prepared is not messages
    assert prepared[0] is messages[0]  # before the latest user: out of scope
    assert prepared[2] is not original
    assert prepared[2].thinking
    assert original.thinking is None  # synthetic reasoning must not leak to persistence


def test_prepare_reasoning_for_tool_rounds_preserves_real_reasoning():
    from runtime.runtime import _prepare_reasoning_for_tool_rounds

    assistant = Message(role="assistant", thinking="real reasoning")
    messages = [
        Message(role="user", content="question"),
        assistant,
        Message(role="tool", content="result"),
    ]
    config = ModelConfig(
        model_id="deepseek",
        api_base="https://example.test",
        model_name="deepseek",
        labels=["require-thinking"],
    )

    prepared = _prepare_reasoning_for_tool_rounds(messages, config)

    assert prepared is messages
    assert prepared[1].thinking == "real reasoning"


def test_prepare_reasoning_for_tool_rounds_requires_label_and_trailing_tool():
    from runtime.runtime import _prepare_reasoning_for_tool_rounds

    assistant = Message(role="assistant", content="answer")
    trailing_assistant = [Message(role="user", content="q"), assistant]
    unlabeled_tool_round = trailing_assistant + [Message(role="tool", content="result")]
    unlabeled = ModelConfig("plain", "https://example.test", "plain")
    labeled = ModelConfig(
        "deepseek", "https://example.test", "deepseek",
        labels=["require-thinking"],
    )

    assert _prepare_reasoning_for_tool_rounds(unlabeled_tool_round, unlabeled) is unlabeled_tool_round
    assert _prepare_reasoning_for_tool_rounds(trailing_assistant, labeled) is trailing_assistant
    assert assistant.thinking is None


def _touch_image(tmp_path, name: str) -> str:
    """Return the path of a real image file.

    ``Message.images`` carries image **paths**; a payload whose file no longer
    exists is dropped at request-build time instead of being sent (the encoder
    would raise).  Tests that assert a payload *survives* must therefore point
    at a file that exists.
    """
    path = tmp_path / name
    path.write_bytes(b"\x89PNG\r\n\x1a\n")
    return str(path)


def test_normalize_messages_sends_only_the_newest_image_payload(tmp_path):
    """历史消息里的图片不随请求重放：只保留最近一条带图 user 消息的 images。

    ``<file>`` 展开把图片**路径**写进 ``Message.images``，而 ``Message.to_dict``
    会把它持久化，协议层每次请求都按路径重新读盘 + base64。不清历史的话，
    每一轮都把之前所有图重传一遍（token 随轮数线性爆炸），文件被删掉后甚至
    直接 ``ValueError: Failed to read image`` 打断推理。
    """
    runtime = Runtime(model_registry=ModelRegistry(), tool_registry=ToolRegistry())
    a, b = _touch_image(tmp_path, "a.png"), _touch_image(tmp_path, "b.png")
    history = [
        Message(role="user", content="第一张图", images=[a]),
        Message(role="assistant", content="看到了"),
        Message(role="user", content="第二张图", images=[b]),
    ]
    request = InferenceRequest(model_id="test-model", messages=list(history))

    prepared = runtime._normalize_messages(request)

    assert [m.images for m in prepared if m.role == "user"] == [None, [b]]
    # 占位符仍在正文里：模型知道"之前发过图"，只是不再重传字节
    assert "[Image file attached" in prepared[0].content or prepared[0].content == "第一张图"


def test_normalize_messages_image_strip_does_not_touch_the_persisted_record(tmp_path):
    """清图只发生在请求构造：conversation.json 要尽可能还原现场。"""
    runtime = Runtime(model_registry=ModelRegistry(), tool_registry=ToolRegistry())
    a, b = _touch_image(tmp_path, "a.png"), _touch_image(tmp_path, "b.png")
    persisted = [
        Message(role="user", content="第一张图", images=[a]),
        Message(role="assistant", content="看到了"),
        Message(role="user", content="第二张图", images=[b]),
    ]
    request = InferenceRequest(model_id="test-model", messages=list(persisted))

    prepared = runtime._normalize_messages(request)

    assert [m.images for m in persisted] == [[a], None, [b]]
    assert prepared[2] is persisted[2]  # 保留的那条不复制，VLM 兜底仍可原地改写
    # 被清的那条是副本：原对象（会写进 conversation.json）完好
    assert prepared[0] is not persisted[0]
    assert prepared[0].content == persisted[0].content


def test_normalize_messages_keeps_images_when_only_history_has_them(tmp_path):
    """只有历史带图（本轮没图）：仍然只留最后一条，不整批清空。"""
    runtime = Runtime(model_registry=ModelRegistry(), tool_registry=ToolRegistry())
    a = _touch_image(tmp_path, "a.png")
    messages = [
        Message(role="user", content="图一", images=[a]),
        Message(role="assistant", content="好"),
        Message(role="user", content="再看一眼那张图"),
    ]
    request = InferenceRequest(model_id="test-model", messages=list(messages))

    prepared = runtime._normalize_messages(request)

    assert [m.images for m in prepared if m.role == "user"] == [[a], None]


def test_normalize_messages_resolves_only_the_kept_image_payload():
    """远程会话：留下的那条把子端引用换成可编码载荷，历史连字节都不去取。

    远程会话的图片实体在**子端**，持久化里存的是子端引用；只有请求构造时才经
    ``InferenceRequest.image_resolver`` 向子端取字节（编成 data URI）。母端因此
    不需要任何缓存目录，也就没有过期/配额/清理；"继续推理"重发同一轮时同样在
    这里重新取一次。
    """
    runtime = Runtime(model_registry=ModelRegistry(), tool_registry=ToolRegistry())
    persisted = [
        Message(role="user", content="第一张图", images=["/tmp/a.png"]),
        Message(role="assistant", content="看到了"),
        Message(role="user", content="第二张图", images=["/tmp/b.png"]),
    ]
    seen = []

    def resolver(ref):
        seen.append(ref)
        return f"data:image/png;base64,{ref}"

    request = InferenceRequest(model_id="test-model", messages=list(persisted),
                               image_resolver=resolver)

    prepared = runtime._normalize_messages(request)

    # 只为真正发出去的那条取字节，历史消息连回拉都不发生
    assert seen == ["/tmp/b.png"]
    assert [m.images for m in prepared if m.role == "user"] == [
        None, ["data:image/png;base64,/tmp/b.png"]]
    # 持久化侧原样：conversation.json 里仍是用户写的子端引用
    assert [m.images for m in persisted] == [["/tmp/a.png"], None, ["/tmp/b.png"]]
    assert prepared[2] is not persisted[2]


def test_normalize_messages_drops_a_history_image_that_was_deleted(tmp_path):
    """历史那张图被删了：丢载荷并在正文里说明，不让协议层炸掉整轮推理。

    回归场景：用户第一轮引用了工作区里的图片（``images`` 存的是**路径**），之后在
    文件管理器里把它删了；新一轮只是普通文本。被"最新带图 user 消息"规则保留下来的
    恰恰是这条历史载荷，编码器读盘失败 → ``ValueError: Failed to read image`` →
    整轮变成 ``Error: system aborted. (...)``。文件没了必须降级，不能打断推理。
    """
    from runtime.models import ModelConfig
    from runtime.protocols import OpenAIProtocol

    runtime = Runtime(model_registry=ModelRegistry(), tool_registry=ToolRegistry())
    image = tmp_path / "image_142617_809.png"
    image.write_bytes(b"\x89PNG\r\n\x1a\n")
    ref = str(image)
    persisted = [
        Message(role="user", content=f"[Image file attached: {ref}]\n\n看下这张图",
                images=[ref]),
        Message(role="assistant", content="图里是一只猫"),
        Message(role="user", content="它是什么品种？"),
    ]
    image.unlink()  # 用户在两轮之间删掉了文件（或 /tmp 被清理）

    prepared = runtime._normalize_messages(
        InferenceRequest(model_id="test-model", messages=list(persisted)))

    assert [m.images for m in prepared if m.role == "user"] == [None, None]
    # 占位符还在，但标明不可用：模型不会再去"描述"一张它其实看不到的图
    assert "[Image file attached:" in prepared[0].content
    assert "no longer available" in prepared[0].content
    # 只改请求副本，conversation.json 侧仍是用户写下的引用
    assert [m.images for m in persisted] == [[ref], None, None]
    assert "no longer available" not in persisted[0].content
    # 编码阶段不再抛异常 —— 这正是 system aborted 的出处
    OpenAIProtocol().build_request(
        ModelConfig(model_id="m", api_base="https://x", model_name="m"), prepared)


def test_normalize_messages_drops_only_the_image_the_child_lost():
    """远程会话：子端文件没了 / 子端不可达，只丢那一张，不中断整轮推理。

    ``image_resolver`` 向子端回拉字节，失败会抛 ValueError。以前这个异常直接
    冒到 handler 层（"请求构造阶段作为推理错误上报"）；现在它只让那一张附件消失，
    同一张消息里能取到的图照常发送。
    """
    runtime = Runtime(model_registry=ModelRegistry(), tool_registry=ToolRegistry())
    gone, alive = "/tmp/gone_on_child.png", "/tmp/on_child.png"

    def resolver(ref):
        if ref == gone:
            raise ValueError(
                f"Referenced file is not readable on the remote environment: {gone} (HTTP 404)")
        return f"data:image/png;base64,{ref}"

    persisted = [
        Message(role="user",
                content=f"[Image file attached: {gone}]\n[Image file attached: {alive}]\n\n对比这两张",
                images=[gone, alive]),
    ]

    prepared = runtime._normalize_messages(
        InferenceRequest(model_id="test-model", messages=list(persisted),
                         image_resolver=resolver))

    assert prepared[0].images == [f"data:image/png;base64,{alive}"]
    assert f"[Image file attached: {gone} - no longer available]" in prepared[0].content
    assert f"[Image file attached: {alive}]" in prepared[0].content
    # 现场记录不变：两个子端引用都还在
    assert persisted[0].images == [gone, alive]


def test_stale_image_payloads_are_pruned_when_a_tool_loop_loses_the_file(tmp_path):
    """工具循环跑一半文件被删（往往是 agent 自己 rm）：下一轮剪掉载荷继续，而不是中断。

    入口只 vet 一次；长循环里当前这轮的载荷始终是**路径**，每轮重新读盘。期间文件
    被删（清理脚本、/tmp 扫描、agent 删掉刚看过的截图）就必须在这里剪掉。
    """
    runtime = Runtime(model_registry=ModelRegistry(), tool_registry=ToolRegistry())
    image = tmp_path / "screenshot.png"
    image.write_bytes(b"\x89PNG\r\n\x1a\n")
    ref = str(image)
    messages = [
        Message(role="user", content=f"[Image file attached: {ref}]\n\n删掉这张截图",
                images=[ref]),
        Message(role="assistant", content="", tool_calls=[
            {"id": "c1", "name": "exec_shell", "arguments": "{\"command\": \"rm\"}"},
        ]),
        Message(role="tool", content="removed", name="exec_shell", tool_use_id="c1"),
    ]

    # 文件还在：原列表原样返回，不做无谓的复制
    assert runtime._drop_stale_image_payloads(messages) is messages

    image.unlink()
    pruned = runtime._drop_stale_image_payloads(messages)

    assert pruned is not messages
    assert pruned[0].images is None
    assert "no longer available" in pruned[0].content
    # 入口保留的那条不被改写（它可能是会写进 conversation.json 的对象）
    assert messages[0].images == [ref]
    assert "no longer available" not in messages[0].content


def test_image_payloads_that_never_touch_the_filesystem_are_never_dropped():
    """内联载荷（data URI / 裸 base64 / 无分隔符引用）与 URL 不因"读不到"被清。

    和 ``convert_image_to_base64`` 的判定保持一致：没有路径分隔符的字符串被当作已
    编码载荷原样交给协议层，URL 则由协议层去取（那里失败是真网络错误，该上报）。
    """
    from runtime.runtime import _image_payload_is_readable

    for ref in ("data:image/png;base64,AAAA", "https://example.com/a.png",
                "http://example.com/a.png", "A" * 1200, "img1"):
        assert _image_payload_is_readable(ref), ref

    assert not _image_payload_is_readable("")
    assert not _image_payload_is_readable(None)
    assert not _image_payload_is_readable("/tmp/there_is_no_such_image.png")


def test_image_payload_readability_follows_the_session_workspace(tmp_path):
    """相对路径按当前会话工作区判定，和编码器的解析方式一致。"""
    from runtime.common import set_request_context, clear_request_context
    from runtime.runtime import _image_payload_is_readable

    (tmp_path / "shots" / "apr").mkdir(parents=True)
    (tmp_path / "shots" / "apr" / "shot.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    try:
        set_request_context(workspace=str(tmp_path))
        assert _image_payload_is_readable("shots/apr/shot.png")
        assert not _image_payload_is_readable("shots/apr/gone.png")
        # 换个工作区，同一个相对引用就取不到了，换个写法才取得到
        set_request_context(workspace=str(tmp_path / "shots"))
        assert not _image_payload_is_readable("shots/apr/shot.png")
        assert _image_payload_is_readable("apr/shot.png")
        # 无路径分隔符的引用：编码器当它是已编码载荷，本来就不读盘
        assert _image_payload_is_readable("shot.png")
    finally:
        clear_request_context(["workspace"])


def test_a_tool_loop_that_deletes_the_attached_image_still_completes(tmp_path):
    """An attachment the agent's own tool call removes must not kill the run.

    The entry point vets the payload once, but for the rest of the loop the current
    turn's payload stays a **path**, read from disk again on every round.  If the
    file disappears meanwhile -- the agent's ``rm``, a ``/tmp`` sweep, the user
    cleaning up in the file manager -- a strict protocol encoder would abort the
    whole generation while reading it.  The per-round prune inside both loops is
    what turns that into "this image is gone", so both entry points are driven here.
    """
    image = tmp_path / "screenshot.png"
    image.write_bytes(b"\x89PNG\r\n\x1a\n")
    ref = str(image)

    def run_once(entry_point: str):
        model_registry = ModelRegistry()
        model_registry.register(ModelConfig(
            model_id="test-model", api_base="http://localhost:9999",
            model_name="test", api_protocol="openai",
        ))
        tool_registry = ToolRegistry()

        def rm_screenshot() -> str:
            image.unlink(missing_ok=True)
            return "removed"

        tool_registry.register(ToolConfig(
            tool_id="rm_screenshot", tool_type="function", name="rm_screenshot",
            description="delete the screenshot",
            parameters={"type": "object", "properties": {}, "required": []},
        ), callable_fn=rm_screenshot)

        payloads: list = []
        state = {"n": 0}

        def mock_urlopen(request, **kwargs):
            state["n"] += 1
            try:
                payloads.append(json.loads(request.data))
            except (TypeError, AttributeError, ValueError):
                payloads.append({})
            mock_resp = MagicMock()
            mock_resp.read.return_value = (
                _make_openai_function_call_response("rm_screenshot")
                if state["n"] == 1 else _make_openai_plain_text_response("done")
            )
            mock_resp.__enter__ = lambda s: s
            mock_resp.__exit__ = MagicMock(return_value=False)
            return mock_resp

        runtime = Runtime(model_registry=model_registry, tool_registry=tool_registry)
        request = InferenceRequest(
            model_id="test-model", tool_ids=["rm_screenshot"],
            messages=[Message(role="user",
                              content=f"[Image file attached: {ref}]\n\n看看这张截图",
                              images=[ref])],
        )
        # A spy on the per-round prune: each loop must re-vet what it is about to
        # encode, not only the entry point.
        pruned: list = []
        original = Runtime._drop_stale_image_payloads

        def spy(messages):
            pruned.append(messages)
            return original(messages)

        with patch.object(Runtime, "_drop_stale_image_payloads",
                          staticmethod(spy)), \
                patch("urllib.request.urlopen", side_effect=mock_urlopen):
            if entry_point == "infer":
                result = runtime.infer(request)
                assert result.success is True, f"aborted: {result.error}"
            else:
                # The streaming entry point is driven with the same request; the
                # fake (non-streaming) response shape ends it early, which is
                # enough to show the prune runs inside its round loop.  The
                # behavioural proof -- annotation in the text, no aborted
                # generation -- is asserted on the infer() path, where the whole
                # round really runs.
                for _ in runtime.infer_stream(request):
                    pass

        # The image was really deleted by the tool call, and the second round is
        # what has to cope: the payload is gone and the text says so.
        assert pruned, f"{entry_point}: the round loop never re-vetted its payloads"
        if entry_point != "infer":
            return
        assert not image.exists()
        assert state["n"] == 2, payloads
        users = [m for m in payloads[1].get("messages", [])
                 if isinstance(m, dict) and m.get("role") == "user"]
        assert users, payloads[1]
        assert "no longer available" in str(users[0].get("content")), users[0]
        assert "[Image file attached: " in str(users[0].get("content"))

    for entry_point in ("infer", "infer_stream"):
        image.write_bytes(b"\x89PNG\r\n\x1a\n")
        run_once(entry_point)


# --- Hypothesis strategies ---

# Strategy for non-empty text strings (plain text input)
text_input_st = st.text(min_size=1, max_size=200)

# Strategy for Message objects with various roles
message_st = st.builds(
    Message,
    role=st.sampled_from(["system", "user", "assistant", "tool"]),
    content=st.text(max_size=200),
    name=st.none(),
    images=st.none(),
    audio=st.none(),
)

# Strategy for non-empty message lists
messages_list_st = st.lists(message_st, min_size=1, max_size=10)


# --- Property tests ---

# **Validates: Requirements 1.5, 1.6**


@given(text=text_input_st)
def test_normalize_text_input_wraps_as_user_message(text: str) -> None:
    """For any plain text input, _normalize_messages should wrap it as
    [Message(role="user", content=text)]."""
    runtime = Runtime(model_registry=ModelRegistry(), tool_registry=ToolRegistry())
    request = InferenceRequest(model_id="test-model", text=text)
    result = runtime._normalize_messages(request)

    assert isinstance(result, list)
    assert len(result) == 1
    assert isinstance(result[0], Message)
    assert result[0].role == "user"
    assert result[0].content == text


@given(messages=messages_list_st)
def test_normalize_messages_input_passes_through_unchanged(
    messages: list,
) -> None:
    """For any pre-built messages list, _normalize_messages should return
    the same messages unchanged."""
    runtime = Runtime(model_registry=ModelRegistry(), tool_registry=ToolRegistry())
    request = InferenceRequest(model_id="test-model", messages=messages)
    result = runtime._normalize_messages(request)

    assert isinstance(result, list)
    assert len(result) == len(messages)
    for original, normalized in zip(messages, result):
        assert normalized.role == original.role
        assert normalized.content == original.content


@given(text=text_input_st, messages=messages_list_st)
def test_normalize_messages_takes_precedence_over_text(
    text: str, messages: list
) -> None:
    """When both text and messages are provided, messages should take
    precedence (as documented in _normalize_messages)."""
    runtime = Runtime(model_registry=ModelRegistry(), tool_registry=ToolRegistry())
    request = InferenceRequest(
        model_id="test-model", text=text, messages=messages
    )
    result = runtime._normalize_messages(request)

    # messages takes precedence, so result should match messages, not text
    assert len(result) == len(messages)
    for original, normalized in zip(messages, result):
        assert normalized.role == original.role
        assert normalized.content == original.content


@given(text=text_input_st)
def test_normalize_text_and_messages_produce_consistent_format(
    text: str,
) -> None:
    """Both text input and messages input should produce a list of Message
    objects — the normalized format is always list[Message]."""
    runtime = Runtime(model_registry=ModelRegistry(), tool_registry=ToolRegistry())
    # Text input path
    text_request = InferenceRequest(model_id="test-model", text=text)
    text_result = runtime._normalize_messages(text_request)

    # Equivalent messages input path
    equivalent_messages = [Message(role="user", content=text)]
    msg_request = InferenceRequest(
        model_id="test-model", messages=equivalent_messages
    )
    msg_result = runtime._normalize_messages(msg_request)

    # Both should produce the same normalized output
    assert len(text_result) == len(msg_result)
    assert text_result[0].role == msg_result[0].role
    assert text_result[0].content == msg_result[0].content


def test_normalize_empty_input_returns_empty_list() -> None:
    """When neither text nor messages is provided, should return empty list."""
    runtime = Runtime(model_registry=ModelRegistry(), tool_registry=ToolRegistry())
    request = InferenceRequest(model_id="test-model")
    result = runtime._normalize_messages(request)
    assert result == []


# Feature: agent-service, Property 12: 选择性工具启用
"""Property-based test for selective tool enabling.

Verifies that when a subset of tool_ids is requested, only those tools
are gathered from the ToolRegistry — no more, no less.
"""

from runtime.models import ToolConfig
from runtime.registry import ToolRegistry


# --- Hypothesis strategy for ToolConfig ---

_tool_type_st = st.sampled_from(["function", "mcp", "skill"])

_tool_config_st = st.builds(
    ToolConfig,
    tool_id=st.text(
        alphabet=st.sampled_from("abcdefghijklmnopqrstuvwxyz0123456789_-"),
        min_size=1,
        max_size=30,
    ),
    tool_type=_tool_type_st,
    name=st.text(min_size=1, max_size=50),
    description=st.text(max_size=100),
    parameters=st.just({"type": "object", "properties": {}, "required": []}),
)


def _unique_tool_configs(configs: list[ToolConfig]) -> list[ToolConfig]:
    """Deduplicate tool configs by tool_id, keeping the first occurrence."""
    seen: set[str] = set()
    result: list[ToolConfig] = []
    for cfg in configs:
        if cfg.tool_id not in seen:
            seen.add(cfg.tool_id)
            result.append(cfg)
    return result


# **Validates: Requirements 3.6, 5.1, 5.3**


@given(
    configs=st.lists(_tool_config_st, min_size=1, max_size=20),
    data=st.data(),
)
def test_selective_tool_enabling_returns_exact_subset(
    configs: list[ToolConfig], data: st.DataObject
) -> None:
    """For any ToolRegistry with N tools and any subset of tool_ids,
    gathering tools by those IDs should return exactly the matching subset."""
    # Deduplicate by tool_id so the registry has unique entries
    unique_configs = _unique_tool_configs(configs)

    # Build registry
    registry = ToolRegistry()
    for cfg in unique_configs:
        registry.register(cfg)

    all_ids = [cfg.tool_id for cfg in unique_configs]

    # Draw a random subset of tool_ids (may be empty, may be all)
    subset_ids = data.draw(
        st.lists(st.sampled_from(all_ids), unique=True, max_size=len(all_ids)),
        label="selected_tool_ids",
    )

    # Gather tools using the same logic as Runtime.infer()
    gathered: list[ToolConfig] = []
    for tool_id in subset_ids:
        tool_config = registry.get(tool_id)
        if tool_config is not None:
            gathered.append(tool_config)

    # Property: gathered set equals exactly the requested subset
    gathered_ids = {cfg.tool_id for cfg in gathered}
    expected_ids = set(subset_ids)

    assert gathered_ids == expected_ids, (
        f"Expected tool_ids {expected_ids}, got {gathered_ids}"
    )

    # Property: count matches (no duplicates introduced)
    assert len(gathered) == len(subset_ids)

    # Property: each gathered config matches the registered one
    for cfg in gathered:
        registered = registry.get(cfg.tool_id)
        assert registered is not None
        assert registered.tool_id == cfg.tool_id
        assert registered.name == cfg.name
        assert registered.tool_type == cfg.tool_type


@given(
    configs=st.lists(_tool_config_st, min_size=1, max_size=15),
    extra_ids=st.lists(
        st.text(
            alphabet=st.sampled_from("ABCDEFGHIJKLMNOPQRSTUVWXYZ"),
            min_size=1,
            max_size=20,
        ),
        min_size=1,
        max_size=5,
    ),
    data=st.data(),
)
def test_selective_tool_enabling_ignores_unknown_ids(
    configs: list[ToolConfig],
    extra_ids: list[str],
    data: st.DataObject,
) -> None:
    """When tool_ids include IDs not in the registry, those are silently
    skipped — only registered tools are gathered."""
    unique_configs = _unique_tool_configs(configs)

    registry = ToolRegistry()
    for cfg in unique_configs:
        registry.register(cfg)

    all_ids = [cfg.tool_id for cfg in unique_configs]

    # Draw a subset of valid IDs
    valid_subset = data.draw(
        st.lists(st.sampled_from(all_ids), unique=True, max_size=len(all_ids)),
        label="valid_ids",
    )

    # Combine with unknown IDs (uppercase ensures no collision with lowercase tool_ids)
    request_ids = valid_subset + extra_ids

    # Gather using Runtime.infer() logic
    gathered: list[ToolConfig] = []
    for tool_id in request_ids:
        tool_config = registry.get(tool_id)
        if tool_config is not None:
            gathered.append(tool_config)

    gathered_ids = {cfg.tool_id for cfg in gathered}
    expected_ids = set(valid_subset)

    # Property: only valid IDs are gathered, unknown IDs are ignored
    assert gathered_ids == expected_ids
    assert len(gathered) == len(valid_subset)


# Feature: agent-service, Property 15: 工具调用循环与最大轮次限制
"""Property-based test for tool call loop and max rounds limit.

Verifies that when the model continuously returns function_call responses,
the Runtime.infer() tool call loop terminates after max_tool_rounds rounds.
"""

import io
import json
from unittest.mock import patch, MagicMock

from runtime.models import ModelConfig, InferenceRequest
from runtime.registry import ModelRegistry

# **Validates: Requirements 5.4, 5.5**


def _make_openai_function_call_response(tool_name: str, arguments: str = "{}") -> bytes:
    """Build a fake OpenAI Chat Completions JSON response with a tool_call."""
    return json.dumps({
        "id": "chatcmpl-test",
        "object": "chat.completion",
        "choices": [
            {
                "index": 0,
                "message": {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {
                            "id": "call_test",
                            "type": "function",
                            "function": {
                                "name": tool_name,
                                "arguments": arguments,
                            },
                        }
                    ],
                },
                "finish_reason": "tool_calls",
            }
        ],
    }).encode("utf-8")


def test_infer_resolves_model_placeholders_only_for_outbound_request(monkeypatch) -> None:
    monkeypatch.setenv("TEST_MODEL_BASE", "https://inference.example/v1")
    monkeypatch.setenv("TEST_MODEL_NAME", "resolved-model")
    monkeypatch.setenv("TEST_MODEL_KEY", "resolved-key")

    model_registry = ModelRegistry()
    stored = ModelConfig(
        model_id="placeholder-model",
        api_base="{{TEST_MODEL_BASE}}",
        model_name="{{TEST_MODEL_NAME}}",
        api_key="{{TEST_MODEL_KEY}}",
        api_protocol="openai",
    )
    model_registry.register(stored)
    runtime = Runtime(model_registry=model_registry, tool_registry=ToolRegistry())
    response_bytes = json.dumps({
        "choices": [{"message": {"role": "assistant", "content": "ok"}}]
    }).encode("utf-8")
    captured = {}

    def mock_urlopen(request, **kwargs):
        captured["url"] = request.full_url
        captured["headers"] = dict(request.header_items())
        captured["body"] = json.loads(request.data)
        mock_resp = MagicMock()
        mock_resp.read.return_value = response_bytes
        mock_resp.__enter__ = lambda s: s
        mock_resp.__exit__ = MagicMock(return_value=False)
        return mock_resp

    with patch("urllib.request.urlopen", side_effect=mock_urlopen):
        result = runtime.infer(InferenceRequest(model_id=stored.model_id, text="hello"))

    assert result.success is True
    assert captured["url"] == "https://inference.example/v1/chat/completions"
    assert captured["headers"]["Authorization"] == "Bearer resolved-key"
    assert captured["body"]["model"] == "resolved-model"
    assert model_registry.get(stored.model_id) is stored
    assert stored.api_base == "{{TEST_MODEL_BASE}}"
    assert stored.model_name == "{{TEST_MODEL_NAME}}"
    assert stored.api_key == "{{TEST_MODEL_KEY}}"


def test_max_infer_per_minute_throttle_sleeps_after_ten_rounds() -> None:
    """MAX_INFER_PER_MINUTE is enforced dynamically once 10 tool rounds complete."""
    runtime = Runtime(model_registry=ModelRegistry(), tool_registry=ToolRegistry())
    current_time = [101.0]
    sleep_calls: list[float] = []

    def fake_sleep(seconds: float) -> None:
        sleep_calls.append(seconds)
        current_time[0] += seconds

    with patch.dict("os.environ", {"MAX_INFER_PER_MINUTE": "120"}, clear=False), \
         patch("runtime.runtime.time.monotonic", side_effect=lambda: current_time[0]), \
         patch("runtime.runtime.time.sleep", side_effect=fake_sleep):
        should_continue = runtime._maybe_throttle_inference_loop(loop_start=100.0, infer_round=10)

    assert should_continue is True
    assert sleep_calls
    # 120/minute => at least 0.5s average. At round 10 target elapsed is 5s;
    # with only 1s elapsed initially, the helper should sleep about 4s total.
    assert abs(sum(sleep_calls) - 4.0) < 1e-6


def test_max_infer_per_minute_throttle_ignored_before_ten_rounds() -> None:
    """The rate limiter must not affect short inference loops (< 10 rounds)."""
    runtime = Runtime(model_registry=ModelRegistry(), tool_registry=ToolRegistry())

    with patch.dict("os.environ", {"MAX_INFER_PER_MINUTE": "1"}, clear=False), \
         patch("runtime.runtime.time.sleep") as sleep_mock:
        should_continue = runtime._maybe_throttle_inference_loop(loop_start=100.0, infer_round=9)

    assert should_continue is True
    sleep_mock.assert_not_called()


@given(max_rounds=st.integers(min_value=1, max_value=10))
@settings(deadline=None)
def test_tool_call_loop_terminates_at_max_rounds(max_rounds: int) -> None:
    """For any max_tool_rounds value N (1-10), when the model always returns
    function_call, the Runtime should terminate after N tool call rounds.

    The tool callable should be invoked exactly N times, and urlopen should
    be called exactly N+1 times (N rounds + 1 final call where the loop
    breaks before executing the tool).
    """
    # 1. Set up registries
    model_registry = ModelRegistry()
    model_registry.register(
        ModelConfig(
            model_id="test-model",
            api_base="http://localhost:9999",
            model_name="test",
            api_protocol="openai",
        )
    )

    tool_registry = ToolRegistry()
    tool_call_count = 0

    def dummy_tool() -> str:
        nonlocal tool_call_count
        tool_call_count += 1
        return "tool_result"

    tool_config = ToolConfig(
        tool_id="dummy_tool",
        tool_type="function",
        name="dummy_tool",
        description="A dummy tool for testing",
        parameters={"type": "object", "properties": {}, "required": []},
    )
    tool_registry.register(tool_config, callable_fn=dummy_tool)

    # 2. Build mock response that always returns a function_call
    response_bytes = _make_openai_function_call_response("dummy_tool")

    urlopen_call_count = 0

    def mock_urlopen(request, **kwargs):
        nonlocal urlopen_call_count
        urlopen_call_count += 1
        mock_resp = MagicMock()
        mock_resp.read.return_value = response_bytes
        mock_resp.__enter__ = lambda s: s
        mock_resp.__exit__ = MagicMock(return_value=False)
        return mock_resp

    # 3. Run inference with max_tool_rounds=N
    runtime = Runtime(model_registry=model_registry, tool_registry=tool_registry)
    request = InferenceRequest(
        model_id="test-model",
        tool_ids=["dummy_tool"],
        text="hello",
        max_tool_rounds=max_rounds,
    )

    with patch("urllib.request.urlopen", side_effect=mock_urlopen):
        result = runtime.infer(request)

    # 4. Verify properties
    # The inference should complete successfully (not hang)
    assert result.success is True

    # The tool should have been called exactly N times
    assert tool_call_count == max_rounds, (
        f"Expected tool to be called {max_rounds} times, got {tool_call_count}"
    )

    # urlopen should be called N+1 times:
    # N rounds where tool executes + 1 final round where loop breaks
    assert urlopen_call_count == max_rounds + 1, (
        f"Expected urlopen called {max_rounds + 1} times, got {urlopen_call_count}"
    )

    # Conversation history should contain:
    # 1 user message + N * (assistant + tool) + 1 final assistant(note) = 2N + 2
    assert result.messages is not None
    expected_msg_count = 2 * max_rounds + 2
    assert len(result.messages) == expected_msg_count, (
        f"Expected {expected_msg_count} messages, got {len(result.messages)}"
    )

    # First message should be the user message
    assert result.messages[0].role == "user"
    assert result.messages[0].content == "hello"

    # Last message should be a plain assistant note (NOT a fabricated tool
    # reply) explaining that the max rounds limit was reached.
    last_msg = result.messages[-1]
    assert last_msg.role == "assistant", (
        f"Expected final assistant note, got role={last_msg.role!r}"
    )
    assert "maximum tool-call rounds" in (last_msg.content or "")
    # The pending tool_calls must be stripped so the history has no dangling
    # tool_calls (OpenAI/Anthropic reject an assistant message whose tool_calls
    # are never followed by tool results).
    assert last_msg.tool_calls is None

    # Verify the pattern: user, (assistant, tool) * N, assistant(note)
    for i in range(max_rounds):
        assistant_idx = 1 + 2 * i
        function_idx = 2 + 2 * i
        assert result.messages[assistant_idx].role == "assistant"
        assert result.messages[assistant_idx].tool_calls is not None
        assert result.messages[function_idx].role == "tool"
        assert result.messages[function_idx].name == "dummy_tool"


def test_normalize_tool_call_order_moves_misplaced_tool_messages() -> None:
    """_normalize_tool_call_order must move a tool message that references a
    LATER assistant(tool_calls) declaration to right after that assistant."""
    from runtime.runtime import _normalize_tool_call_order

    assistant_tc = Message(
        role="assistant",
        content="",
        tool_calls=[{"id": "call_ET", "name": "exec_cli", "arguments": "{}"}],
    )
    tool_error = Message(
        role="tool",
        name="exec_cli",
        tool_use_id="call_ET",
        content="Error: maximum tool-call rounds (200) reached.",
    )
    user = Message(role="user", content="继续")

    # Correctly ordered history stays untouched.
    ordered = [assistant_tc, tool_error, user]
    assert _normalize_tool_call_order(ordered) is ordered

    # Flipped [tool, assistant] order is reordered to [assistant, tool].
    flipped = [tool_error, assistant_tc, user]
    normalized = _normalize_tool_call_order(flipped)
    assert [m.role for m in normalized] == ["assistant", "tool", "user"]
    assert normalized[0].tool_calls[0]["id"] == "call_ET"
    assert normalized[1].tool_use_id == "call_ET"

    # Idempotent: applying again changes nothing.
    assert _normalize_tool_call_order(normalized) == normalized


def test_normalize_tool_call_order_multiple_misplaced_tools() -> None:
    """Multiple tool messages for the same later assistant are all moved after it."""
    from runtime.runtime import _normalize_tool_call_order

    assistant_tc = Message(
        role="assistant",
        content="",
        tool_calls=[
            {"id": "call_A", "name": "t1", "arguments": "{}"},
            {"id": "call_B", "name": "t2", "arguments": "{}"},
        ],
    )
    tool_a = Message(role="tool", name="t1", tool_use_id="call_A", content="r1")
    tool_b = Message(role="tool", name="t2", tool_use_id="call_B", content="r2")
    user = Message(role="user", content="next")

    flipped = [tool_b, user, tool_a, assistant_tc]
    normalized = _normalize_tool_call_order(flipped)
    roles = [m.role for m in normalized]
    assert roles == ["user", "assistant", "tool", "tool"]
    # Relative order of the two tool messages is preserved (r2 was first in
    # the original list, r1 second).
    assert [m.content for m in normalized if m.role == "tool"] == ["r2", "r1"]


# Feature: agent-service, Property 8: 工具分发与执行
"""Property-based test for tool dispatch and execution.

Verifies that after registering a function tool, when the model returns a
function_call response matching that tool, the Runtime successfully looks up
the tool, executes it, and the tool result appears in the conversation as a
function role message.
"""

# **Validates: Requirements 2.4, 4.3**

# Strategy: tool names must be valid identifiers (letters, digits, underscores)
_tool_name_st = st.text(
    alphabet=st.sampled_from("abcdefghijklmnopqrstuvwxyz0123456789_"),
    min_size=1,
    max_size=30,
).filter(lambda s: s[0].isalpha())

# Strategy: argument values (simple strings for tool arguments)
_arg_value_st = st.text(min_size=0, max_size=100)


def _make_openai_plain_text_response(content: str) -> bytes:
    """Build a fake OpenAI Chat Completions JSON response with plain text (no tool_call)."""
    return json.dumps({
        "id": "chatcmpl-final",
        "object": "chat.completion",
        "choices": [
            {
                "index": 0,
                "message": {
                    "role": "assistant",
                    "content": content,
                },
                "finish_reason": "stop",
            }
        ],
    }).encode("utf-8")


@given(
    tool_name=_tool_name_st,
    arg_value=_arg_value_st,
)
def test_tool_dispatch_and_execution(tool_name: str, arg_value: str) -> None:
    """For any registered tool with a matching function_call, Runtime
    successfully dispatches and executes it.

    Steps:
        1. Register a function tool with a random name in ToolRegistry
        2. Mock urlopen to return a function_call response for that tool on
           the first call, then a plain text response on the second call
        3. Run Runtime.infer() and verify:
           - The tool was found and executed (callable was invoked)
           - The tool result appears in conversation as a function role message
           - The inference completes successfully
    """
    # 1. Set up registries
    model_registry = ModelRegistry()
    model_registry.register(
        ModelConfig(
            model_id="test-model",
            api_base="http://localhost:9999",
            model_name="test",
            api_protocol="openai",
        )
    )

    tool_registry = ToolRegistry()
    tool_was_called = False
    received_arg = None

    def tool_fn(input_value: str = "") -> str:
        nonlocal tool_was_called, received_arg
        tool_was_called = True
        received_arg = input_value
        return f"result_for_{input_value}"

    tool_config = ToolConfig(
        tool_id=tool_name,
        tool_type="function",
        name=tool_name,
        description=f"Test tool {tool_name}",
        parameters={
            "type": "object",
            "properties": {
                "input_value": {"type": "string", "description": "input value"},
            },
            "required": [],
        },
    )
    tool_registry.register(tool_config, callable_fn=tool_fn)

    # 2. Build mock responses:
    #    First call -> function_call targeting our tool
    #    Second call -> plain text (no tool call, ends the loop)
    arguments_json = json.dumps({"input_value": arg_value})
    function_call_response = _make_openai_function_call_response(
        tool_name, arguments_json
    )
    plain_text_response = _make_openai_plain_text_response("done")

    call_index = 0

    def mock_urlopen(request, **kwargs):
        nonlocal call_index
        call_index += 1
        mock_resp = MagicMock()
        if call_index == 1:
            mock_resp.read.return_value = function_call_response
        else:
            mock_resp.read.return_value = plain_text_response
        mock_resp.__enter__ = lambda s: s
        mock_resp.__exit__ = MagicMock(return_value=False)
        return mock_resp

    # 3. Run inference
    runtime = Runtime(model_registry=model_registry, tool_registry=tool_registry)
    request = InferenceRequest(
        model_id="test-model",
        tool_ids=[tool_name],
        text="please call the tool",
    )

    with patch("urllib.request.urlopen", side_effect=mock_urlopen):
        result = runtime.infer(request)

    # 4. Verify properties

    # Inference completed successfully
    assert result.success is True, f"Inference failed: {result.error}"

    # The tool was found and executed
    assert tool_was_called is True, (
        f"Tool '{tool_name}' was not called — dispatch failed"
    )

    # The tool received the correct argument
    assert received_arg == arg_value, (
        f"Expected arg '{arg_value}', got '{received_arg}'"
    )

    # The conversation should contain a tool role message with the tool result
    function_messages = [
        m for m in result.messages if m.role == "tool"
    ]
    assert len(function_messages) >= 1, (
        "No function role message found in conversation"
    )

    # The function message should reference our tool by name
    fn_msg = function_messages[0]
    assert fn_msg.name == tool_name, (
        f"Expected function message name '{tool_name}', got '{fn_msg.name}'"
    )

    # The function message content should contain the tool's return value
    expected_result = f"result_for_{arg_value}"
    assert fn_msg.content == expected_result, (
        f"Expected tool result '{expected_result}', got '{fn_msg.content}'"
    )

    # urlopen was called exactly twice (function_call + final plain text)
    assert call_index == 2, (
        f"Expected 2 urlopen calls, got {call_index}"
    )

    # Conversation structure: user, assistant(function_call), function, assistant(done)
    assert len(result.messages) == 4, (
        f"Expected 4 messages, got {len(result.messages)}"
    )
    assert result.messages[0].role == "user"
    assert result.messages[1].role == "assistant"
    assert result.messages[1].tool_calls is not None
    assert result.messages[1].tool_calls[0]["name"] == tool_name
    assert result.messages[2].role == "tool"
    assert result.messages[3].role == "assistant"
    assert result.messages[3].tool_calls is None


# Feature: agent-service, Property 9: 工具错误处理
"""Property-based test for tool error handling.

Verifies three error scenarios:
(a) tool_name not in registry → result contains "not found"
(b) tool execution raises exception → result contains exception type and description
(c) HTTP call failure → InferenceResult has success=False and error_code set
"""

import urllib.error

# **Validates: Requirements 2.5, 2.6, 1.10, 3.9**


# --- Strategies ---

# Random tool names that are NOT registered (uppercase to avoid collision with registered tools)
_nonexistent_tool_name_st = st.text(
    alphabet=st.sampled_from("ABCDEFGHIJKLMNOPQRSTUVWXYZ"),
    min_size=1,
    max_size=30,
)

# Random exception messages
_exception_msg_st = st.text(min_size=1, max_size=100)

# Random HTTP error codes
_http_error_code_st = st.sampled_from([400, 401, 403, 404, 500, 502, 503])


def _setup_model_registry() -> ModelRegistry:
    """Create a ModelRegistry with a test model."""
    registry = ModelRegistry()
    registry.register(
        ModelConfig(
            model_id="test-model",
            api_base="http://localhost:9999",
            model_name="test",
            api_protocol="openai",
        )
    )
    return registry


# --- Scenario (a): tool_name not found ---


@given(bad_tool_name=_nonexistent_tool_name_st)
def test_tool_error_not_found(bad_tool_name: str) -> None:
    """When the model returns a function_call for a tool_name that does NOT
    exist in the ToolRegistry, the function role message should contain
    'not found'."""
    model_registry = _setup_model_registry()
    tool_registry = ToolRegistry()

    # Register a real tool so tool_ids is non-empty, but the model will
    # call a different (non-existent) tool name.
    real_tool = ToolConfig(
        tool_id="real_tool",
        tool_type="function",
        name="real_tool",
        description="A real tool",
        parameters={"type": "object", "properties": {}, "required": []},
    )
    tool_registry.register(real_tool, callable_fn=lambda: "ok")

    # First call: model returns function_call for the non-existent tool
    # Second call: model returns plain text (ends the loop)
    fc_response = _make_openai_function_call_response(bad_tool_name)
    plain_response = _make_openai_plain_text_response("done")
    call_idx = 0

    def mock_urlopen(request, **kwargs):
        nonlocal call_idx
        call_idx += 1
        mock_resp = MagicMock()
        mock_resp.read.return_value = fc_response if call_idx == 1 else plain_response
        mock_resp.__enter__ = lambda s: s
        mock_resp.__exit__ = MagicMock(return_value=False)
        return mock_resp

    runtime = Runtime(model_registry=model_registry, tool_registry=tool_registry)
    request = InferenceRequest(
        model_id="test-model",
        tool_ids=["real_tool"],
        text="hello",
    )

    with patch("urllib.request.urlopen", side_effect=mock_urlopen):
        result = runtime.infer(request)

    # The inference should still succeed (error is in the function message, not fatal)
    assert result.success is True

    # Find the tool role message for the bad tool
    fn_msgs = [m for m in result.messages if m.role == "tool" and m.name == bad_tool_name]
    assert len(fn_msgs) >= 1, f"No function message for '{bad_tool_name}'"
    assert "not found" in fn_msgs[0].content.lower(), (
        f"Expected 'not found' in function message, got: {fn_msgs[0].content}"
    )


# --- Scenario (b): tool throws exception ---


@given(exc_msg=_exception_msg_st)
def test_tool_error_exception(exc_msg: str) -> None:
    """When a registered tool raises an exception during execution, the
    function role message should contain the exception type name and
    description."""
    model_registry = _setup_model_registry()
    tool_registry = ToolRegistry()

    def failing_tool() -> str:
        raise ValueError(exc_msg)

    tool_config = ToolConfig(
        tool_id="failing_tool",
        tool_type="function",
        name="failing_tool",
        description="A tool that always fails",
        parameters={"type": "object", "properties": {}, "required": []},
    )
    tool_registry.register(tool_config, callable_fn=failing_tool)

    fc_response = _make_openai_function_call_response("failing_tool")
    plain_response = _make_openai_plain_text_response("done")
    call_idx = 0

    def mock_urlopen(request, **kwargs):
        nonlocal call_idx
        call_idx += 1
        mock_resp = MagicMock()
        mock_resp.read.return_value = fc_response if call_idx == 1 else plain_response
        mock_resp.__enter__ = lambda s: s
        mock_resp.__exit__ = MagicMock(return_value=False)
        return mock_resp

    runtime = Runtime(model_registry=model_registry, tool_registry=tool_registry)
    request = InferenceRequest(
        model_id="test-model",
        tool_ids=["failing_tool"],
        text="hello",
    )

    with patch("urllib.request.urlopen", side_effect=mock_urlopen):
        result = runtime.infer(request)

    assert result.success is True

    fn_msgs = [m for m in result.messages if m.role == "tool" and m.name == "failing_tool"]
    assert len(fn_msgs) >= 1, "No function message for 'failing_tool'"

    content = fn_msgs[0].content
    # Should contain the exception type name
    assert "ValueError" in content, (
        f"Expected 'ValueError' in function message, got: {content}"
    )
    # Should contain the exception description
    assert exc_msg in content, (
        f"Expected exception message '{exc_msg}' in function message, got: {content}"
    )


# --- Scenario (c): HTTP call failure ---


def test_infer_retries_transient_502_and_succeeds(monkeypatch) -> None:
    """Non-streaming inference retries a transient 502 at transport level."""
    import io
    import json
    import urllib.error
    from unittest.mock import MagicMock, patch

    model_registry = _setup_model_registry()
    runtime = Runtime(model_registry=model_registry, tool_registry=ToolRegistry())
    calls = 0
    response = json.dumps({
        "choices": [{"message": {"role": "assistant", "content": "ok"}}],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1},
    }).encode()

    def mock_urlopen(request, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise urllib.error.HTTPError(
                request.full_url, 502, "Bad Gateway", {}, io.BytesIO(b"temporary"),
            )
        mock_resp = MagicMock()
        mock_resp.read.return_value = response
        mock_resp.__enter__ = lambda s: s
        mock_resp.__exit__ = MagicMock(return_value=False)
        return mock_resp

    monkeypatch.setenv("MODEL_API_MAX_RETRIES", "2")
    monkeypatch.setenv("MODEL_API_RETRY_DELAY", "0")
    with patch("urllib.request.urlopen", side_effect=mock_urlopen):
        result = runtime.infer(InferenceRequest(model_id="test-model", text="hello"))

    assert calls == 2
    assert result.success is True
    assert result.messages[-1].content == "ok"


@given(http_code=_http_error_code_st)
def test_tool_error_http_failure(http_code: int) -> None:
    """When urllib.request.urlopen raises an HTTPError, the InferenceResult
    should have success=False and error_code set to the HTTP status code."""
    model_registry = _setup_model_registry()
    tool_registry = ToolRegistry()

    def mock_urlopen(request, **kwargs):
        raise urllib.error.HTTPError(
            url="http://localhost:9999/v1/chat/completions",
            code=http_code,
            msg="Simulated error",
            hdrs={},
            fp=io.BytesIO(b"error body"),
        )

    runtime = Runtime(model_registry=model_registry, tool_registry=tool_registry)
    request = InferenceRequest(
        model_id="test-model",
        text="hello",
    )

    with patch.dict("os.environ", {"MODEL_API_RETRY_DELAY": "0"}), \
         patch("urllib.request.urlopen", side_effect=mock_urlopen):
        result = runtime.infer(request)

    assert result.success is False, "Expected success=False for HTTP error"
    assert result.error_code is not None, "Expected error_code to be set"
    assert result.error_code == str(http_code), (
        f"Expected error_code '{http_code}', got '{result.error_code}'"
    )
    assert result.error is not None, "Expected error message to be set"


# Feature: agent-service, Property 16: 工具实例复用
"""Property-based test for tool instance reuse.

Verifies that for any tool_id, calling ToolRegistry.get_callable() multiple
times (simulating multiple inference sessions) always returns the same
callable object (same id()), confirming tool instance reuse.
"""

# **Validates: Requirements 5.6**


# Strategy: number of simulated inference sessions (2-10)
_session_count_st = st.integers(min_value=2, max_value=10)

# Strategy: tool_id strings
_tool_id_st = st.text(
    alphabet=st.sampled_from("abcdefghijklmnopqrstuvwxyz0123456789_"),
    min_size=1,
    max_size=30,
).filter(lambda s: s[0].isalpha())


@given(
    tool_id=_tool_id_st,
    num_sessions=_session_count_st,
)
def test_tool_instance_reuse_across_sessions(tool_id: str, num_sessions: int) -> None:
    """For any tool_id registered in ToolRegistry, get_callable() returns
    the same callable object (same id()) across multiple inference sessions.

    Steps:
        1. Register a function tool in ToolRegistry
        2. Call get_callable(tool_id) num_sessions times (simulating 2-10
           inference sessions)
        3. Verify all returned callables have the same id()
    """
    registry = ToolRegistry()

    def my_tool_fn(x: str = "") -> str:
        return f"result_{x}"

    tool_config = ToolConfig(
        tool_id=tool_id,
        tool_type="function",
        name=tool_id,
        description=f"Test tool {tool_id}",
        parameters={"type": "object", "properties": {}, "required": []},
    )
    registry.register(tool_config, callable_fn=my_tool_fn)

    # Simulate multiple inference sessions by calling get_callable repeatedly
    callables = [registry.get_callable(tool_id) for _ in range(num_sessions)]

    # All returned callables must be non-None
    for i, c in enumerate(callables):
        assert c is not None, (
            f"get_callable returned None on session {i} for tool_id='{tool_id}'"
        )

    # All returned callables must be the exact same object (same id())
    first_id = id(callables[0])
    for i, c in enumerate(callables[1:], start=1):
        assert id(c) == first_id, (
            f"Session {i}: get_callable returned a different object "
            f"(id={id(c)}) than session 0 (id={first_id}) for tool_id='{tool_id}'"
        )


# ------------------------------------------------------------------
# Tool execution guard (TOOL_EXEC_TIMEOUT)
# ------------------------------------------------------------------

def test_function_tool_hang_returns_timeout_error(monkeypatch) -> None:
    """A hung function tool must not block the caller: _execute_function_tool
    runs the callable on a daemon worker and returns an error after
    TOOL_EXEC_TIMEOUT instead of hanging (group-chat workers included)."""
    import time

    from runtime.models import ToolConfig
    from runtime.registry import ToolRegistry

    monkeypatch.setenv("TOOL_EXEC_TIMEOUT", "0.2")

    registry = ToolRegistry()

    def hung_fn(x: str = "") -> str:
        time.sleep(60)  # simulate a permanently stuck tool
        return f"never_{x}"

    tool_config = ToolConfig(
        tool_id="hung_tool",
        tool_type="function",
        name="hung_tool",
        description="A tool that hangs",
        parameters={"type": "object", "properties": {}, "required": []},
    )
    registry.register(tool_config, callable_fn=hung_fn)

    runtime = Runtime(model_registry=ModelRegistry(), tool_registry=registry)
    start = time.monotonic()
    result = runtime._execute_function_tool(tool_config, {"x": "hi"})
    elapsed = time.monotonic() - start

    assert "timed out" in result, result
    assert elapsed < 5, f"tool guard did not fire; took {elapsed:.1f}s"


def test_tool_exec_timeout_parsing(monkeypatch) -> None:
    """TOOL_EXEC_TIMEOUT parsing: default 200 s, invalid -> 200 s,
    empty / <= 0 -> guard disabled (None)."""
    from runtime.exec_policy import _get_tool_exec_timeout

    monkeypatch.delenv("TOOL_EXEC_TIMEOUT", raising=False)
    assert _get_tool_exec_timeout() == 200.0

    monkeypatch.setenv("TOOL_EXEC_TIMEOUT", "1.5")
    assert _get_tool_exec_timeout() == 1.5

    monkeypatch.setenv("TOOL_EXEC_TIMEOUT", "abc")
    assert _get_tool_exec_timeout() == 200.0

    monkeypatch.setenv("TOOL_EXEC_TIMEOUT", "")
    assert _get_tool_exec_timeout() is None

    monkeypatch.setenv("TOOL_EXEC_TIMEOUT", "0")
    assert _get_tool_exec_timeout() is None


def test_effective_tool_timeout_uses_argument_units_and_label(monkeypatch) -> None:
    from runtime.models import ToolConfig
    from runtime.exec_policy import _get_effective_tool_exec_timeout

    monkeypatch.setenv("TOOL_EXEC_TIMEOUT", "120")
    normal = ToolConfig("t", "function", "t", "", {})
    long_running = ToolConfig(
        "long", "function", "long", "", {}, labels=["long-execution"])

    assert _get_effective_tool_exec_timeout(normal, {}) == 120
    assert _get_effective_tool_exec_timeout(normal, {"timeout": 30}) == 150
    assert _get_effective_tool_exec_timeout(normal, {"timeout": 5000}) == 125
    assert _get_effective_tool_exec_timeout(normal, {"timeout": "10000"}) == 130
    assert _get_effective_tool_exec_timeout(normal, {"timeout": "bad"}) == 120
    assert _get_effective_tool_exec_timeout(long_running, {"timeout": 30}) == 24000

def test_function_tool_normal_call_with_guard_enabled(monkeypatch) -> None:
    """With the guard enabled, a normal fast tool still returns its result."""
    import time

    from runtime.models import ToolConfig
    from runtime.registry import ToolRegistry

    monkeypatch.setenv("TOOL_EXEC_TIMEOUT", "30")

    registry = ToolRegistry()

    def fast_fn(x: str = "") -> str:
        return f"ok_{x}"

    tool_config = ToolConfig(
        tool_id="fast_tool",
        tool_type="function",
        name="fast_tool",
        description="Fast tool",
        parameters={"type": "object", "properties": {}, "required": []},
    )
    registry.register(tool_config, callable_fn=fast_fn)

    runtime = Runtime(model_registry=ModelRegistry(), tool_registry=registry)
    start = time.monotonic()
    result = runtime._execute_function_tool(tool_config, {"x": "hi"})
    assert result == "ok_hi"
    assert time.monotonic() - start < 2


def test_function_tool_guard_disabled_still_runs_on_worker(monkeypatch) -> None:
    """TOOL_EXEC_TIMEOUT disabled still keeps callables off the inference thread."""
    from runtime.models import ToolConfig
    from runtime.registry import ToolRegistry

    monkeypatch.setenv("TOOL_EXEC_TIMEOUT", "")

    import threading

    registry = ToolRegistry()
    called: list = []
    caller_thread = threading.get_ident()
    worker_threads: list[int] = []

    def fast_fn(x: str = "") -> str:
        called.append(x)
        worker_threads.append(threading.get_ident())
        return f"ok_{x}"

    tool_config = ToolConfig(
        tool_id="fast_tool_inline",
        tool_type="function",
        name="fast_tool_inline",
        description="Fast tool",
        parameters={"type": "object", "properties": {}, "required": []},
    )
    registry.register(tool_config, callable_fn=fast_fn)

    runtime = Runtime(model_registry=ModelRegistry(), tool_registry=registry)
    result = runtime._execute_function_tool(tool_config, {"x": "hi"})
    assert result == "ok_hi"
    assert called == ["hi"]
    assert worker_threads and worker_threads[0] != caller_thread


@pytest.mark.parametrize(
    "cpu_count, expected",
    [(None, 1), (0, 1), (1, 1), (2, 1), (3, 1), (4, 2), (6, 3), (7, 3), (8, 4), (64, 4)],
)
def test_tool_exec_workers_cpu_default(monkeypatch, cpu_count, expected) -> None:
    from runtime.exec_policy import _get_tool_exec_workers

    monkeypatch.delenv("TOOL_EXEC_WORKERS", raising=False)
    monkeypatch.setattr("runtime.runtime.os.cpu_count", lambda: cpu_count)
    assert _get_tool_exec_workers() == expected


@pytest.mark.parametrize("raw", ["bad", "", " ", "0", "-2", "1.5"])
def test_tool_exec_workers_invalid_uses_cpu_default(monkeypatch, raw) -> None:
    from runtime.exec_policy import _get_tool_exec_workers

    monkeypatch.setattr("runtime.runtime.os.cpu_count", lambda: 6)
    monkeypatch.setenv("TOOL_EXEC_WORKERS", raw)
    assert _get_tool_exec_workers() == 3


@pytest.mark.parametrize("raw, expected", [("1", 1), ("4", 4), ("8", 8), (" 2 ", 2)])
def test_tool_exec_workers_explicit_override(monkeypatch, raw, expected) -> None:
    from runtime.exec_policy import _get_tool_exec_workers

    monkeypatch.setattr("runtime.runtime.os.cpu_count", lambda: 6)
    monkeypatch.setenv("TOOL_EXEC_WORKERS", raw)
    assert _get_tool_exec_workers() == expected


def test_function_tool_round_workers_one_preserves_serial_execution(monkeypatch) -> None:
    import threading
    import time

    from runtime.models import ToolConfig
    from runtime.registry import ToolRegistry

    monkeypatch.setenv("TOOL_EXEC_WORKERS", "1")
    monkeypatch.setenv("TOOL_EXEC_TIMEOUT", "5")

    registry = ToolRegistry()
    active = 0
    peak_active = 0
    lock = threading.Lock()
    configs = []

    def make_tool(name: str):
        config = ToolConfig(
            tool_id=name,
            tool_type="function",
            name=name,
            description=name,
            parameters={"type": "object", "properties": {}},
        )

        def callable_fn():
            nonlocal active, peak_active
            with lock:
                active += 1
                peak_active = max(peak_active, active)
            time.sleep(0.03)
            with lock:
                active -= 1
            return name

        registry.register(config, callable_fn=callable_fn)
        configs.append(config)

    make_tool("tool_a")
    make_tool("tool_b")
    runtime = Runtime(model_registry=ModelRegistry(), tool_registry=registry)
    messages = list(runtime._execute_tool_call_round(
        [
            {"id": "call-a", "name": "tool_a", "arguments": "{}"},
            {"id": "call-b", "name": "tool_b", "arguments": "{}"},
        ],
        configs,
        timestamp=False,
    ))

    assert peak_active == 1
    assert [message.tool_use_id for message in messages] == ["call-a", "call-b"]
    assert all(message.started_at for message in messages)
    assert messages[0].started_at < messages[1].started_at


def test_function_tool_started_at_is_captured_inside_worker(monkeypatch) -> None:
    import datetime
    import threading
    import time

    from runtime.models import ToolConfig
    from runtime.registry import ToolRegistry

    monkeypatch.setenv("TOOL_EXEC_WORKERS", "1")
    monkeypatch.setenv("TOOL_EXEC_TIMEOUT", "5")

    registry = ToolRegistry()
    config = ToolConfig(
        tool_id="worker_started_at",
        tool_type="function",
        name="worker_started_at",
        description="worker start timestamp",
        parameters={"type": "object", "properties": {}},
    )
    callable_started = {}

    def callable_fn():
        callable_started["at"] = datetime.datetime.now()
        callable_started["thread"] = threading.get_ident()
        time.sleep(0.01)
        return "ok"

    registry.register(config, callable_fn=callable_fn)
    runtime = Runtime(model_registry=ModelRegistry(), tool_registry=registry)
    caller_thread = threading.get_ident()

    message = list(runtime._execute_tool_call_round(
        [{"id": "call-worker", "name": config.name, "arguments": "{}"}],
        [config],
        timestamp=True,
    ))[0]

    recorded = datetime.datetime.fromisoformat(message.started_at)
    assert callable_started["thread"] != caller_thread
    assert abs((callable_started["at"] - recorded).total_seconds()) < 0.05
    assert datetime.datetime.fromisoformat(message.timestamp) >= recorded


def test_function_tool_round_runs_concurrently_and_keeps_context(monkeypatch) -> None:
    import threading
    import time

    from runtime.common import _thread_local, clear_request_context, set_request_context
    from runtime.models import ToolConfig
    from runtime.registry import ToolRegistry

    monkeypatch.setenv("TOOL_EXEC_WORKERS", "2")
    monkeypatch.setenv("TOOL_EXEC_TIMEOUT", "5")

    registry = ToolRegistry()
    barrier = threading.Barrier(2)
    configs = []

    def make_tool(name: str):
        config = ToolConfig(
            tool_id=name,
            tool_type="function",
            name=name,
            description=name,
            parameters={"type": "object", "properties": {}},
        )

        def callable_fn():
            barrier.wait(timeout=1)
            time.sleep(0.05)
            return (
                f"{getattr(_thread_local, 'session_id', None)}:"
                f"{getattr(_thread_local, 'tool_use_id', None)}"
            )

        registry.register(config, callable_fn=callable_fn)
        configs.append(config)

    make_tool("tool_a")
    make_tool("tool_b")
    runtime = Runtime(model_registry=ModelRegistry(), tool_registry=registry)
    set_request_context(session_id="parallel-session")
    try:
        start = time.monotonic()
        messages = list(runtime._execute_tool_call_round(
            [
                {"id": "call-a", "name": "tool_a", "arguments": "{}"},
                {"id": "call-b", "name": "tool_b", "arguments": "{}"},
            ],
            configs,
            timestamp=False,
        ))
        elapsed = time.monotonic() - start
    finally:
        clear_request_context(["session_id"])

    assert elapsed < 0.8
    assert {message.tool_use_id for message in messages} == {"call-a", "call-b"}
    assert {message.content for message in messages} == {
        "parallel-session:call-a",
        "parallel-session:call-b",
    }


def test_function_tool_round_timeout_does_not_starve_later_calls(monkeypatch) -> None:
    import time

    from runtime.models import ToolConfig
    from runtime.registry import ToolRegistry

    monkeypatch.setenv("TOOL_EXEC_WORKERS", "1")
    monkeypatch.setenv("TOOL_EXEC_TIMEOUT", "0.1")

    registry = ToolRegistry()
    configs = []

    hung_config = ToolConfig(
        tool_id="hung_first",
        tool_type="function",
        name="hung_first",
        description="hung",
        parameters={"type": "object", "properties": {}},
    )
    fast_config = ToolConfig(
        tool_id="fast_second",
        tool_type="function",
        name="fast_second",
        description="fast",
        parameters={"type": "object", "properties": {}},
    )
    registry.register(
        hung_config,
        callable_fn=lambda: (time.sleep(1), "late")[1],
    )
    registry.register(fast_config, callable_fn=lambda: "fast")
    configs.extend([hung_config, fast_config])

    runtime = Runtime(model_registry=ModelRegistry(), tool_registry=registry)
    start = time.monotonic()
    messages = list(runtime._execute_tool_call_round(
        [
            {"id": "call-hung", "name": "hung_first", "arguments": "{}"},
            {"id": "call-fast", "name": "fast_second", "arguments": "{}"},
        ],
        configs,
        timestamp=False,
    ))
    elapsed = time.monotonic() - start

    assert elapsed < 0.7
    assert "timed out" in messages[0].content
    assert messages[1].content == "fast"


def test_function_tool_round_emits_final_results_in_declaration_order(monkeypatch) -> None:
    import time

    from runtime.models import ToolConfig
    from runtime.registry import ToolRegistry

    monkeypatch.setenv("TOOL_EXEC_WORKERS", "2")
    monkeypatch.setenv("TOOL_EXEC_TIMEOUT", "5")

    registry = ToolRegistry()
    configs = []

    def make_tool(name: str, delay: float):
        config = ToolConfig(
            tool_id=name,
            tool_type="function",
            name=name,
            description=name,
            parameters={"type": "object", "properties": {}},
        )

        def callable_fn():
            time.sleep(delay)
            return name

        registry.register(config, callable_fn=callable_fn)
        configs.append(config)

    make_tool("slow_first", 0.08)
    make_tool("fast_second", 0.01)
    runtime = Runtime(model_registry=ModelRegistry(), tool_registry=registry)
    messages = list(runtime._execute_tool_call_round(
        [
            {"id": "call-first", "name": "slow_first", "arguments": "{}"},
            {"id": "call-second", "name": "fast_second", "arguments": "{}"},
        ],
        configs,
        timestamp=True,
    ))

    assert [message.tool_use_id for message in messages] == [
        "call-first", "call-second",
    ]


# ------------------------------------------------------------------
# 场景化回归测试：工具调用必须继承请求线程的会话上下文
# ------------------------------------------------------------------
# 背景：TOOL_EXEC_TIMEOUT guard 默认启用，function 工具会在独立 worker
# 线程执行。`threading.local` 是线程隔离的 —— worker 线程若没有重放请求线程
# 的会话上下文（session_id / session_dir / workspace），exec_cli 会拿不到
# session_id 从而每次新建 shell，write_file 的 journal 会退化为 stateless，
# exec_shell 会在错误的目录执行。这些测试按"真实请求"复刻 server.py 的处理
# 流程（先 set_request_context，再走 Runtime 执行工具），而不是只测函数内部
# 机制，因此能真正捕获此类回归。

import json
import os

import pytest

import runtime.builtin_tools as _bt


def _set_session_context(session_id: str, workspace: str, session_dir: str) -> None:
    """复刻 runtime/server.py 在处理推理请求前设置的请求上下文。"""
    from runtime.common import set_request_context

    set_request_context(
        session_id=session_id,
        session_dir=session_dir,
        workspace=workspace,
        user_message_timestamp="2025-06-01T12:00:00Z",
        depth=0,
        tool_scope=[],
    )


def _clear_session_context() -> None:
    from runtime.common import clear_request_context

    clear_request_context([
        "session_id", "session_dir", "workspace", "user_message_timestamp",
        "depth", "tool_scope",
    ])


@pytest.fixture
def session_ctx(tmp_path):
    """构造一个真实的会话上下文并保证测试后清理，返回 (workspace, session_dir)。"""
    workspace = str(tmp_path / "workspace")
    session_dir = str(tmp_path / "chat_data" / "sess-1")
    os.makedirs(workspace, exist_ok=True)
    os.makedirs(session_dir, exist_ok=True)
    _set_session_context("sess-1", workspace, session_dir)
    try:
        yield workspace, session_dir
    finally:
        _clear_session_context()


def test_exec_cli_reuses_persistent_terminal_across_calls(monkeypatch, session_ctx):
    """实际场景：同一会话内连续调用 exec_cli 必须复用同一个持久终端。

    复刻 server 请求上下文后，通过 Runtime 连续执行 exec_cli 两次。guard
    启用（worker 线程执行）时，若 worker 丢失 session_id，_exec_cli 会绕过
    get_or_create_terminal 走 subprocess 兜底 —— 每次都新建一个 shell
    （即本回归）。测试断言持久终端路径被命中且只创建一次（第二次复用）。
    """
    from runtime.builtin_tools import CLI_TOOL_CONFIG, _exec_cli
    from runtime.registry import ModelRegistry, ToolRegistry
    from runtime.runtime import Runtime

    workspace, _session_dir = session_ctx
    monkeypatch.setenv("TOOL_EXEC_TIMEOUT", "30")  # 强制走 worker 线程路径

    looked_up_sessions: list = []   # get_or_create_terminal 收到的 session_id
    created_sessions: list = []     # 首次创建的终端

    def fake_get_or_create_terminal(sid, cols=80, rows=24):
        looked_up_sessions.append(sid)
        if sid not in created_sessions:
            created_sessions.append(sid)
        return {"session_id": sid, "fake": True}

    def fake_execute_command(sid, command, timeout=300, **kwargs):
        looked_up_sessions.append(sid)
        return {"stdout": "fake-terminal-output", "completion": "pattern",
                "pattern_source": "auto", "pattern": "^user@host",
                "pattern_miss": False, "status": "ok"}

    # 兜底 subprocess 路径绝不应被触发：worker 丢失 session_id 时会走到这里
    def boom_run(*args, **kwargs):
        raise AssertionError(
            "exec_cli 走了 subprocess 兜底：worker 线程丢失了会话上下文，"
            "持久终端未被复用")

    import runtime.builtin_tools_misc as _bt_misc

    monkeypatch.setattr(_bt_misc, "get_or_create_terminal", fake_get_or_create_terminal)
    monkeypatch.setattr(_bt_misc, "execute_command_in_terminal", fake_execute_command)
    monkeypatch.setattr(_bt.subprocess, "run", boom_run)

    registry = ToolRegistry()
    registry.register(CLI_TOOL_CONFIG, callable_fn=_exec_cli)
    runtime = Runtime(model_registry=ModelRegistry(), tool_registry=registry)

    for _ in range(2):
        result = runtime._execute_function_tool(
            CLI_TOOL_CONFIG, {"command": "echo hi"})
        assert result == "fake-terminal-output", result

    assert looked_up_sessions.count("sess-1") >= 2, (
        f"exec_cli 未通过 session_id 定位持久终端: {looked_up_sessions!r}")
    assert created_sessions == ["sess-1"], (
        f"持久终端未按会话复用，每次调用都新建: {created_sessions!r}")


# ------------------------------------------------------------------
# exec_cli 默认 prompt_pattern：从 shell 自身提示符派生 user@hostname
# ------------------------------------------------------------------
# 持久 PTY shell（默认 bash/zsh/fish PS1）在启动和每条命令结束后都会打印
# 形如 ``user@hostname:/path$ `` 的提示符。exec_cli 在调用方未显式传
# prompt_pattern 时，从终端 output_buffer 派生 ``^user@host`` 作为默认完成
# 信号（"命令结束、shell 回到提示符"），比纯静默等待更精确；自定义提示符
# （无 user@host 标记）或 PowerShell 派生为空串，退回静默完成。

def _fake_terminal(output: str = "") -> dict:
    """构造带 output_buffer / buffer_lock 的假持久终端 terminal_info。"""
    import threading
    return {
        "session_id": "sess-p-1",
        "output_buffer": [output] if output else [],
        "buffer_lock": threading.Lock(),
    }


def test_derive_prompt_pattern_from_default_shell_prompt():
    """默认 bash 提示符（含 ANSI 转义 / OSC 标题）可派生出 ^user@host。"""
    import runtime.builtin_tools_misc as m
    raw = "\r\n\x1b[?2004h\x1b]0;alice@hostbox: /work\x07alice@hostbox:/work$ "
    ti = _fake_terminal(raw)
    pattern = m._derive_prompt_pattern(ti)
    assert pattern == "^alice@hostbox"
    assert ti["prompt_pattern"] == "^alice@hostbox"


def test_derive_prompt_pattern_custom_prompt_without_marker():
    """无 user@hostname 标记的自定义提示符派生为空串并缓存空串（后续不再等待）。"""
    import runtime.builtin_tools_misc as m
    ti = _fake_terminal("➜ ~ git:(main) ✗ ")
    pattern = m._derive_prompt_pattern(ti)
    assert pattern == ""
    assert ti.get("prompt_pattern") == ""


def test_derive_prompt_pattern_no_output_is_not_cached():
    """缓冲为空（shell 尚未启动）：返回空串但不缓存，下次调用可重试派生。"""
    import runtime.builtin_tools_misc as m
    ti = _fake_terminal("")
    pattern = m._derive_prompt_pattern(ti, max_wait_ms=150)
    assert pattern == ""
    assert "prompt_pattern" not in ti
    # 提示符晚到后重试即可正常派生
    with ti["buffer_lock"]:
        ti["output_buffer"].append("bob@box:~$ ")
    assert m._derive_prompt_pattern(ti, max_wait_ms=150) == "^bob@box"


def test_derive_prompt_pattern_cached_result_is_reused():
    """派生结果按终端缓存：后续即使缓冲变化也直接复用。"""
    import runtime.builtin_tools_misc as m
    ti = _fake_terminal("carol@dev:/x$ ")
    assert m._derive_prompt_pattern(ti) == "^carol@dev"
    with ti["buffer_lock"]:
        ti["output_buffer"].clear()
    assert m._derive_prompt_pattern(ti) == "^carol@dev"


def test_find_prompt_marker_takes_newest_line():
    """标记取自最新的提示行，而不是较早的输出行（如邮件地址）。"""
    import runtime.builtin_tools_misc as m
    text = "old output dave@mail.example.com\nroot@cc:/tmp# "
    assert m._find_prompt_marker(text) == "root@cc"


def test_exec_cli_passes_prompt_pattern_through_to_terminal_path(monkeypatch, session_ctx):
    """入口不推导 prompt_pattern：空串原样交给终端路径按“当前界面”逐次判定
    （shell → python3 里的 ">>>" → exit 后回到 shell）；显式 pattern 原样透传。

    旧实现在入口推导一次并永久缓存到 terminal_info，嵌套程序里每一步都退化成
    空闲等待（实测 1058ms/步 vs 53ms/步）。另外入口必须把 dict 结果渲染成文本，
    pattern_miss 等状态要能被调用方看见。
    """
    import runtime.builtin_tools_misc as _bt_misc

    ti = _fake_terminal("root@cc:/tmp# ")
    captured: dict = {}

    def fake_get_or_create_terminal(sid, cols=80, rows=24):
        return ti

    def fake_execute_command(sid, command, timeout=1000,
                             prompt_pattern="", read_after_delay=0,
                             extra_env=""):
        captured.update(timeout=timeout, prompt_pattern=prompt_pattern,
                        command=command, extra_env=extra_env)
        return {"stdout": "ok", "completion": "pattern", "status": "ok",
                "pattern": prompt_pattern,
                "pattern_source": "explicit" if prompt_pattern else "auto",
                "pattern_miss": False}

    monkeypatch.setattr(_bt_misc, "get_or_create_terminal", fake_get_or_create_terminal)
    monkeypatch.setattr(_bt_misc, "execute_command_in_terminal", fake_execute_command)

    assert _bt_misc._exec_cli(command="echo hi", prompt_pattern="") == "ok"
    assert captured["prompt_pattern"] == "", "入口不应再自行推导 prompt_pattern"

    # 显式 prompt_pattern 优先，原样透传
    _bt_misc._exec_cli(command="echo hi", prompt_pattern="MY-RE")
    assert captured["prompt_pattern"] == "MY-RE"

    # 空命令（进度读取）同样不推导
    _bt_misc._exec_cli(command="", prompt_pattern="")
    assert captured["prompt_pattern"] == ""

    # extra_env 透传给终端路径（常驻 shell 里只补差异）
    _bt_misc._exec_cli(command="echo hi", extra_env="FOO=bar")
    assert captured["extra_env"] == "FOO=bar"

    # 错误 pattern 必须让调用方看出来：否则它每步静默烧掉一个 timeout
    def fake_miss(sid, command, **kwargs):
        return {"stdout": "hi", "completion": "idle", "status": "ok",
                "pattern": "nope", "pattern_source": "explicit",
                "pattern_miss": True}

    monkeypatch.setattr(_bt_misc, "execute_command_in_terminal", fake_miss)
    rendered = _bt_misc._exec_cli(command="echo hi", prompt_pattern="nope")
    assert "hi" in rendered and "pattern_miss=true" in rendered, repr(rendered)


def test_unix_pty_single_reader_fans_out_to_browser_and_buffer(monkeypatch):
    """回归：Unix 终端的 PTY 输出必须由*一个* reader 扇出。

    旧实现里 `get_or_create_terminal` 起了一个常驻 reader，而每次 WebSocket
    attach 又新建一个 reader，两者对同一个 `master_fd` 竞争 `os.read()`：
    谁抢到某个 chunk，谁就消费掉它 —— 常驻 reader 只写 `output_buffer`、
    attach reader 才发给浏览器，于是浏览器只看到最初几个突发、之后输出被吞。
    这里验证常驻 reader 会把同一段输出同时发给 attach 的 send_output 与
    exec_cli 依赖的 output_buffer。
    """
    import sys
    import time

    if sys.platform == "win32":
        pytest.skip("unix PTY path")

    from runtime import terminal_hub as ss

    fake_fd = 987654
    chunks = [b"hello-from-pty\r\n", b""]  # b"" -> EOF，reader 自行退出

    monkeypatch.setattr(ss.pty, "fork", lambda: (4242, fake_fd))
    monkeypatch.setattr(ss.os, "read", lambda fd, n: chunks.pop(0) if chunks else b"")
    monkeypatch.setattr(ss.select, "select", lambda r, w, x, t: (list(r), [], []))

    collected: list = []
    info = ss.get_or_create_terminal(
        "single-reader", cols=80, rows=24,
        send_output=lambda data: collected.append(data))
    try:
        assert info is not None
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and not collected:
            time.sleep(0.02)
        assert "".join(collected) == "hello-from-pty\r\n"
        assert "".join(info["output_buffer"]) == "hello-from-pty\r\n"
    finally:
        monkeypatch.setattr(ss.os, "kill", lambda *a, **k: None)
        ss.unregister_terminal_session("single-reader:auto")


def test_terminal_attach_does_not_start_second_reader(monkeypatch):
    """回归：终端 attach 只重绑输出回调，不再新建 PTY 读取线程。

    两个 reader 竞争 `master_fd` 是上面输出被吞的根因。多路复用后 attach 就是
    对同一个 terminal 再调一次 `get_or_create_terminal`：常驻 reader 只在创建
    时起一次，attach 只换 `send_output`（`handler_base._handle_terminal_mux_ws`
    的 attach 分支不再自己起线程）。
    """
    import sys

    if sys.platform == "win32":
        pytest.skip("unix PTY path")

    from runtime import terminal_hub as ss

    fake_fd = 987655
    chunks = [b""]  # 常驻 reader 立即 EOF，避免遗留线程

    monkeypatch.setattr(ss.pty, "fork", lambda: (4243, fake_fd))
    monkeypatch.setattr(ss.os, "read", lambda fd, n: chunks.pop(0) if chunks else b"")
    monkeypatch.setattr(ss.select, "select", lambda r, w, x, t: (list(r), [], []))
    monkeypatch.setattr(ss.os, "kill", lambda *a, **k: None)

    started: list = []

    class _RecordingThread:
        def __init__(self, target=None, daemon=None, name=None):
            self._target = target
        def start(self):
            started.append(self._target)

    monkeypatch.setattr(ss.threading, "Thread", _RecordingThread)
    try:
        first = ss.get_or_create_terminal(
            "attach-once", cols=80, rows=24,
            send_output=lambda data, _t="attach-once:auto": None,
        )
        assert first is not None
        assert len(started) == 1, f"创建 PTY 时应只起一个常驻 reader: {started!r}"

        # attach：同一个 terminal 再来一次（第二个 tab / 重连），只重绑回调
        started.clear()
        second = ss.get_or_create_terminal(
            "attach-once", cols=100, rows=30,
            send_output=lambda data, _t="attach-once:auto": None,
        )
        assert second is not None
        assert second is first
        assert second["pid"] == first["pid"]
    finally:
        ss.unregister_terminal_session("attach-once:auto")

    assert started == [], f"attach 不应新建 PTY 读取线程: {started!r}"


# ---------------------------------------------------------------------------
# exec_cli：一个持久终端上的并发调用必须串行、且输出按调用归属
#
# 现场事故（session 261102_211147）：同一轮并发下发 nvidia-smi 与 lspci 两个
# exec_cli 调用，共享的 output_buffer 被“先到先取走”地 drain：一个调用返回了
# 另一个调用的屏幕输出，被抢走输出的调用 collected 永远为空，idle 完成条件
# （collected or not command）永不触发，只能挂到 TOOL_EXEC_TIMEOUT（215s）；
# 而这条被 guard 放弃的 daemon worker 仍在 drain 同一个 buffer，于是同一
# session 之后的每个 exec_cli 调用都被“饿死”（dmesg 220s）。
# 修复：终端级 FIFO 队列（一个 PTY 只跑一条前台命令）+ 按游标读取输出
# （读取不再清空共享 buffer）+ 可中断（abort hook，超时/用户中断都不再留毒）。
# ---------------------------------------------------------------------------

def _open_real_terminal(session_id: str) -> dict:
    """创建真实持久 PTY 终端（仅 Unix；共享 read_pty -> output_buffer 路径）。"""
    import sys as _sys

    if _sys.platform == "win32":
        pytest.skip("unix PTY path")
    from runtime import terminal_hub as ss

    info = ss.get_or_create_terminal(session_id, cols=100, rows=30)
    assert info is not None, "无法创建持久终端"
    return info


def _close_real_terminal(session_id: str) -> None:
    from runtime import terminal_hub as ss

    ss.unregister_terminal_session(f"{session_id}:auto")


def _run_cli(session_id: str, command: str, *, tool_use_id: str = "",
             timeout: int = 3000, prompt_pattern: str = "",
             extra_env: str = "") -> str:
    """在“本次调用”的线程里执行 exec_cli 终端路径（worker 线程各自带上下文）。

    返回调用方看到的文本（渲染后的结果）。需要断言完成判定 / 终端状态等
    结构化字段时用 ``_cli``，它返回原始 dict。
    """
    from runtime.builtin_tools_misc import _render_exec_cli_result

    return _render_exec_cli_result(
        _cli(session_id, command, tool_use_id=tool_use_id, timeout=timeout,
             prompt_pattern=prompt_pattern, extra_env=extra_env))


def _cli(session_id: str, command: str, *, tool_use_id: str = "",
         timeout: int = 3000, prompt_pattern: str = "",
         extra_env: str = "") -> dict:
    """同上，但返回结构化结果（completion / pattern / rebuilt ...）。"""
    from runtime.builtin_tools_misc import execute_command_in_terminal
    from runtime.common import set_request_context

    set_request_context(session_id=session_id, tool_use_id=tool_use_id)
    return execute_command_in_terminal(
        session_id, command, timeout=timeout, prompt_pattern=prompt_pattern,
        extra_env=extra_env)


def _warm_terminal(session_id: str) -> str:
    """等 shell 打印出提示符，并派生出默认 prompt_pattern。"""
    import runtime.builtin_tools_misc as m
    from runtime import terminal_hub as ss

    _run_cli(session_id, "true", timeout=2000)
    terminal_info = ss.get_terminal_for_session(session_id)
    return m._derive_prompt_pattern(terminal_info) or ""


def test_terminal_buffer_reads_use_cursors_and_do_not_consume(monkeypatch):
    """回归：读取终端输出不得清空共享 buffer（游标只取自己之后的内容）。

    旧实现 _drain_terminal_buffer 会 join+clear，两个并发收集者里谁先轮询谁
    就把对方的字节吃掉；改成游标后每个读取者只看到自己起点之后的 chunk，
    进度读取（空 command）也不再摧毁正在收集的那条调用的输出。
    """
    import runtime.builtin_tools_misc as m
    from runtime.terminal_hub import (
    append_terminal_output,
    take_terminal_output,
    terminal_buffer_end,
)

    ti = _fake_terminal("")

    # 调用 A 取得游标 -> A 自己的输出 -> 调用 B 取得游标 -> B 自己的输出
    cursor_a = terminal_buffer_end(ti)
    append_terminal_output(ti, "A-echo\r\n")
    append_terminal_output(ti, "A-out\r\n")
    cursor_b = terminal_buffer_end(ti)
    append_terminal_output(ti, "B-echo\r\n")
    append_terminal_output(ti, "B-out\r\n")

    text_a, cursor_a = take_terminal_output(ti, cursor_a)
    text_b, cursor_b = take_terminal_output(ti, cursor_b)
    assert "A-echo" in text_a and "A-out" in text_a, repr(text_a)
    # B 的游标是它自己起点之后的内容：A 的字节不会被算到 B 头上，也不会被抢走
    assert text_b == "B-echo\r\nB-out\r\n", repr(text_b)
    # 重复读取同一游标是幂等的（不会把已经取过的内容再吞一次）
    again, _ = take_terminal_output(ti, cursor_b)
    assert again == "", repr(again)

    # 进度读取（空 command）不摧毁 buffer：尚未取完的一方仍能取到自己的字节
    late_collector_cursor = terminal_buffer_end(ti) - 2   # 从 "B-echo" 之前起算
    from runtime.builtin_tools_misc import _drain_terminal_buffer

    assert "A-out" in _drain_terminal_buffer(ti)
    text_late, _ = take_terminal_output(ti, late_collector_cursor)
    assert text_late == "B-echo\r\nB-out\r\n", repr(text_late)


def test_terminal_buffer_trim_keeps_cursors_aligned(monkeypatch):
    """无人读取的 buffer 会无界增长：从头裁剪时游标语义必须仍然成立。

    旧实现靠调用方 clear() 释放内存，代价是摧毁其它调用尚未取走的输出。
    改成只从头裁剪后，output_base 记录“列表第一个 chunk 的绝对序号”，
    落后于 base 的旧游标被夹到 base（只丢最旧的部分），当前游标不受影响。
    """
    from runtime.terminal_hub import (
    append_terminal_output,
    take_terminal_output,
    terminal_buffer_end,
)

    monkeypatch.setenv("TERMINAL_BUFFER_MAX_CHUNKS", "4")
    ti = _fake_terminal("")
    for i in range(10):
        append_terminal_output(ti, f"c{i}\n")

    assert ti["output_buffer"] == ["c6\n", "c7\n", "c8\n", "c9\n"], (
        ti["output_buffer"])
    assert ti["output_base"] == 6 and terminal_buffer_end(ti) == 10

    # 落后于裁剪点的游标：只丢最旧的部分，不会读到错位的内容
    stale, cursor = take_terminal_output(ti, 0)
    assert stale == "c6\nc7\nc8\nc9\n", repr(stale)
    # 未落后的游标不受裁剪影响
    append_terminal_output(ti, "c10\n")
    fresh, _ = take_terminal_output(ti, cursor)
    assert fresh == "c10\n", repr(fresh)


def test_exec_cli_concurrent_calls_return_their_own_output():
    """回归（事故本体）：同一终端上并发的两个 exec_cli 调用不得互拿输出。

    复刻 nvidia-smi / lspci 并发场景：两个调用同时下发，旧实现里第一个结果
    包含两条命令的全部屏幕输出、第二个调用 215s 超时。现在两个调用各返回
    自己的输出，且都不含对方的 marker。
    """
    import threading
    sid = "cli-concurrent"
    _open_real_terminal(sid)
    try:
        pattern = _warm_terminal(sid)
        results: dict = {}
        threads = [
            threading.Thread(
                target=lambda k=k, cmd=cmd: results.__setitem__(
                    k, _run_cli(sid, cmd, tool_use_id=f"call-{k}",
                                prompt_pattern=pattern)),
                name=f"cli-{k}",
            )
            for k, cmd in (("a", "echo AAA-OUT; seq 1 30"),
                           ("b", "echo BBB-OUT; seq 40 70"))
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
        assert all(not t.is_alive() for t in threads), "exec_cli 调用未返回"

        a, b = results["a"], results["b"]
        assert "AAA-OUT" in a and "30" in a, repr(a)
        assert "BBB-OUT" in b and "70" in b, repr(b)
        assert "BBB-OUT" not in a and "AAA-OUT" not in b, (
            f"输出串到了别的调用里: a={a!r} b={b!r}")
    finally:
        _close_real_terminal(sid)


def test_exec_cli_call_on_busy_terminal_waits_its_turn():
    """一个 PTY 只跑一条前台命令：终端忙时后来的调用排队，而不是交错执行。"""
    import threading
    import time
    sid = "cli-queue"
    _open_real_terminal(sid)
    try:
        pattern = _warm_terminal(sid)
        results: dict = {}

        def launch(key: str, cmd: str) -> None:
            t = threading.Thread(
                target=lambda: results.__setitem__(
                    key, _run_cli(sid, cmd, tool_use_id=f"call-{key}",
                                  timeout=8000, prompt_pattern=pattern)),
                name=f"cli-{key}")
            t.start()
            results.setdefault(f"{key}_thread", t)

        start = time.monotonic()
        launch("slow", "sleep 0.6; echo SLOW-MARK")
        time.sleep(0.2)
        launch("fast", "echo FAST-MARK")
        from runtime import terminal_hub as ss
        status = ss.get_terminal_for_session(sid)["command_queue"].status()
        assert status["busy"], "终端持有者未登记，队列无法串行化"
        for key in ("slow", "fast"):
            results[f"{key}_thread"].join(30)
        elapsed = time.monotonic() - start

        assert "SLOW-MARK" in results["slow"], repr(results["slow"])
        assert "FAST-MARK" in results["fast"], repr(results["fast"])
        assert "FAST-MARK" not in results["slow"]
        assert "SLOW-MARK" not in results["fast"], (
            f"两条命令的输出交错: {results!r}")
        # 排队而非并行：0.6s 的命令结束后才轮到第二条
        assert elapsed >= 0.6, f"并发调用未串行，elapsed={elapsed:.2f}s"
    finally:
        _close_real_terminal(sid)


def test_exec_cli_abandoned_call_is_interruptible_and_not_poisoning():
    """回归（215s 超时 + 后续调用全挂）：被放弃的 exec_cli 必须可中断。

    guard 放弃一条调用时 worker 线程并不会被取消；旧实现里它继续 drain 共享
    buffer，于是同一 session 之后每个 exec_cli 调用都拿不到自己的输出（现场
    里后续 dmesg 也 220s 超时）。abort hook 现在中断该调用（并对 shell 发
    Ctrl-C），后续调用立即恢复正常。
    """
    import threading
    import time
    sid = "cli-cancel"
    _open_real_terminal(sid)
    try:
        pattern = _warm_terminal(sid)
        hang: dict = {}
        # timeout=60000：模拟一条被上层 guard 放弃、自己却永不结束的调用
        stuck = threading.Thread(
            target=lambda: hang.setdefault(
                "out", _run_cli(sid, "sleep 30; echo NEVER-OUT",
                                tool_use_id="call-stuck", timeout=60000)),
            name="cli-stuck")
        stuck.start()
        time.sleep(1.0)
        assert stuck.is_alive(), "卡住的调用提前结束，场景不成立"

        from runtime.builtin_tools_misc import cancel_running_command

        assert cancel_running_command(sid, "call-stuck") is True
        stuck.join(8)
        assert not stuck.is_alive(), "abort hook 未能中断在飞的 exec_cli 调用"
        assert "interrupted" in hang["out"], repr(hang["out"])

        after = _run_cli(sid, "echo AFTER-CANCEL", tool_use_id="call-after",
                         prompt_pattern=pattern)
        assert "AFTER-CANCEL" in after, (
            f"中断后终端被毒化，后续调用拿不到输出: {after!r}")
    finally:
        _close_real_terminal(sid)


def test_exec_cli_cancel_hands_the_shell_back_before_answering():
    """Ctrl-C 真的能打断命令，取消后 shell 已经回到提示符。

    两件事叠在一起才会出现「中断后终端被毒化」：信号处置是跟着 fork/exec 继承
    的 -- 服务进程要是把 SIGINT 设成忽略（守护化启动、测试跑器、嵌入式调用都如
    此），bash 就把「忽略」传给它跑的每一条命令，^C 只被 tty 回显，命令照跑，
    提示符再也不出现；而 abort hook 立刻返回的话，紧接着的那次 exec_cli 又把命
    令喂进这个还没落定的窗口。于是终端看着像坏了：调用只拿回一个 pattern_miss
    的空屏。spawn 侧把信号处置交还给 shell，取消侧等屏幕落定，两边各钉一半。
    """
    import signal
    import threading
    import time
    from runtime import terminal_hub as ss
    from runtime.builtin_tools_misc import (
        _render_exec_cli_result,
        _screen_prompt,
        cancel_running_command,
    )

    sid = "cli-cancel-settle"
    # 复刻现场：本进程忽略 SIGINT，spawn 出去的 shell 及其命令会继承这个处置。
    previous = signal.getsignal(signal.SIGINT)
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    _open_real_terminal(sid)
    try:
        pattern = _warm_terminal(sid)
        stuck = threading.Thread(
            target=lambda: _run_cli(sid, "sleep 30; echo NEVER-OUT",
                                    tool_use_id="call-stuck2", timeout=60000),
            name="cli-stuck2")
        stuck.start()
        time.sleep(1.0)

        assert cancel_running_command(sid, "call-stuck2") is True
        stuck.join(8)

        info = ss.get_terminal_for_session(sid)
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and not _screen_prompt(info)[0]:
            time.sleep(0.1)
        if not _screen_prompt(info)[0]:
            pid = info.get("pid")
            children = "?"
            try:
                children = open(f"/proc/{pid}/task/{pid}/children").read().strip()
            except OSError as exc:
                children = f"?{exc}"
            tail = ss.read_terminal_tail(info)[-160:]
            raise AssertionError(
                f"Ctrl-C 之后 shell 没有回到提示符: tail={tail!r} children={children!r}")

        raw = _cli(sid, "echo AFTER-SETTLE", tool_use_id="call-after2",
                   prompt_pattern=pattern)
        after = _render_exec_cli_result(raw)
        assert "AFTER-SETTLE" in after, (
            f"result={after!r} completion={raw.get('completion')} "
            f"tail={ss.read_terminal_tail(info)[-160:]!r}")
    finally:
        signal.signal(signal.SIGINT, previous)
        _close_real_terminal(sid)


def test_exec_cli_queued_call_interruptible_without_disturbing_running_call():
    """排队中的调用可被定向中断，且不得替它向 shell 发 Ctrl-C 误伤正在跑的命令。"""
    import threading
    import time
    sid = "cli-queued-cancel"
    _open_real_terminal(sid)
    try:
        pattern = _warm_terminal(sid)
        holder: dict = {}
        running = threading.Thread(
            target=lambda: holder.setdefault(
                "out", _run_cli(sid, "sleep 1.5; echo SIBLING-DONE",
                                tool_use_id="call-running", timeout=9000,
                                prompt_pattern=pattern)),
            name="cli-running")
        running.start()
        time.sleep(0.3)

        queued: dict = {}
        waiter = threading.Thread(
            target=lambda: queued.setdefault(
                "out", _run_cli(sid, "echo QUEUED-OUT",
                                tool_use_id="call-queued", timeout=3000,
                                prompt_pattern=pattern)),
            name="cli-waiter")
        waiter.start()
        time.sleep(0.3)

        from runtime.builtin_tools_misc import cancel_running_command

        cancel_running_command(sid, "call-queued")
        waiter.join(8)
        assert not waiter.is_alive(), "排队中的调用无法中断"
        assert "interrupted before running" in queued["out"], repr(queued["out"])

        running.join(20)
        assert "SIBLING-DONE" in holder["out"], (
            f"替排队调用发的中断误伤了正在执行的命令: {holder['out']!r}")
    finally:
        _close_real_terminal(sid)


# ------------------------------------------------------------------
# 完成判定跟着“当前界面”走；终端退出后重建；注册表回收
# ------------------------------------------------------------------
# 实测（同主机、同任务，唯一变量是完成判定）：python3 每步 1058ms vs 53ms、
# sqlite3 每步 8603ms vs 471ms、错误显式 pattern 每步 3072ms（比不给 pattern 还差
# 49×）；shell 退出后调用只会“空输出 + 超时”；172 次 trial 后注册表里仍有 38 个
# 终端存活。下面的测试把这四类事故钉死。

#: 一个永远不会出现在屏幕上的显式 pattern（模拟调用方给错）
NEVER_MATCHING_PATTERN = r"never-seen-prompt-[a-z0-9]+$"


def test_exec_cli_nested_repl_uses_its_own_prompt():
    """改动 A 验收：默认判定下进入 python3，每步用自动推导的 ">>>"，不再空等。

    旧实现只在终端启动时推导一次 shell 的 ^user@host，进入嵌套程序后屏幕尾部不
    再出现它 → 每步落回空闲判定（timeout 那么久）。现在每次调用按屏幕尾部重新
    判定，退出嵌套程序后再恢复 shell 的 pattern。
    """
    sid = "cli-nested-python"
    _open_real_terminal(sid)
    try:
        shell_pattern = _warm_terminal(sid)
        assert shell_pattern.startswith("^"), shell_pattern

        res = _cli(sid, "python3", timeout=1500)
        assert res["completion"] == "pattern", repr(res)
        assert res["terminal_exited"] is False

        durations: list[float] = []
        for expr in ("print(6*7)", "x = 21", "print(x*2)"):
            start = time.monotonic()
            res = _cli(sid, expr, timeout=1500)
            durations.append(time.monotonic() - start)
            assert res["completion"] == "pattern", repr(res)
            assert res["pattern_source"] == "auto", repr(res)
            assert ">>>" in res["pattern"], repr(res)
        assert "42" in res["stdout"], repr(res)
        assert res["interpreter"] == "python", repr(res)
        # 旧行为：每步空等 timeout（1500ms）；现在按提示符判定，几十毫秒量级
        assert max(durations) < 1.0, f"嵌套 REPL 每步仍在空等 timeout: {durations}"

        # 退出嵌套程序：pattern 必须回到 shell，后续 shell 命令不受残留 pattern 影响
        _cli(sid, "exit", timeout=1500)
        from runtime import terminal_hub as ss

        ti = ss.get_terminal_for_session(sid)
        assert ti["prompt_pattern"] == shell_pattern, (
            f"exit 回 shell 后 pattern 未恢复: {ti['prompt_pattern']!r}")
        assert ti["prompt_interpreter"] == "shell", repr(ti["prompt_interpreter"])
        after = _cli(sid, "echo AFTER-NESTED", timeout=1500)
        assert "AFTER-NESTED" in after["stdout"], repr(after)
        assert after["completion"] == "pattern", repr(after)
    finally:
        _close_real_terminal(sid)


def test_exec_cli_nested_sqlite_prompt_is_auto_detected():
    """改动 A 验收：sqlite3 内 4 步不再空等（实测 8603ms/步 → 应 <1s）。"""
    import shutil

    if not shutil.which("sqlite3"):
        pytest.skip("sqlite3 not installed")
    sid = "cli-nested-sqlite"
    _open_real_terminal(sid)
    try:
        _warm_terminal(sid)
        res = _cli(sid, "sqlite3 :memory:", timeout=3000)
        assert res["completion"] == "pattern", repr(res)

        durations: list[float] = []
        for sql in ("create table t(x int);", "insert into t values (41),(42);",
                    "select x from t;"):
            start = time.monotonic()
            res = _cli(sid, sql, timeout=3000)
            durations.append(time.monotonic() - start)
            assert res["completion"] == "pattern", repr(res)
            assert "sqlite>" in res["pattern"], repr(res)
        assert "42" in res["stdout"], repr(res)
        assert res["interpreter"] == "sqlite", repr(res)
        assert max(durations) < 1.0, f"sqlite3 每步仍在空等 timeout: {durations}"
    finally:
        _cli(sid, ".quit", timeout=1500)
        _close_real_terminal(sid)


def test_exec_cli_exit_restores_the_shell_prompt():
    """改动 A 验收：exit 回 shell 后 pattern 必须回到 shell 提示符。

    两个方向都要跟着界面走：残留 shell pattern 会让 REPL 每一步空等，残留
    ">>>" pattern 会让 exit 之后的 shell 命令空等（甚至按残留标记提前截断）。
    """
    sid = "cli-exit-restore"
    _open_real_terminal(sid)
    try:
        _warm_terminal(sid)

        enter = _cli(sid, "python3", timeout=2000)
        assert enter["interpreter"] == "python", repr(enter)
        step = _cli(sid, "print('IN-REPL')", timeout=1000)
        assert step["completion"] == "pattern" and ">>>" in step["pattern"], repr(step)

        _cli(sid, "exit()", timeout=1500)           # REPL 退出，回到 shell

        start = time.monotonic()
        after = _cli(sid, "seq 1 5", timeout=1000)
        elapsed = time.monotonic() - start
        assert after["completion"] == "pattern", repr(after)
        assert ">>>" not in after["pattern"], repr(after)
        assert after["interpreter"] == "shell", repr(after)
        # 未被残留 pattern 提前截断：5 行输出都在
        assert all(n in after["stdout"] for n in "12345"), repr(after)
        assert elapsed < 0.8, f"exit 回 shell 后仍在空等: {elapsed:.2f}s"
    finally:
        _close_real_terminal(sid)


def test_exec_cli_wrong_explicit_pattern_reports_pattern_miss():
    """改动 A 验收：错误显式 pattern 不得一路等到 timeout。

    连续未命中（而输出已静止）就按空闲判定返回，并回传 pattern_miss=true、生效
    pattern 与调用方原本要求的那个 pattern，让调用方能纠正。
    """
    sid = "cli-wrong-pattern"
    _open_real_terminal(sid)
    try:
        _warm_terminal(sid)
        durations: list[float] = []
        for i in range(3):
            start = time.monotonic()
            res = _cli(sid, f"echo MISSED-{i}", timeout=1000,
                       prompt_pattern=NEVER_MATCHING_PATTERN)
            durations.append(time.monotonic() - start)
            assert res["pattern_miss"] is True, repr(res)
            assert res["completion"] == "idle", repr(res)
            assert res["pattern_requested"] == NEVER_MATCHING_PATTERN, repr(res)
            assert "root@" in res.get("pattern_hint", ""), repr(res)
            assert f"MISSED-{i}" in res["stdout"], repr(res)
            assert res["status"] == "ok", repr(res)
        # 旧行为：一路等到 timeout 上限（实测 3072ms/步）；现在与默认空闲同级
        assert max(durations) < 2.5, f"错误 pattern 仍等到超时: {durations}"
    finally:
        _close_real_terminal(sid)


def test_exec_cli_reports_still_running_instead_of_spinning():
    """timeout 是“输出静止”窗口，不是“命令跑完了”：没有完成信号时必须在上限内
    返回，并明确说明命令可能还在跑（而不是静默耗到调用方给的 timeout）。"""
    import runtime.builtin_tools_misc as m

    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(m, "PATTERN_WAIT_CAP_SECONDS", 0.4)
    sid = "cli-still-running"
    _open_real_terminal(sid)
    try:
        _warm_terminal(sid)
        start = time.monotonic()
        res = _cli(sid, "sleep 4; echo TOO-LATE", timeout=1000,
                   prompt_pattern=NEVER_MATCHING_PATTERN)
        elapsed = time.monotonic() - start
        assert elapsed < 2.0, f"没有完成信号时仍耗了 {elapsed:.2f}s"
        assert res["status"] == "still_running", repr(res)
        assert "TOO-LATE" not in res["stdout"], repr(res)
        assert res["completion"] == "idle", repr(res)
    finally:
        monkeypatch.setattr(m, "PATTERN_WAIT_CAP_SECONDS", 10.0)
        monkeypatch.undo()
        _close_real_terminal(sid)


def test_exec_cli_rebuilds_terminal_after_shell_exit():
    """改动 B 验收：终端里 exit 之后不得再出现“空输出 + 超时”。

    死亡终端从注册表注销，并默认重建同 session 的新终端（工作目录重放），本次
    调用直接在新终端上跑，响应带 rebuilt=true。
    """
    sid = "cli-shell-exit"
    ti = _open_real_terminal(sid)
    try:
        assert "ONE" in _cli(sid, "echo ONE", timeout=3000)["stdout"]
        # 把 cwd 记下来，重建时应重放
        ti["last_cwd"] = "/tmp"
        _cli(sid, "exit", timeout=1500)

        from runtime import terminal_hub as ss

        start = time.monotonic()
        res = _cli(sid, "echo TWO", timeout=2000)
        elapsed = time.monotonic() - start
        assert "TWO" in res["stdout"], repr(res)
        assert res["rebuilt"] is True, repr(res)
        assert not res["terminal_exited"], repr(res)
        assert elapsed < 5.0, f"自动重建过慢: {elapsed:.2f}s"

        new_ti = ss.get_terminal_for_session(sid)
        assert new_ti is not None and new_ti is not ti
        assert new_ti.get("rebuilt_from") == f"{sid}:auto", new_ti.get("rebuilt_from")

        # 重建不只是换个 shell：上次记住的工作目录要重放
        at = _cli(sid, "pwd", timeout=2000)
        assert "/tmp" in at["stdout"], repr(at)

        # 注册表里不得残留 shell 已退出的条目
        ss.prune_dead_terminals()
        assert all(entry["alive"] for entry in ss.terminal_snapshot()), (
            ss.terminal_snapshot())
    finally:
        _close_real_terminal(sid)


def test_render_exec_cli_result_surfaces_completion_state():
    """模型看到的文本要带上"这次是怎么结束的"，且正常完成时不加噪声。"""
    import runtime.builtin_tools_misc as m

    assert m._render_exec_cli_result(
        {"stdout": "plain", "completion": "pattern", "status": "ok"}) == "plain"

    text = m._render_exec_cli_result({
        "stdout": "MISSED-0", "completion": "idle", "status": "ok",
        "pattern": NEVER_MATCHING_PATTERN, "pattern_miss": True,
        "pattern_hint": "^root@cc",
    })
    assert text.startswith("MISSED-0"), text
    assert "pattern_miss=true" in text and "^root@cc" in text, text

    text = m._render_exec_cli_result({"stdout": "AFTER", "completion": "pattern",
                                      "status": "ok", "rebuilt": True})
    assert "terminal_rebuilt=true" in text, text

    text = m._render_exec_cli_result({"stdout": "", "completion": "idle",
                                      "status": "terminal_exited",
                                      "terminal_exited": True, "exit_code": 1})
    assert "terminal_exited=true exit_code=1" in text, text

    text = m._render_exec_cli_result({"stdout": "partial", "completion": "idle",
                                      "status": "still_running",
                                      "note": "may still be running"})
    assert "still_running=true" in text and "may still be running" in text, text


def test_exec_cli_dead_terminal_reports_exit_instead_of_empty_timeout(monkeypatch):
    """改动 B：判定退出后必须显式回报，不能返回空 stdout + 超时。

    重建失败（产品策略/环境不允许）时也要带 terminal_exited / rebuild_required，
    并把死亡终端从注册表注销。
    """
    import runtime.builtin_tools_misc as m

    key = "sess-p-1:auto"
    info = _fake_terminal("root@cc:/tmp# ")
    info["terminal_id"] = key
    info["pty_eof"] = True                 # reader 读到 EOF：shell 已退出
    retired: list[str] = []
    # The tool layer resolves terminal helpers from its own module now (they come
    # from runtime.terminal_hub), so the fakes go there -- not on server/server_state.
    monkeypatch.setattr(m, "unregister_terminal_session",
                        lambda tid: retired.append(tid))
    monkeypatch.setattr(m, "get_terminal_for_session", lambda sid: info)
    monkeypatch.setattr(m, "get_or_create_terminal", lambda sid, **kw: None)

    res = m.execute_command_in_terminal("sess-p-1", "echo hi", timeout=500)
    assert res["status"] == "terminal_exited", repr(res)
    assert res["terminal_exited"] is True, repr(res)
    assert res["rebuild_required"] is True, repr(res)
    assert retired == [key], f"退出终端未从注册表注销: {retired!r}"


def test_prune_dead_terminals_drops_exited_shells():
    """改动 B 验收：注册表 / GET /v1/terminals 里不得残留 shell 已退出的条目。"""
    import os
    import pty
    import subprocess
    import sys

    if sys.platform == "win32":
        pytest.skip("unix PTY path")
    from runtime import terminal_hub as ss

    master, slave = pty.openpty()
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(0.2)"],
                            stdin=slave, stdout=slave, stderr=slave)
    os.close(slave)
    key = "dead-shell:auto"
    info = {"session_id": "dead-shell", "sock": None, "disconnected_at": None,
            "active": True, "pid": proc.pid, "master_fd": master,
            **ss._terminal_buffer_fields(), **ss._terminal_lifecycle_fields()}
    with ss._terminal_sessions_lock:
        ss._terminal_sessions[key] = info
    try:
        deadline = time.monotonic() + 5.0
        pruned: list[str] = []
        while time.monotonic() < deadline:
            pruned = ss.prune_dead_terminals()
            if key in pruned:
                break
            time.sleep(0.1)
        assert key in pruned, "shell 已退出的终端没有被注销"
        assert key not in ss._terminal_sessions
        assert all(entry["alive"] for entry in ss.terminal_snapshot()), (
            ss.terminal_snapshot())
    finally:
        with ss._terminal_sessions_lock:
            ss._terminal_sessions.pop(key, None)
        try:
            os.close(master)
        except OSError:
            pass


def test_exec_cli_extra_env_applies_once_to_the_persistent_shell():
    """extra_env 写进常驻 shell：只补与 shell 现有 env 的差异，因此每次调用带同一
    组变量不需要再输入一遍 export（重建 shell 后才会整组重放）。"""
    sid = "cli-extra-env"
    _open_real_terminal(sid)
    try:
        _warm_terminal(sid)
        res = _cli(sid, "echo [$EXEC_CLI_PROBE]", timeout=2000,
                   extra_env="EXEC_CLI_PROBE='alpha beta'")
        assert "alpha beta" in res["stdout"], repr(res)
        from runtime import terminal_hub as ss

        ti = ss.get_terminal_for_session(sid)
        assert ti["shell_env"] == {"EXEC_CLI_PROBE": "alpha beta"}, ti["shell_env"]

        again = _cli(sid, "echo [$EXEC_CLI_PROBE]", timeout=2000,
                     extra_env="EXEC_CLI_PROBE='alpha beta'")
        assert "alpha beta" in again["stdout"], repr(again)

        changed = _cli(sid, "echo [$EXEC_CLI_PROBE]", timeout=2000,
                       extra_env="EXEC_CLI_PROBE=gamma")
        assert "[gamma]" in changed["stdout"], repr(changed)
    finally:
        _close_real_terminal(sid)


def test_env_prefix_only_types_the_difference():
    """改动 C 附带：常驻 shell 的 env 只输入差异（K= 撤销，删掉的键 unset）。"""
    import runtime.builtin_tools_misc as m

    ti: dict = {}
    assert m._env_prefix(ti, "A=1 B=2") == "export A='1' ; export B='2'"
    m._record_env(ti, "A=1 B=2")
    assert m._env_prefix(ti, "A=1 B=2") == "", "env 未变化不应再输入一遍"
    assert m._env_prefix(ti, "A=9") == "export A='9' ; unset B"
    assert m._env_prefix(ti, "") == "unset A ; unset B"
    m._record_env(ti, "A=9")
    assert m._env_prefix(ti, "") == "unset A", "记录后只该撤销仍然存在的键"
    # 非法项被忽略而不是让命令失败
    assert m._env_prefix({}, "BAD NAME; ALSO=1") == "export ALSO='1'"
    assert m._parse_env_pairs("K='a b'") == {"K": "a b"}


def test_terminal_registry_reclaims_idle_exec_cli_terminals(monkeypatch):
    """改动 C 验收：{session}:auto 终端从不置 disconnected_at，必须按 last_used_at
    的空闲时限回收（实测 172 次 trial 后仍有 38 个终端存活）。"""
    from runtime import terminal_hub as ss

    sid = "idle-reclaim"
    key = f"{sid}:auto"
    info = {"session_id": sid, "sock": None, "disconnected_at": None,
            "active": True, **ss._terminal_buffer_fields(),
            **ss._terminal_lifecycle_fields()}
    with ss._terminal_sessions_lock:
        ss._terminal_sessions[key] = info
    try:
        monkeypatch.setenv("TERMINAL_IDLE_TIMEOUT", "60")
        assert key not in ss.reap_terminal_sessions()["idle"], (
            "刚用过的终端被误回收")
        assert key in ss._terminal_sessions

        info["last_used_at"] = time.monotonic() - 120      # 闲置 2 分钟
        assert key in ss.reap_terminal_sessions()["idle"], (
            "{session}:auto 终端未按 last_used_at 的空闲时限回收")
        assert key not in ss._terminal_sessions
    finally:
        with ss._terminal_sessions_lock:
            ss._terminal_sessions.pop(key, None)


def test_terminal_env_timeouts_are_parsed_as_int(monkeypatch):
    """改动 C 回归：os.getenv(...) 返回 str 与 float 比较会 TypeError，回收线程
    当场死掉，之后什么都不再回收。TERMINAL_SESSION_TIMEOUT=60 必须可用。"""
    from runtime import terminal_hub as ss

    monkeypatch.delenv("TERMINAL_SESSION_TIMEOUT", raising=False)
    assert ss._env_timeout("TERMINAL_SESSION_TIMEOUT", 3600) == 3600
    monkeypatch.setenv("TERMINAL_SESSION_TIMEOUT", "60")
    assert ss._env_timeout("TERMINAL_SESSION_TIMEOUT", 3600) == 60
    for bad in ("soon", "", "0", "-5", "60s"):
        monkeypatch.setenv("TERMINAL_SESSION_TIMEOUT", bad)
        assert ss._env_timeout("TERMINAL_SESSION_TIMEOUT", 3600) == 3600, bad

    # 服务不崩 + 60 s 后条目被回收（验收：TERMINAL_SESSION_TIMEOUT=60）
    monkeypatch.setenv("TERMINAL_SESSION_TIMEOUT", "60")
    key = "detached-timeout:auto"
    info = {"session_id": "detached-timeout", "sock": None,
            "active": True, **ss._terminal_buffer_fields(),
            **ss._terminal_lifecycle_fields()}
    info["disconnected_at"] = time.monotonic() - 90
    info["last_used_at"] = time.monotonic() - 90
    with ss._terminal_sessions_lock:
        ss._terminal_sessions[key] = info
    try:
        retired = ss.reap_terminal_sessions()          # 不得抛异常
        assert key in retired["detached"], retired
        assert key not in ss._terminal_sessions
    finally:
        with ss._terminal_sessions_lock:
            ss._terminal_sessions.pop(key, None)


@pytest.fixture()
def isolated_terminal_registry():
    """Hand a capacity test a terminal registry of its own.

    ``_terminal_sessions`` is process-global, and other suites (the remote-env
    trials) leave entries behind.  ``enforce_terminal_capacity()`` then evicts
    *those* as well, which makes an assertion about which keys were dropped
    depend on test order rather than on the behaviour under test.
    """
    from runtime import terminal_hub as ss

    with ss._terminal_sessions_lock:
        foreign = dict(ss._terminal_sessions)
        ss._terminal_sessions.clear()
    try:
        yield
    finally:
        with ss._terminal_sessions_lock:
            ss._terminal_sessions.clear()
            ss._terminal_sessions.update(foreign)


def test_terminal_registry_capacity_evicts_least_recently_used(
    monkeypatch, isolated_terminal_registry
):
    """改动 C：注册表有上限，长期跑不会单调累积；最近用过的不被淘汰。"""
    from runtime import terminal_hub as ss

    now = time.monotonic()
    keys: list[str] = []
    for i in range(5):
        key = f"cap-{i}:auto"
        info = {"session_id": f"cap-{i}", "sock": None, "disconnected_at": None,
                "active": True, **ss._terminal_buffer_fields(),
                **ss._terminal_lifecycle_fields()}
        info["created_at"] = info["last_used_at"] = now - 1000 - i
        with ss._terminal_sessions_lock:
            ss._terminal_sessions[key] = info
        keys.append(key)
    attached_key = "cap-attached:auto"
    info = {"session_id": "cap-attached", "sock": object(),   # 浏览器仍连着
            "disconnected_at": None, "active": True,
            **ss._terminal_buffer_fields(), **ss._terminal_lifecycle_fields()}
    info["created_at"] = info["last_used_at"] = now - 2000
    with ss._terminal_sessions_lock:
        ss._terminal_sessions[attached_key] = info
    keys.append(attached_key)

    try:
        live_before = len(ss._terminal_sessions)
        monkeypatch.setenv("TERMINAL_MAX_SESSIONS", str(live_before - 2))
        evicted = ss.enforce_terminal_capacity()
        assert len(evicted) == 2, evicted
        assert len(ss._terminal_sessions) == live_before - 2
        # 淘汰最久未使用的；仍在用的（attached / 较新）保留
        assert attached_key not in evicted, "attached 终端被淘汰了"
        assert {"cap-4:auto", "cap-3:auto"} == set(evicted), evicted
        for key in ("cap-0:auto", "cap-1:auto", "cap-2:auto"):
            assert key in ss._terminal_sessions, evicted
    finally:
        with ss._terminal_sessions_lock:
            for key in keys:
                ss._terminal_sessions.pop(key, None)


def test_terminal_capacity_holds_under_a_burst_of_new_sessions(
    monkeypatch, isolated_terminal_registry
):
    """突发新建（都还在淘汰宽限期内）也必须把注册表压回上限。

    否则"一次 trial 一个终端"会永久累积 PTY 与 session 状态——实测 172 次 trial
    之后仍有 38 个终端存活。宽限期只是避免淘汰正在用的终端，不能变成上限失效。
    """
    from runtime import terminal_hub as ss

    now = time.monotonic()
    keys: list[str] = []

    class _BusyQueue:
        def busy(self):
            return True

    for i in range(6):
        key = f"burst-{i}:auto"
        info = {"session_id": f"burst-{i}", "sock": None, "disconnected_at": None,
                "active": True, **ss._terminal_buffer_fields(),
                **ss._terminal_lifecycle_fields()}
        info["created_at"] = info["last_used_at"] = now - i   # 全是刚用过的
        with ss._terminal_sessions_lock:
            ss._terminal_sessions[key] = info
        keys.append(key)
    busy_key = "burst-busy:auto"
    info = {"session_id": "burst-busy", "sock": None, "disconnected_at": None,
            "active": True, "command_queue": _BusyQueue(),
            **ss._terminal_buffer_fields(), **ss._terminal_lifecycle_fields()}
    info["created_at"] = info["last_used_at"] = now - 5000
    with ss._terminal_sessions_lock:
        ss._terminal_sessions[busy_key] = info
    keys.append(busy_key)

    try:
        monkeypatch.setenv("TERMINAL_MAX_SESSIONS", "3")
        evicted = ss.enforce_terminal_capacity()
        assert len(ss._terminal_sessions) == 3, ss._terminal_sessions
        assert busy_key not in evicted, "正在跑命令的终端被淘汰了"
        # 上限必须真的成立：即便没有"够老"的终端，也按最久未使用淘汰
        assert set(evicted) == {"burst-5:auto", "burst-4:auto",
                                "burst-3:auto", "burst-2:auto"}, evicted
        assert {"burst-0:auto", "burst-1:auto"} <= set(ss._terminal_sessions)
    finally:
        with ss._terminal_sessions_lock:
            for key in keys:
                ss._terminal_sessions.pop(key, None)


def test_exec_cli_moves_the_terminal_usage_clock():
    """改动 C：回收看的是 last_used_at，每次 exec_cli 调用都必须拨动它。"""
    sid = "cli-usage-clock"
    ti = _open_real_terminal(sid)
    try:
        ti["last_used_at"] = 0.0
        _cli(sid, "true", timeout=2000)
        assert ti["last_used_at"] > time.monotonic() - 10, (
            "exec_cli 未更新 last_used_at")
    finally:
        _close_real_terminal(sid)


def test_exec_cli_abort_hook_targets_one_call(monkeypatch):
    """abort hook 语义：带 tool_use_id 只中断那条调用，不带则中断该 session 全部。"""
    import threading
    import runtime.builtin_tools_misc as m

    ti = _fake_terminal("")
    monkeypatch.setattr(m, "get_terminal_for_session", lambda sid: ti)

    started = {"cancel": threading.Event(), "tool_use_id": "call-1",
               "started_at": 1.0, "command": "sleep 30"}
    queued = {"cancel": threading.Event(), "tool_use_id": "call-2",
              "started_at": None, "command": "echo later"}
    ti["cli_calls"] = [started, queued]

    assert m.cancel_running_command("sess-p-1", tool_use_id="call-1") is True
    assert started["cancel"].is_set()
    assert not queued["cancel"].is_set(), "定向中断误伤了同 session 的其它调用"

    assert m.cancel_running_command("sess-p-1") is True
    assert queued["cancel"].is_set(), "无 tool_use_id 的中断应停止全部调用"

    # 终端里没有该调用时返回 False（runtime 据此告知模型“未能中断”）
    assert m.cancel_running_command("sess-p-1", tool_use_id="call-gone") is False


def test_exec_cli_abort_hook_registered_and_takes_tool_use_id(monkeypatch):
    """exec_cli 必须注册 abort hook，并按 tool_use_id 形状被调用（只停一条调用）。"""
    import runtime.exec_policy as policy
    from runtime.registry import ToolRegistry

    monkeypatch.setattr(policy, "_TOOL_ABORT_HOOKS", dict(policy._TOOL_ABORT_HOOKS))
    _bt.register_builtin_tools(ToolRegistry())

    entry = policy._TOOL_ABORT_HOOKS.get("exec_cli")
    assert entry is not None, "exec_cli 未注册 abort hook"
    hook, takes_tool_use_id = entry
    assert callable(hook)
    assert takes_tool_use_id is True, "exec_cli hook 应接收 tool_use_id"
    # 旧形状（只接 session_id）的 hook 仍然受支持
    assert policy._TOOL_ABORT_HOOKS["exec_shell"][1] is False


def test_round_tool_timeout_invokes_abort_hook(monkeypatch, session_ctx):
    """回归：轮级并行执行里，超时被放弃的调用也要触发 abort hook。

    单调用路径早已调用 _abort_timed_out_tool，但轮级并行路径只是 _finalize
    一条超时消息就继续；被放弃的 exec_cli worker 因此永远留在终端里 drain
    输出。现在两条路径语义一致：能中断就中断，不能中断才提示“可能仍在运行”。
    """
    import time
    import runtime.exec_policy as policy

    workspace, session_dir = session_ctx
    monkeypatch.setenv("TOOL_EXEC_TIMEOUT", "0.3")
    monkeypatch.setattr(policy, "_TOOL_ABORT_HOOKS", dict(policy._TOOL_ABORT_HOOKS))

    aborted: list = []

    def _hook(session_id, tool_use_id=None):
        aborted.append((session_id, tool_use_id))

    config = ToolConfig(
        tool_id="terminal_like", tool_type="function", name="terminal_like",
        description="hangs like a stuck exec_cli collector",
        parameters={"type": "object", "properties": {}},
    )
    registry = ToolRegistry()
    registry.register(config, callable_fn=lambda: time.sleep(30))
    policy.register_tool_abort_hook("terminal_like", _hook)

    runtime = Runtime(model_registry=ModelRegistry(), tool_registry=registry)
    messages = list(runtime._execute_tool_call_round(
        [{"id": "call-stuck", "name": "terminal_like", "arguments": "{}"}],
        [config], timestamp=False,
    ))

    assert aborted == [("sess-1", "call-stuck")], (
        f"轮级超时未调用 abort hook: {aborted!r}")
    content = messages[0].content
    assert "timed out" in content, content
    assert "could not be interrupted" not in content, content

def test_exec_shell_runs_in_session_workspace(monkeypatch, session_ctx, tmp_path):
    """实际场景：exec_shell 必须在会话 workspace 下执行。

    即使进程环境变量 AGENTS_WORKSPACE 指向别处，请求线程通过
    set_request_context 指定的 workspace 也必须传到 worker 线程，
    否则 exec_shell 会退化为在错误的目录执行。
    """
    from runtime.builtin_tools import EXEC_SHELL_TOOL_CONFIG, _exec_shell
    from runtime.registry import ModelRegistry, ToolRegistry
    from runtime.runtime import Runtime

    workspace, _session_dir = session_ctx
    monkeypatch.setenv("TOOL_EXEC_TIMEOUT", "30")
    # 让环境变量指向一个"错误"的工作目录，若 worker 丢失上下文就会走到这里
    monkeypatch.setenv("AGENTS_WORKSPACE", str(tmp_path / "wrong-env-ws"))

    spawned_cwd: list = []

    class FakeProc:
        returncode = 0

        def communicate(self, timeout=None):
            return ("", "")

    def fake_popen(*args, **kwargs):
        spawned_cwd.append(kwargs.get("cwd"))
        return FakeProc()

    monkeypatch.setattr(_bt.subprocess, "Popen", fake_popen)

    registry = ToolRegistry()
    registry.register(EXEC_SHELL_TOOL_CONFIG, callable_fn=_exec_shell)
    runtime = Runtime(model_registry=ModelRegistry(), tool_registry=registry)

    result = runtime._execute_function_tool(
        EXEC_SHELL_TOOL_CONFIG, {"command": "pwd"})
    assert "error" not in json.loads(result), result

    # exec_shell also probes ``git status`` before/after the command to report
    # what it changed, so more than one spawn is expected; every spawn must
    # still be the session workspace.
    assert spawned_cwd and set(spawned_cwd) == {workspace}, (
        f"exec_shell 未在会话 workspace 下执行: {spawned_cwd!r} (期望 {workspace!r})")


def test_write_file_journal_scoped_to_session(monkeypatch, session_ctx, tmp_path):
    """实际场景：write_file 的文件 journal 必须归属当前会话。

    worker 若丢失 session_dir，journal 会退化为 stateless/no_session_dir，
    undo 将无法按会话定位快照 —— 文件虽写入成功但失去了可恢复性。
    """
    from runtime.builtin_tools import WRITE_FILE_TOOL_CONFIG, _write_file
    from runtime.registry import ModelRegistry, ToolRegistry
    from runtime.runtime import Runtime

    workspace, _session_dir = session_ctx
    monkeypatch.setenv("TOOL_EXEC_TIMEOUT", "30")
    monkeypatch.setenv("DISABLE_FILE_JOURNAL", "false")
    # 防止退化为环境变量目录时污染真实 workspace / 仓库
    monkeypatch.setenv("AGENTS_WORKSPACE", str(tmp_path / "wrong-env-ws"))

    registry = ToolRegistry()
    registry.register(WRITE_FILE_TOOL_CONFIG, callable_fn=_write_file)
    runtime = Runtime(model_registry=ModelRegistry(), tool_registry=registry)

    result = runtime._execute_function_tool(
        WRITE_FILE_TOOL_CONFIG, {"path": "hello.txt", "content": "hi"})
    payload = json.loads(result)
    journal = payload.get("journal") or {}
    assert journal.get("skipped") is not True, (
        f"write_file journal 未归属会话（退化为 stateless）: {journal!r}")
    assert str(payload.get("journal_id", "")).startswith("sess-1/"), (
        f"journal 未绑定会话 session_id: {payload!r}")


def test_file_tools_share_request_journal_holder_across_worker_calls(
    monkeypatch, session_ctx, tmp_path,
):
    """Worker-created managers remain visible and reusable on the caller."""
    from runtime.builtin_tools import WRITE_FILE_TOOL_CONFIG, _write_file
    from runtime.common import get_request_context
    from runtime.registry import ModelRegistry, ToolRegistry
    from runtime.runtime import Runtime

    workspace, session_dir = session_ctx
    monkeypatch.setenv("TOOL_EXEC_TIMEOUT", "30")
    monkeypatch.setenv("DISABLE_FILE_JOURNAL", "false")
    monkeypatch.setenv("AGENTS_WORKSPACE", str(tmp_path / "wrong-env-ws"))

    registry = ToolRegistry()
    registry.register(WRITE_FILE_TOOL_CONFIG, callable_fn=_write_file)
    runtime = Runtime(model_registry=ModelRegistry(), tool_registry=registry)

    payloads = []
    for name in ("one.txt", "two.txt"):
        payloads.append(json.loads(runtime._execute_function_tool(
            WRITE_FILE_TOOL_CONFIG, {"path": name, "content": name}
        )))

    assert {payload["journal_id"] for payload in payloads} == {
        "sess-1/250601_120000"
    }
    journals_root = __import__("pathlib").Path(session_dir) / "file_journals"
    assert [path.name for path in journals_root.iterdir() if path.is_dir()] == [
        "250601_120000"
    ]

    holder = get_request_context("file_journal_holder")
    assert holder is not None
    holder.flush()
    manifest = json.loads(
        (journals_root / "250601_120000" / "manifest.json").read_text()
    )
    assert manifest["status"] == "finalized"
    assert manifest["finalized"] is True
    assert set(manifest["files"]) == {"one.txt", "two.txt"}


# ---------------------------------------------------------------------------
# POST /v1/tools/call (Runtime.call_tool) is a RAW API, while the inference
# loop owns MCP base64 pre/post processing.  Remote (child) tool execution
# therefore marshals base64 on the parent: the child endpoint stays verbatim.
# ---------------------------------------------------------------------------

class _FakeMcpManager:
    def __init__(self, result):
        self.result = result
        self.received = {}

    def call_tool(self, server_name, tool_name, arguments, timeout=None):
        self.received = {
            "server": server_name,
            "tool": tool_name,
            "arguments": arguments,
        }
        return self.result


def _runtime_with_mcp(result):
    from runtime.models import ToolConfig
    registry = ToolRegistry()
    registry.register(ToolConfig(
        tool_id="mcp_shot",
        tool_type="mcp",
        name="mcp_shot",
        description="fake mcp tool",
        parameters={
            "type": "object",
            "properties": {"base64_content": {"type": "string"}},
        },
        mcp_server_name="fake-srv",
        tool_name="shot",
    ))
    mgr = _FakeMcpManager(result)
    return Runtime(
        model_registry=ModelRegistry(), tool_registry=registry, mcp_manager=mgr,
    ), mgr


def test_call_tool_does_not_preprocess_base64_arguments(tmp_path):
    """No base64 *pre*-processing on the /v1/tools/call API: a path-like
    argument stays a path \u2014 interpreting it is the caller's business (and the
    file may well live on the caller's machine, not here)."""
    f = tmp_path / "pic.bin"
    f.write_bytes(b"\x89PNG\x00fake-image-bytes")
    runtime, mgr = _runtime_with_mcp('{"ok": true}')

    out = runtime.call_tool("mcp_shot", {"base64_content": str(f)})

    assert mgr.received["arguments"]["base64_content"] == str(f)
    assert out == '{"ok": true}'


def test_call_tool_does_not_intercept_base64_results():
    """No base64 *post*-processing on the /v1/tools/call API: callers get the
    real payload, never a server-local file path they cannot read.  The
    parent's remote tool proxy calls the child's endpoint exactly this way."""
    import base64
    payload = base64.b64encode(b"\x89PNG" + b"x" * 2000).decode()
    os.environ["BASE64_CHECK_THRESHOLD"] = "1024"
    try:
        runtime, _mgr = _runtime_with_mcp(f'{{"screenshot": "{payload}"}}')
        out = runtime.call_tool("mcp_shot", {})
    finally:
        del os.environ["BASE64_CHECK_THRESHOLD"]

    assert out == f'{{"screenshot": "{payload}"}}'
    assert "filePath" not in out


def test_inference_tool_call_preprocesses_base64_path(tmp_path):
    """The inference loop reads a base64 argument's file path locally before
    dispatch (local execution)."""
    import base64
    f = tmp_path / "pic.bin"
    f.write_bytes(b"\x89PNG\x00fake-image-bytes")
    runtime, mgr = _runtime_with_mcp('{"ok": true}')

    out, config = runtime._execute_tool_call("mcp_shot", {"base64_content": str(f)})

    sent = mgr.received["arguments"]["base64_content"]
    assert sent != str(f)
    assert base64.b64decode(sent) == f.read_bytes()
    assert out == '{"ok": true}'
    assert config.tool_id == "mcp_shot"


def test_inference_tool_call_intercepts_base64_result():
    """Long base64 MCP results are saved locally and replaced with the path in
    the inference loop (BASE64_CHECK_THRESHOLD gate)."""
    import base64
    import re
    payload = base64.b64encode(b"\x89PNG" + b"x" * 2000).decode()
    os.environ["BASE64_CHECK_THRESHOLD"] = "1024"
    try:
        runtime, _mgr = _runtime_with_mcp(f'{{"screenshot": "{payload}"}}')
        out, _config = runtime._execute_tool_call("mcp_shot", {})
    finally:
        del os.environ["BASE64_CHECK_THRESHOLD"]

    assert payload not in out
    m = re.search(r'"filePath":\s*"([^"]+)"', out)
    assert m, out
    saved = open(m.group(1), "rb").read()
    assert saved == b"\x89PNG" + b"x" * 2000


def _remote_proxy_config(child_type, proxy_callable=None):
    """Build a parent-side remote proxy entry the way
    ``RemoteToolProxy.list_tool_configs`` does: the child's original type is
    recorded in ``remote_child_tool_type`` while the parent entry is a
    ``function`` carrying the forwarding callable."""
    from runtime.models import ToolConfig
    config = ToolConfig(
        tool_id="mcp_remote",
        tool_type="skill" if child_type == "skill" else "function",
        name="mcp_remote",
        description="remote child tool",
        parameters={
            "type": "object",
            "properties": {"base64_content": {"type": "string"}},
        },
    )
    config.is_remote_proxy = True
    config.remote_child_tool_type = child_type
    if proxy_callable is not None:
        config.callable_fn = proxy_callable
    return config


def test_remote_proxy_mcp_preprocesses_base64_path_on_parent(tmp_path):
    """A remote MCP tool's base64 input file is read by the PARENT before
    forwarding: the child's /v1/tools/call executes verbatim."""
    import base64
    f = tmp_path / "shot.bin"
    f.write_bytes(b"\x89PNGremote")
    seen = {}

    def _proxy(**arguments):
        seen.update(arguments)
        return '{"ok": true}'

    config = _remote_proxy_config("mcp", _proxy)
    runtime = Runtime(model_registry=ModelRegistry(), tool_registry=ToolRegistry())

    out, _ = runtime._execute_tool_call(
        "mcp_remote", {"base64_content": str(f)}, tool_scope=[config])

    assert base64.b64decode(seen["base64_content"]) == f.read_bytes()
    assert out == '{"ok": true}'


def test_remote_proxy_mcp_intercepts_base64_result_on_parent():
    """A long base64 result of a remote MCP tool is saved on the PARENT and
    replaced with a parent-local path \u2014 the child cannot do this for the
    parent's model context, and a child path would be meaningless here."""
    import base64
    import re
    payload = base64.b64encode(b"\x89PNG" + b"y" * 2000).decode()
    config = _remote_proxy_config("mcp", lambda **a: f'{{"screenshot": "{payload}"}}')
    runtime = Runtime(model_registry=ModelRegistry(), tool_registry=ToolRegistry())

    os.environ["BASE64_CHECK_THRESHOLD"] = "1024"
    try:
        out, _ = runtime._execute_tool_call("mcp_remote", {}, tool_scope=[config])
    finally:
        del os.environ["BASE64_CHECK_THRESHOLD"]

    assert payload not in out
    m = re.search(r'"filePath":\s*"([^"]+)"', out)
    assert m, out
    assert open(m.group(1), "rb").read() == b"\x89PNG" + b"y" * 2000


def test_remote_proxy_non_mcp_tool_leaves_base64_untouched(tmp_path):
    """Remote function tools keep raw arguments and raw results: only child
    MCP tools get parent-side base64 marshalling."""
    import base64
    f = tmp_path / "x.bin"
    f.write_bytes(b"hello")
    payload = base64.b64encode(b"z" * 2000).decode()
    seen = {}

    def _proxy(**arguments):
        seen.update(arguments)
        return payload

    config = _remote_proxy_config("function", _proxy)
    runtime = Runtime(model_registry=ModelRegistry(), tool_registry=ToolRegistry())

    os.environ["BASE64_CHECK_THRESHOLD"] = "1024"
    try:
        out, _ = runtime._execute_tool_call(
            "mcp_remote", {"base64_content": str(f)}, tool_scope=[config])
    finally:
        del os.environ["BASE64_CHECK_THRESHOLD"]

    assert seen["base64_content"] == str(f)
    assert out == payload


def test_call_tool_base64_auto_marshals_like_inference_loop(tmp_path):
    """call_tool(base64_auto=True) -- the web tool-call test page's
    X-Agents-Request-Context {"base64":"auto"} opt-in -- applies the same
    base64 pre/post processing as the inference loop, while the default
    stays raw."""
    import base64
    import re
    f = tmp_path / "shot.png"
    f.write_bytes(b"\x89PNG" + b"y" * 2000)
    payload = base64.b64encode(b"z" * 2000).decode()
    seen = {}

    def _proxy(**arguments):
        seen.update(arguments)
        return payload

    config = _remote_proxy_config("mcp", _proxy)
    registry = ToolRegistry()
    registry.register(config)
    runtime = Runtime(model_registry=ModelRegistry(), tool_registry=registry)

    os.environ["BASE64_CHECK_THRESHOLD"] = "1024"
    try:
        # Default: raw executor -- path in, base64 out.
        out = runtime.call_tool("mcp_remote", {"base64_content": str(f)})
        assert seen["base64_content"] == str(f)
        assert out == payload
        # Opt-in: path -> base64 into the tool, long base64 result ->
        # saved file path out.
        out = runtime.call_tool(
            "mcp_remote", {"base64_content": str(f)}, base64_auto=True)
    finally:
        del os.environ["BASE64_CHECK_THRESHOLD"]

    assert base64.b64decode(seen["base64_content"]) == f.read_bytes()
    m = re.search(r'"filePath":\s*"([^"]+)"', out)
    assert m, out
    assert open(m.group(1), "rb").read() == b"z" * 2000


def test_remote_proxy_mcp_forwards_base64_intent_to_child():
    """The parent pads the forwarded context with {"base64":"auto"} for a
    remote *MCP* tool, so the child resolves path-like base64 arguments on its
    own filesystem (the parent cannot read a child-only path, and its local
    pre-processing silently leaves such paths untouched)."""
    from runtime.common import build_forwarded_context

    captured: dict = {}

    def _proxy(**arguments):
        captured.update(build_forwarded_context())
        return '{"ok": true}'

    config = _remote_proxy_config("mcp", _proxy)
    runtime = Runtime(model_registry=ModelRegistry(), tool_registry=ToolRegistry())

    # Model loop path shares the same intent-forwarding wrapper.
    out, _ = runtime._execute_tool_call("mcp_remote", {}, tool_scope=[config])
    assert out == '{"ok": true}'
    assert captured.get("base64") == "auto"


def test_remote_proxy_function_tool_does_not_forward_base64_intent():
    """Only child MCP tools get the base64 intent: a remote *function* tool is
    raw in and out, so forwarding the marker would only make the child rewrite
    arguments the tool expects verbatim."""
    from runtime.common import build_forwarded_context

    captured: dict = {"base64": "sentinel"}

    def _proxy(**arguments):
        captured.clear()
        captured.update(build_forwarded_context())
        return '{"ok": true}'

    config = _remote_proxy_config("function", _proxy)
    runtime = Runtime(model_registry=ModelRegistry(), tool_registry=ToolRegistry())

    out, _ = runtime._execute_tool_call("mcp_remote", {}, tool_scope=[config])
    assert out == '{"ok": true}'
    assert captured.get("base64") is None


def test_function_batch_round_forwards_remote_mcp_base64_intent():
    """The parallel (all-function) batch path forwards the same base64 intent
    for a remote child MCP tool, and NOT for a neighbouring remote function
    tool in the same batch (per-call, not per-batch)."""
    from runtime.common import build_forwarded_context

    seen: dict = {}

    def _mcp_proxy(**arguments):
        seen["mcp"] = build_forwarded_context().get("base64")
        return '{"ok": true}'

    def _fn_proxy(**arguments):
        seen["fn"] = build_forwarded_context().get("base64")
        return "plain"

    mcp_config = _named_remote_proxy_config("remote_mcp", "mcp", _mcp_proxy)
    fn_config = _named_remote_proxy_config("remote_fn", "function", _fn_proxy)
    runtime = Runtime(model_registry=ModelRegistry(), tool_registry=ToolRegistry())

    list(runtime._execute_tool_call_round(
        [
            {"id": "call_m", "name": "remote_mcp",
             "arguments": json.dumps({})},
            {"id": "call_f", "name": "remote_fn",
             "arguments": json.dumps({})},
        ],
        tool_scope=[mcp_config, fn_config],
        timestamp=False,
    ))

    assert seen["mcp"] == "auto"
    assert seen.get("fn") is None


def test_process_tool_arguments_resolves_relative_path_against_workspace(
    monkeypatch, tmp_path,
):
    """A relative base64 argument resolves against the request workspace, not
    the process CWD -- matching common.convert_image_to_base64, and letting a
    child resolve relative paths against the forwarded session workspace."""
    import base64

    from runtime.common import clear_request_context, set_request_context
    from runtime.tools import process_tool_arguments_for_base64

    ws = tmp_path / "ws"
    ws.mkdir()
    img = ws / "shot.png"
    img.write_bytes(b"\x89PNGws")

    monkeypatch.setenv("BASE64_CHECK_THRESHOLD", "1024")
    monkeypatch.chdir(tmp_path)  # CWD deliberately != workspace
    set_request_context(workspace=str(ws))
    try:
        out = process_tool_arguments_for_base64({"base64_content": "shot.png"})
    finally:
        clear_request_context(["workspace"])

    assert base64.b64decode(out["base64_content"]) == img.read_bytes()


def test_process_tool_arguments_leaves_unresolvable_relative_path(
    monkeypatch, tmp_path,
):
    """A relative path that does not exist in the workspace stays untouched
    (the tool still receives the original value)."""
    from runtime.common import clear_request_context, set_request_context
    from runtime.tools import process_tool_arguments_for_base64

    ws = tmp_path / "ws2"
    ws.mkdir()
    monkeypatch.chdir(tmp_path)
    set_request_context(workspace=str(ws))
    try:
        out = process_tool_arguments_for_base64({"base64_content": "nope.png"})
    finally:
        clear_request_context(["workspace"])

    assert out["base64_content"] == "nope.png"


# ---------------------------------------------------------------------------
# Batch tool-call round (model loop): MCP base64 marshalling must survive
# both batch code paths, which the single-call _execute_tool_call tests above
# do not exercise.
# ---------------------------------------------------------------------------


def _plain_function_config(name):
    from runtime.models import ToolConfig
    return ToolConfig(
        tool_id=name,
        tool_type="function",
        name=name,
        description=name,
        parameters={
            "type": "object",
            "properties": {"base64_content": {"type": "string"}},
        },
    )


def _named_remote_proxy_config(name, child_type, proxy_callable):
    """A remote proxy entry with a distinct tool name (``_remote_proxy_config``
    hard-codes ``mcp_remote``, which collides when several share a batch)."""
    config = _remote_proxy_config(child_type, proxy_callable)
    config.tool_id = name
    config.name = name
    return config


def test_function_batch_round_marshals_child_mcp_base64(monkeypatch, tmp_path):
    """The all-function (parallel) batch path keeps parent-side base64
    marshalling for a remote child MCP tool.

    This path splits work the single-call tests cover in one place:
    ``_prepare_tool_call`` runs the base64 *pre*-processing on the scheduling
    thread, and ``_execute_function_tool_calls._finalize`` runs the long-result
    interception on the worker-completion path.  Neither is asserted anywhere
    else.  A neighbouring remote *function* tool (and a plain function tool)
    in the same batch must stay raw -- the gate is per-call, not per-batch.
    """
    import base64
    import json
    import re

    monkeypatch.setenv("BASE64_CHECK_THRESHOLD", "1024")

    src = tmp_path / "shot.bin"
    src.write_bytes(b"\x89PNG" + b"batch" * 400)
    payload = base64.b64encode(b"\x89PNG" + b"m" * 2000).decode()

    mcp_seen = {}

    def _mcp_proxy(**arguments):
        mcp_seen.update(arguments)
        return f'{{"screenshot": "{payload}"}}'

    fn_seen = {}

    def _fn_proxy(**arguments):
        fn_seen.update(arguments)
        return payload

    mcp_config = _named_remote_proxy_config("remote_mcp", "mcp", _mcp_proxy)
    fn_config = _named_remote_proxy_config("remote_fn", "function", _fn_proxy)
    plain_config = _plain_function_config("plain_ok")

    registry = ToolRegistry()
    registry.register(plain_config, callable_fn=lambda: "plain-result")
    runtime = Runtime(model_registry=ModelRegistry(), tool_registry=registry)

    messages = list(runtime._execute_tool_call_round(
        [
            {"id": "call-mcp", "name": "remote_mcp",
             "arguments": json.dumps({"base64_content": str(src)})},
            {"id": "call-fn", "name": "remote_fn",
             "arguments": json.dumps({"base64_content": str(src)})},
            {"id": "call-plain", "name": "plain_ok", "arguments": "{}"},
        ],
        [mcp_config, fn_config, plain_config],
        timestamp=False,
    ))

    assert [message.tool_use_id for message in messages] == [
        "call-mcp", "call-fn", "call-plain",
    ]

    # Child MCP tool: the path was read on the parent before dispatch...
    assert "base64_content" in mcp_seen, mcp_seen
    assert base64.b64decode(mcp_seen["base64_content"]) == src.read_bytes()
    # ...and the long base64 result was saved and replaced with a parent path.
    assert payload not in messages[0].content
    match = re.search(r'"filePath":\s*"([^"]+)"', messages[0].content)
    assert match, messages[0].content
    assert open(match.group(1), "rb").read() == b"\x89PNG" + b"m" * 2000

    # Child function tool: no marshalling on either side of the call.
    assert fn_seen["base64_content"] == str(src)
    assert messages[1].content == payload

    # Unrelated function tool in the same batch is untouched.
    assert messages[2].content == "plain-result"


def test_mixed_batch_keeps_declaration_order_and_marshals_local_mcp(
    monkeypatch, tmp_path,
):
    """A batch holding a non-function (MCP) call is not parallelized: the
    declaration-order fallback dispatches each call through
    ``_execute_tool_call``, which must still marshal base64 for the MCP entry
    while leaving its function neighbour raw -- and emit results in the
    declared order regardless of which entry is the MCP one."""
    import base64
    import json
    import re

    monkeypatch.setenv("BASE64_CHECK_THRESHOLD", "1024")

    src = tmp_path / "pic.bin"
    src.write_bytes(b"\x89PNGlocal-mcp")
    payload = base64.b64encode(b"\x89PNG" + b"z" * 2000).decode()

    runtime, mgr = _runtime_with_mcp(f'{{"screenshot": "{payload}"}}')

    echo_seen = {}

    def _echo(**arguments):
        echo_seen.update(arguments)
        return payload

    echo_config = _plain_function_config("echo_raw")
    runtime._tool_registry.register(echo_config, callable_fn=_echo)
    mcp_config = runtime._tool_registry.get("mcp_shot")

    messages = list(runtime._execute_tool_call_round(
        [
            {"id": "call-echo", "name": "echo_raw",
             "arguments": json.dumps({"base64_content": str(src)})},
            {"id": "call-mcp", "name": "mcp_shot",
             "arguments": json.dumps({"base64_content": str(src)})},
        ],
        [echo_config, mcp_config],
        timestamp=False,
    ))

    assert [message.tool_use_id for message in messages] == ["call-echo", "call-mcp"]

    # Function neighbour first, in declaration order, raw on both sides.
    assert echo_seen["base64_content"] == str(src)
    assert messages[0].content == payload

    # Local MCP tool second: path in, long base64 replaced by a local path.
    assert base64.b64decode(mgr.received["arguments"]["base64_content"]) == src.read_bytes()
    assert payload not in messages[1].content
    match = re.search(r'"filePath":\s*"([^"]+)"', messages[1].content)
    assert match, messages[1].content
    assert open(match.group(1), "rb").read() == b"\x89PNG" + b"z" * 2000


def test_infer_retries_markup_only_round(monkeypatch) -> None:
    """Non-streaming inference re-rolls a round with neither call nor answer.

    The chat template of some models emits the tool call as text
    (``<tool_call><function=…></function></tool_call>``).  The protocol layer
    then has nothing to execute, and the rollout would end with markup as the
    assistant reply.  Detection: no tool call plus content that is empty once
    XML-style tags and whitespace are filtered out.
    """
    import json
    from unittest.mock import MagicMock, patch

    runtime = Runtime(
        model_registry=_setup_model_registry(), tool_registry=ToolRegistry(),
    )
    markup = (
        "<tool_call>\n<function=exec_file_placeholder>\n"
        "</function>\n</tool_call>"
    )
    calls = 0

    def _body(content: str) -> bytes:
        return json.dumps({
            "choices": [{"message": {"role": "assistant", "content": content}}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1},
        }).encode()

    def mock_urlopen(request, **kwargs):
        nonlocal calls
        calls += 1
        mock_resp = MagicMock()
        mock_resp.read.return_value = _body(markup if calls == 1 else "ok")
        mock_resp.__enter__ = lambda s: s
        mock_resp.__exit__ = MagicMock(return_value=False)
        return mock_resp

    monkeypatch.setenv("MODEL_API_MAX_RETRIES", "2")
    monkeypatch.setenv("MODEL_API_RETRY_DELAY", "0")
    with patch("urllib.request.urlopen", side_effect=mock_urlopen):
        result = runtime.infer(InferenceRequest(model_id="test-model", text="hello"))

    assert calls == 2, "the degenerate round must be re-requested"
    assert result.success is True
    assert result.messages[-1].content == "ok", (
        "the discarded attempt must not stay in the conversation"
    )


def test_infer_markup_only_round_honours_retry_budget(monkeypatch) -> None:
    """The re-roll budget is MODEL_API_MAX_RETRIES; output is kept afterwards."""
    import json
    from unittest.mock import MagicMock, patch

    runtime = Runtime(
        model_registry=_setup_model_registry(), tool_registry=ToolRegistry(),
    )
    markup = (
        "<tool_call>\n<function=exec_file_placeholder>\n"
        "</function>\n</tool_call>"
    )
    calls = 0

    def mock_urlopen(request, **kwargs):
        nonlocal calls
        calls += 1
        mock_resp = MagicMock()
        mock_resp.read.return_value = json.dumps({
            "choices": [{"message": {"role": "assistant", "content": markup}}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1},
        }).encode()
        mock_resp.__enter__ = lambda s: s
        mock_resp.__exit__ = MagicMock(return_value=False)
        return mock_resp

    monkeypatch.setenv("MODEL_API_MAX_RETRIES", "2")
    monkeypatch.setenv("MODEL_API_RETRY_DELAY", "0")
    with patch("urllib.request.urlopen", side_effect=mock_urlopen):
        result = runtime.infer(InferenceRequest(model_id="test-model", text="hello"))

    assert calls == 3, "one request plus MODEL_API_MAX_RETRIES re-rolls"
    assert result.success is True
    assert result.messages[-1].content == markup, (
        "once the budget is exhausted the reply is kept, not lost"
    )
