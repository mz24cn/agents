"""聚合语料预算与选料顺序（标签聚合 / 工作区聚合共用同一套）。

这一层过去没有测试，于是"60 000 字符"这种写死的上限一路活到 446 会话的工作区上：
拼出 1 605 911 字符只装进最前二十几个会话，文档里却写着 446 个成员。测试因此盯三件事：

  * **预算口径**必须与上下文压缩同源：SUMMARY 模型 ``max_context`` 减去输出预留，
    再除以该模型**实测**的估算→实际系数；窗口取「注册表配置」与「端点实测」里更小的
    那个；窗口未知退回默认值；窗口再小也有下限；
  * **选料顺序**：按最终会话时间（``last_inference_at``）倒序，已生成 summary.md /
    memory.md 的会话优先，预算没用完才补 conversation 首尾摘录；被省略的成员进
    ``omitted_session_ids``，语料开头留标记 —— 摘要不能再替没装进去的会话背书；
  * **标签与工作区同路**：同一批成员、同一模型窗口，两边算出的预算与覆盖集必须一致。

预算数字不写死在断言里：先用"无限预算"量出语料的真实成本，再用它去卡后面的用例，
这样估算器改了也不会假失败。
"""
from __future__ import annotations

import json

import pytest

from runtime import aggregate_material as am
from runtime import label_store, workspace_store
from runtime.common import estimate_llm_tokens

WS = "/w/big"
WS_KEY = "local||/w/big"
#: 语料块刻意做到几千 token：退化摘要的护栏（DEGRADED_SUMMARY_TOKENS=2000）才有
#: 东西可切，覆盖裁剪也不是零成本的边界情况。
DOC_CHARS = 1200


class _Cfg:
    def __init__(self, model_id, max_context):
        self.model_id = model_id
        self.max_context = max_context


class _Registry:
    """最小模型注册桩：只回答 SUMMARY label 对应的那一条。"""

    def __init__(self, cfg):
        self._cfg = cfg

    def get(self, key):
        return self._cfg if key == "summary" else None


def _mgr(chats_dir, cfg=None):
    from runtime.session_manager import SessionManager

    return SessionManager(str(chats_dir),
                          model_registry=(_Registry(cfg) if cfg else None))


def _session(chats, sid, *, last_inference_at, docs=None):
    """一个会话：conversation.json（+ 可选已生成的 summary.md/memory.md）。"""
    d = chats / sid
    d.mkdir(parents=True, exist_ok=True)
    (d / "conversation.json").write_text(json.dumps({
        "meta": {"session_id": sid, "workspace": WS, "created_at": last_inference_at},
        "messages": [{"role": "user", "content": f"{sid} 的问题"},
                     {"role": "assistant", "content": "结论。"}],
    }, ensure_ascii=False), "utf-8")
    for name, text in (docs or {}).items():
        (d / name).write_text(text, "utf-8")


def _write_index(chats, entries) -> None:
    (chats / "index.json").write_text(json.dumps(entries, ensure_ascii=False), "utf-8")


# ---------------------------------------------------------------------------
# 预算：与压缩同一个算式
# ---------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def _isolated_endpoint_observations(monkeypatch):
    """端点窗口观测是进程级全局；换成空表，别的用例记下的窗口不会串进这里的断言。"""
    from runtime import common as runtime_common

    monkeypatch.setattr(runtime_common, "_context_window_observations", {})


def test_budget_follows_summary_model_window(tmp_path):
    mgr = _mgr(tmp_path, _Cfg("sum-mod", 196_608))
    b = am.material_budget(mgr, overhead_tokens=300)
    assert b["model_id"] == "sum-mod" and b["model_window"] == 196_608
    # 与 context_manager 的压缩预算口径一致：窗口 - 一次性成功所需的输出预留
    from runtime.context_manager import _COMPRESSION_OUTPUT_RESERVE

    assert b["raw_budget_tokens"] == 196_608 - _COMPRESSION_OUTPUT_RESERVE
    assert b["budget_tokens"] == 196_608 - _COMPRESSION_OUTPUT_RESERVE - 300
    assert b["source"] == "summary_model_window"


