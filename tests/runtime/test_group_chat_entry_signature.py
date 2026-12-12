"""公开入口 ``run_group_chat_stream_gen`` 的签名契约（R11）。

报告 §4 R11 说这个入口只是把 19 个 keyword-only 参数原样转手给私有的
``_run_group_chat_stream_gen``：公开签名 + 转发调用 + 实现签名，同一份清单要同步
维护三处，加参数时漏掉任何一处都会**静默丢掉**一个参数（handler 传了、实现收不到）。

这一轮的消重方式是把实现搬进门面这个名字里 —— 签名只有一份、零转手。**没有**采用
报告建议的 ``**kwargs`` / ``dataclass`` 收口：那会让公开签名退化成 ``(**kwargs)``，
``inspect.signature`` / ``help()`` / IDE 补全 / 装饰器转发都看不到参数名与默认值。
这个文件就是钉住这件事的守卫：

  * 参数名、顺序、默认值与改动前的公开入口逐一对齐（下面 ``CONTRACT`` 是基线）；
  * 全部 keyword-only，且**没有** ``*args`` / ``**kwargs`` 兜底；
  * 参数写错在调用点立刻 TypeError（generator function 的参数绑定发生在调用时）；
  * 惰性不变：调用只创建 generator，body 要到第一次 ``next()`` 才跑；
  * 公开 ``__doc__`` 仍然把那几个 gate/heartbeat 参数讲清楚；
  * 模块里不再存在第二份实现（没有 ``_run_group_chat_stream_gen``）；
  * handler 那个生产调用点传的关键字全都在这份签名里。
"""

import ast
import inspect
from pathlib import Path

import pytest

from runtime import group_chat as gc

# 基线：重构前 ``run_group_chat_stream_gen`` 的公开签名（名字、默认值）。
# 有意改签名时，这里和 runtime/group_chat.py 要一起改 —— 这就是原来「两份清单」
# 会静默漂移的那个点，现在由测试挡住。
CONTRACT: list = [
    ("runtime", inspect.Parameter.empty),
    ("mentioned_agent_ids", inspect.Parameter.empty),
    ("all_agent_ids", inspect.Parameter.empty),
    ("original_messages", inspect.Parameter.empty),
    ("base_request", inspect.Parameter.empty),
    ("cancel_event", None),
    ("sse_callback", None),
    ("sse_heartbeat", None),
    ("context_manager", inspect.Parameter.empty),
    ("session_id", inspect.Parameter.empty),
    ("agent_manager", inspect.Parameter.empty),
    ("model_id", inspect.Parameter.empty),
    ("tool_ids", inspect.Parameter.empty),
    ("session_ready", None),
    ("max_rounds", 5),
    ("interject_gate", None),
    ("boundary_gate", None),
    ("close_gate", None),
    ("exit_state", None),
    ("initial_turns", None),
]

PARAMS = inspect.signature(gc.run_group_chat_stream_gen).parameters


def _required_names() -> set:
    return {n for n, d in CONTRACT if d is inspect.Parameter.empty}


def test_parameter_names_and_order_are_the_public_contract():
    assert list(PARAMS) == [name for name, _default in CONTRACT]


def test_defaults_are_the_public_contract_and_written_once():
    for name, default in CONTRACT:
        assert PARAMS[name].default is default or PARAMS[name].default == default, name
    # 这些是「入口可省」的参数：以前默认值写在入口签名上，签名合并后仍要在。
    assert PARAMS["max_rounds"].default == 5
    for name in ("cancel_event", "sse_callback", "sse_heartbeat", "session_ready",
                 "interject_gate", "boundary_gate", "close_gate", "exit_state",
                 "initial_turns"):
        assert PARAMS[name].default is None


def test_signature_is_not_degraded_to_kwargs():
    """公开签名必须是显式参数表：没有 VAR_KEYWORD / VAR_POSITIONAL。"""
    for param in PARAMS.values():
        assert param.kind is inspect.Parameter.KEYWORD_ONLY, (
            f"{param.name} 变成了 {param.kind}：公开签名不能再靠转手/收口维持"
        )
    sig = inspect.signature(gc.run_group_chat_stream_gen)
    assert sig.parameters.get("kwargs") is None
    assert sig.return_annotation == "Generator[Message, None, None]"