def test_budget_divides_by_measured_calibration(tmp_path, monkeypatch):
    """压缩那边实测过：196 608 token 的会话被估成 179 454 —— 不除系数就会被端点拒。"""
    from runtime import common as runtime_common

    monkeypatch.setitem(runtime_common._prompt_token_factors, "sum-mod", 2.0)
    mgr = _mgr(tmp_path, _Cfg("sum-mod", 196_608))
    b = am.material_budget(mgr)
    from runtime.context_manager import _COMPRESSION_OUTPUT_RESERVE

    assert b["calibration"] == 2.0
    assert b["raw_budget_tokens"] == (196_608 - _COMPRESSION_OUTPUT_RESERVE) // 2


def test_budget_falls_back_when_window_unknown(tmp_path):
    for cfg in (None, _Cfg("sum-mod", 0)):
        b = am.material_budget(_mgr(tmp_path, cfg))
        assert b["model_window"] == 0
        assert b["source"] == "window_unknown_default"
        assert b["budget_tokens"] == am.DEFAULT_MATERIAL_TOKENS


def test_tiny_window_still_gets_a_floor(tmp_path):
    """4K 窗口的本地模型减掉输出预留会是 0 —— 那种情况下聚合仍要能出活。"""
    b = am.material_budget(_mgr(tmp_path, _Cfg("sum-mod", 4096)), overhead_tokens=9999)
    assert b["raw_budget_tokens"] == 0
    assert b["budget_tokens"] == am.MIN_MATERIAL_TOKENS


def test_endpoint_observed_window_shrinks_the_budget(tmp_path):
    """注册表写 196 608，端点却在 131 072 拒过一次 —— 语料按 131 072 装。

    发送前守卫早就按实测窗口收着了，聚合此前只看注册表：于是它按一个端点根本不认的
    窗口去装语料，装完照样被拒。
    """
    from runtime import common as runtime_common
    from runtime.context_manager import _COMPRESSION_OUTPUT_RESERVE

    runtime_common.record_context_window_observation("sum-mod", 131_072)
    b = am.material_budget(_mgr(tmp_path, _Cfg("sum-mod", 196_608)))
    assert b["configured_window"] == 196_608 and b["observed_window"] == 131_072
    assert b["model_window"] == 131_072
    assert b["raw_budget_tokens"] == 131_072 - _COMPRESSION_OUTPUT_RESERVE


def test_observation_only_ever_makes_the_window_tighter(tmp_path):
    """观测比配置大 → 忽略；注册表留空 → 观测顶上，不该退回拍脑袋的默认值。"""
    from runtime import common as runtime_common

    runtime_common.record_context_window_observation("sum-mod", 131_072)
    wider = am.material_budget(_mgr(tmp_path, _Cfg("sum-mod", 1_000_000)))
    assert wider["model_window"] == 131_072        # 注册表吹大的窗口不作数
    assert wider["source"] == "summary_model_window"

    blank = am.material_budget(_mgr(tmp_path, _Cfg("sum-mod", 0)))
    assert blank["configured_window"] == 0 and blank["model_window"] == 131_072
    assert blank["source"] == "summary_model_window"


# ---------------------------------------------------------------------------
# 选料：时间倒序 + 已有概要优先 + 不够再补首尾摘录
# ---------------------------------------------------------------------------