def test_annotations_survive():
    """注解也是接口的一部分（模块有 ``from __future__ import annotations``，
    所以拿到的是源码里的字符串）。"""
    expected = {
        "mentioned_agent_ids": "list[str]",
        "all_agent_ids": "list[str]",
        "original_messages": "list[Message]",
        "base_request": "InferenceRequest",
        "session_id": "str",
        "model_id": "str",
        "tool_ids": "list[str]",
        "session_ready": "Optional[Callable[[], bool]]",
        "max_rounds": "int",
        "exit_state": "Optional[dict]",
        "initial_turns": "Optional[list]",
    }
    for name, annotation in expected.items():
        assert PARAMS[name].annotation == annotation, name


def test_the_docstring_still_documents_the_optional_gates():
    doc = inspect.getdoc(gc.run_group_chat_stream_gen) or ""
    for token in ("sse_callback", "sse_heartbeat", "interject_gate", "boundary_gate",
                  "exit_state", "initial_turns"):
        assert token in doc, token
    assert "Yields" in doc


def test_there_is_no_second_copy_of_the_parameter_list():
    """实现只有一份：不再有「公开入口 → 私有实现」的 20 参转手。"""
    assert not hasattr(gc, "_run_group_chat_stream_gen")
    src = Path(gc.__file__).resolve().read_text(encoding="utf-8")
    tree = ast.parse(src)
    defs = [
        node.name for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef) and "group_chat_stream_gen" in node.name
    ]
    assert defs == ["run_group_chat_stream_gen"]


class TestCallContract:
    """调用点语义：keyword-only、拼写错误当场炸、惰性。"""

    @staticmethod
    def _kwargs(**overrides):
        kwargs = {name: object() for name, _default in CONTRACT}
        kwargs.update(overrides)
        return kwargs

    def test_positional_call_is_rejected(self):
        with pytest.raises(TypeError):
            gc.run_group_chat_stream_gen(object())

    def test_unknown_keyword_fails_at_the_call_site(self):
        with pytest.raises(TypeError) as exc:
            gc.run_group_chat_stream_gen(**self._kwargs(no_such_gate=object()))
        assert "no_such_gate" in str(exc.value)

    @pytest.mark.parametrize("missing", sorted(_required_names()))
    def test_each_required_parameter_is_actually_required(self, missing):
        kwargs = self._kwargs()
        kwargs.pop(missing)
        with pytest.raises(TypeError) as exc:
            gc.run_group_chat_stream_gen(**kwargs)
        assert missing in str(exc.value)

    @pytest.mark.parametrize("omitted", [n for n, d in CONTRACT if d is not inspect.Parameter.empty])
    def test_every_defaulted_parameter_can_be_omitted(self, omitted):
        """省略任一可省参数都必须在**调用点**成立（默认值由签名自己补）。"""
        kwargs = {n: object() for n, _d in CONTRACT if n != omitted}
        gen = gc.run_group_chat_stream_gen(**kwargs)
        # 不跑 body，只确认调用本身没炸；generator 关掉以免留下悬挂状态。
        gen.close()

    def test_calling_it_does_not_run_the_body(self):
        """惰性：调用只创建 generator，body 要到第一次 ``next()`` 才跑。

        用 ``inspect.getgeneratorstate`` 直接看状态，不去真的推进它 —— 这个函数
        一旦跑起来就会拉线程、调 runtime，参数全是 ``object()``，跑一半反而会把
        无关的失败当成断言对象。
        """
        gen = gc.run_group_chat_stream_gen(**self._kwargs())
        assert inspect.isgenerator(gen)
        assert inspect.getgeneratorstate(gen) == "GEN_CREATED"
        gen.close()
        assert inspect.getgeneratorstate(gen) == "GEN_CLOSED"


def test_the_production_call_site_only_passes_known_parameters():
    """``handler_infer.py`` 里那个生产调用点不能带着签名里没有的参数。"""
    src = Path(gc.__file__).resolve().parent / "handler_infer.py"
    tree = ast.parse(src.read_text(encoding="utf-8"))
    calls = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and getattr(node.func, "id", "") == "run_group_chat_stream_gen"
    ]
    assert calls, "handler_infer.py 里应当还有 run_group_chat_stream_gen 调用"
    for call in calls:
        passed = {kw.arg for kw in call.keywords if kw.arg}
        assert passed, "生产调用点必须全部用关键字"
        unknown = passed - set(PARAMS)
        assert not unknown, f"handler 传了签名里没有的参数: {sorted(unknown)}"
        missing = _required_names() - passed
        assert not missing, f"handler 漏传了必填参数: {sorted(missing)}"