CORPUS = {
    # (last_inference_at, docs)
    "s_plain_new": ("2026-11-20T10:00:00", None),              # 最新，但没概要
    "s_doc_mid": ("2026-11-18T10:00:00", {"summary.md": "甲" * DOC_CHARS}),
    "s_doc_new": ("2026-11-19T10:00:00", {"summary.md": "乙" * DOC_CHARS,
                                          "memory.md": "记忆乙" * (DOC_CHARS // 3)}),
    "s_plain_old": ("2026-11-01T10:00:00", None),
}
DOC_IDS = [sid for sid, (_, docs) in CORPUS.items() if docs]


def _corpus(tmp_path, label="标签"):
    for sid, (stamp, docs) in CORPUS.items():
        _session(tmp_path, sid, last_inference_at=stamp, docs=docs)
    _write_index(tmp_path, {sid: {"session_id": sid, "title": f"标题{sid}",
                                  "last_inference_at": stamp, "labels": [label]}
                            for sid, (stamp, _) in CORPUS.items()})


def _index(chats):
    return json.loads((chats / "index.json").read_text("utf-8"))


def test_order_is_newest_first(tmp_path):
    _corpus(tmp_path)
    assert am.newest_first(list(CORPUS), _index(tmp_path)) == [
        "s_plain_new", "s_doc_new", "s_doc_mid", "s_plain_old"]


def test_sid_order_when_index_has_no_entry(tmp_path):
    """index 缺条目时退回 sid 字典序（sid 即 YYMMDD_HHMMSS）也是"新的先"。"""
    _corpus(tmp_path)
    assert am.newest_first(list(CORPUS), {}) == sorted(CORPUS, reverse=True)


def test_material_is_big_enough_to_exercise_the_cut(tmp_path):
    """先确认这份语料本身够大：后面的裁剪用例不是空转。"""
    _corpus(tmp_path)
    full = am.build_material(str(tmp_path), list(CORPUS), _index(tmp_path), 10 ** 6)
    assert sorted(full["covered"]) == sorted(CORPUS)
    assert full["omitted"] == [] and full["truncated_blocks"] == 0
    assert full["tokens"] > 2 * am.MIN_MATERIAL_TOKENS
    assert full["sessions_with_docs"] == 2 and full["sessions_from_excerpts"] == 2
    assert "未生成概要/记忆" in full["merged"]
    # 摘录也按时间倒序补：新的那个排在旧的前面
    assert full["merged"].index("s_plain_new（") < full["merged"].index("s_plain_old（")


def test_docs_come_first_even_though_a_plain_session_is_newer(tmp_path):
    """已有 summary/memory 的先装：预算恰好够两块文档素材时，更新的无概要会话也不占位。"""
    _corpus(tmp_path)
    index = _index(tmp_path)
    docs_cost = am.build_material(str(tmp_path), DOC_IDS, index, 10 ** 6)["tokens"]
    mat = am.build_material(str(tmp_path), list(CORPUS), index, docs_cost)
    assert mat["covered"] == ["s_doc_new", "s_doc_mid"]
    assert mat["omitted"] == ["s_plain_new", "s_plain_old"]
    assert mat["sessions_with_docs"] == 2 and mat["sessions_from_excerpts"] == 0
    assert mat["truncated_blocks"] == 0
    # 语料开头必须告诉模型"这是部分成员"，否则摘要会替没装进来的会话背书
    assert mat["merged"].startswith("[...") and "未纳入" in mat["merged"].split("\n\n")[0]


def test_cut_block_is_head_tail_truncated_and_ledger_stays_clean(tmp_path):
    """半截语料的预算：一块按剩余预算头尾截断，账本不重不漏。"""
    _corpus(tmp_path)
    index = _index(tmp_path)
    docs_cost = am.build_material(str(tmp_path), DOC_IDS, index, 10 ** 6)["tokens"]
    mat = am.build_material(str(tmp_path), list(CORPUS), index, docs_cost // 2)
    assert mat["covered"] and mat["truncated_blocks"] >= 1
    assert "characters omitted" in mat["merged"]
    assert set(mat["covered"]) | set(mat["omitted"]) == set(CORPUS)
    assert not set(mat["covered"]) & set(mat["omitted"])
    # 头尾截断按"每 token 多少字符"比例切（与压缩路径同一个 helper），
    # 估算是比例式的，收尾可能高出几 token —— 卡的是量级，不是精确到个位。
    assert mat["tokens"] <= docs_cost // 2 + 64


# ---------------------------------------------------------------------------
# 标签聚合与工作区聚合同一套（含退化摘要不再吞下整份语料）
# ---------------------------------------------------------------------------

def _v10_workspace_tree(sids):
    return {"version": 10, "stats": {}, "tree": [
        {"id": 2, "name": "工作区", "type": "workspace", "session_count": len(sids),
         "children": [
             {"id": 1, "name": "本地", "type": "environment", "environment": "local",
              "environment_id": "", "session_count": len(sids), "children": [
                  {"id": 1, "name": "big", "type": "workspace", "workspace": WS,
                   "environment": "local", "environment_id": "",
                   "workspace_key": WS_KEY, "session_count": len(sids),
                   "children": list(sids), "stats": {}}], "stats": {}},
         ], "stats": {}},
    ]}


@pytest.fixture()
def shared_corpus(tmp_path, monkeypatch):
    """同一批成员同时挂在标签根（走 index 回退）与工作区节点下。"""
    _corpus(tmp_path)
    (tmp_path / "tree.json").write_text(
        json.dumps(_v10_workspace_tree(list(CORPUS)), ensure_ascii=False), "utf-8")
    monkeypatch.setattr(label_store, "labels_dir", lambda: str(tmp_path / "labels"))
    monkeypatch.setattr(workspace_store, "workspace_docs_dir",
                        lambda: str(tmp_path / "workspace_docs"))
    return tmp_path


def _summarize_both(corpus, window):
    ws_doc = workspace_store.summarize_workspace(
        _mgr(corpus, _Cfg("sum-mod", window)), "local", WS,
        llm=lambda p: '{"summary": "S", "memory": "M"}')
    lb_doc = label_store.summarize_label(
        "标签", _mgr(corpus, _Cfg("sum-mod", window)),
        llm=lambda p: '{"summary": "S", "memory": "M"}')
    return ws_doc, lb_doc


def test_big_window_covers_every_member(shared_corpus):
    """换一台窗口大的 summary 模型就应该真的多装会话 —— 不是仍卡在某个字符数上。"""
    ws_doc, lb_doc = _summarize_both(shared_corpus, 196_608)
    for doc in (ws_doc, lb_doc):
        agg = doc["aggregate"]
        assert agg["omitted_count"] == 0
        assert agg["covered_count"] == len(CORPUS)
        assert agg["sessions_with_docs"] == 2
        assert doc["session_ids"] and set(doc["session_ids"]) == set(CORPUS)
        assert doc["summary"] == "S" and doc["memory"] == "M"


def test_label_and_workspace_share_budget_and_coverage(shared_corpus):
    """同一批成员 + 同一模型窗口 → 预算与覆盖集必须一模一样（"同一套方法"的硬判据）。

    窗口小到会触发语料下限（``MIN_MATERIAL_TOKENS``），于是成员全集大于覆盖集是常态：
    两边**必须**在同一处切、切出同一批成员，否则同一批会话在两个入口下会得到两份
    互相矛盾的摘要。
    """
    ws_doc, lb_doc = _summarize_both(shared_corpus, 18_000)
    ws_agg, lb_agg = ws_doc["aggregate"], lb_doc["aggregate"]
    for agg in (ws_agg, lb_agg):
        assert agg["summary_model"] == "sum-mod" and agg["model_window"] == 18_000
        assert agg["budget_source"] == "summary_model_window"
        # 三个窗口分开记：注册表说的、端点实测的、最终按哪个算的
        assert agg["configured_window"] == 18_000 and agg["observed_window"] == 0
        assert agg["covered_count"] + agg["omitted_count"] == len(CORPUS)
        assert agg["covered_session_ids"][:1] == ["s_doc_new"]   # 时间倒序、文档优先
    # 同一算式：raw 预算（窗口-输出预留，再除以实测系数）必须一模一样，
    # 只有各自的 prompt 骨架不同 → 语料预算差几十 token 是应该的。
    assert ws_agg["raw_budget_tokens"] == lb_agg["raw_budget_tokens"]
    for agg in (ws_agg, lb_agg):
        assert agg["budget_tokens"] \
            == agg["raw_budget_tokens"] - agg["overhead_tokens"]
    assert abs(ws_agg["budget_tokens"] - lb_agg["budget_tokens"]) <= 64
    assert ws_agg["covered_session_ids"] == lb_agg["covered_session_ids"]
    assert ws_agg["omitted_session_ids"] == lb_agg["omitted_session_ids"]
    assert ws_agg["omitted_count"] > 0            # 窗口小到真的被裁了


def test_prompt_states_the_coverage_it_actually_has(shared_corpus):
    """prompt 里"多少个会话"必须是真覆盖数，不能拿成员全集充数。"""
    prompts = []

    def llm(prompt):
        prompts.append(prompt)
        return '{"summary": "S", "memory": "M"}'

    label_store.summarize_label("标签", _mgr(shared_corpus, _Cfg("sum-mod", 18_000)),
                                llm=llm)
    (prompt,) = prompts
    covered = len(CORPUS) if "纳入的 4 个" in prompt else \
        int(prompt.split("纳入的 ")[1].split(" 个")[0])
    assert "4 个会话中按最终会话时间倒序纳入的" in prompt
    assert covered < len(CORPUS)                 # 小窗口 → 真被裁了
    assert "[... 按最终会话时间倒序" in prompt    # 语料里也留了标记


def test_degraded_summary_is_bounded_not_the_whole_material(shared_corpus):
    """LLM 失败时不能退回整份语料：那份文档会被"发起新会话"注入 system。"""
    mgr = _mgr(shared_corpus, _Cfg("sum-mod", 196_608))
    doc = label_store.summarize_label("标签", mgr, llm=lambda p: "")
    agg = doc["aggregate"]
    assert agg["degraded"] is True
    assert agg["material_tokens"] > label_store.DEGRADED_SUMMARY_TOKENS
    assert estimate_llm_tokens(doc["summary"]) \
        <= label_store.DEGRADED_SUMMARY_TOKENS + 8
    assert "characters omitted" in doc["summary"]     # 是被切过的，不是原样拼回

    # 有输出就不算退化（哪怕不是 JSON）：护栏不能顺手把可用结果也切掉
    ok = workspace_store.summarize_workspace(mgr, "local", WS,
                                             llm=lambda p: "非 JSON 的一段话")
    assert ok["aggregate"]["degraded"] is False
    assert ok["summary"] == "非 JSON 的一段话"

def test_material_scales_with_model_window_no_fixed_char_cap(tmp_path,
                                                             monkeypatch):
    """语料规模跟着 SUMMARY 模型窗口走，不再有写死的字符上限。

    同一份语料（40 会话 × 4000 字符 ≈ 16 万 token）灌进三种窗口：窗口越大装得越多；
    最大窗口下语料总量是旧版那道 60 000 字符硬砍的两倍多 —— 旧版只能装 15 个左右，
    现在 40 个全进。``/cc/agents`` 那 446 个会话同理：换 192K 的 summary 模型就能从
    162 个涨到 700 多个，这才是"按上下文换算"要解决的问题。
    """
    big = {f"s{index:02d}": (f"2026-11-{20 - index % 20:02d}T10:00:00",
                             {"summary.md": "内" * 4000})
           for index in range(40)}
    for sid, (stamp, docs) in big.items():
        _session(tmp_path, sid, last_inference_at=stamp, docs=docs)
    _write_index(tmp_path, {sid: {"session_id": sid, "title": f"标题{sid}",
                                  "last_inference_at": stamp, "labels": ["标签"]}
                            for sid, (stamp, _) in big.items()})
    (tmp_path / "tree.json").write_text(
        json.dumps(_v10_workspace_tree(list(big)), ensure_ascii=False), "utf-8")
    monkeypatch.setattr(label_store, "labels_dir", lambda: str(tmp_path / "labels"))
    monkeypatch.setattr(workspace_store, "workspace_docs_dir",
                        lambda: str(tmp_path / "workspace_docs"))

    seen = []
    for window in (17_000, 40_000, 196_608):
        _ws_doc, lb_doc = _summarize_both(tmp_path, window)
        blk = lb_doc["aggregate"]
        assert blk["chars"] == blk["material_chars"]      # 没有第二道字符硬砍
        assert blk["material_tokens"] <= blk["budget_tokens"] + 64
        seen.append((blk["budget_tokens"], blk["material_tokens"],
                     blk["covered_count"], blk["omitted_count"]))

    assert [s[1] for s in seen] == sorted(t for _, t, _, _ in seen)  # 单调递增
    assert seen[0][2] < seen[1][2] < seen[2][2]                     # 装得更多
    assert seen[0][2] == 1 and seen[2][3] == 0     # 小窗口只 1 个 / 大窗口全覆盖
    assert seen[2][1] > 2 * 60_000       # 语料远超旧版 60 000 字符（≈token）硬砍
