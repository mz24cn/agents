"""工作区聚合后端的身份与契约测试。

分工：tests/test_category_tree_builder.py 与 tests/test_session_fact_roots.py 管
森林形状（小 workspace 扁平、大 workspace 分类副本、搬迁收敛）；这里管聚合侧：

  * **身份**：规范化 environment+workspace 复合键是唯一寻址键 —— 同一个路径在两个
    执行环境下是两份文档、两组成员，绝不串；
  * **实时性**：文档里的 session_ids 是生成时快照，成员变动必须显式暴露
    （missing/added/stale），而不是把残缺摘要当完整上下文用；
  * **节点优先于众数**：聚合 config 只能补 model/agent/tool，不能改写用户选中节点
    的 environment/workspace；环境解析不到必须给出可报错的信号，不得静默降为本地；
  * **workspace_origin 独立标记**：与 labels / source_labels 完全分离，且工作区来源
    系统消息在首轮合并里不被代理提示词覆盖（顺序契约与标签一致）。
"""
from __future__ import annotations

import json

import pytest

from runtime import workspace_store
from runtime.session_manager import SessionManager
from runtime.system_context import (
    LABEL_ORIGIN_KEY, WORKSPACE_ORIGIN_KEY, label_origin_of,
    merge_first_turn_system_messages, workspace_origin_of)
from tests.runtime.test_server import (  # noqa: F401  (server fixture + HTTP harness)
    _get, _post, registries, runtime, server)

LOCAL_WS = "/w/same"
REMOTE_ENV = "http://10.0.0.1:8080"
LOCAL_KEY = "local||/w/same"
REMOTE_KEY = "10.0.0.1:8080||/w/same"


# ---------------------------------------------------------------------------
# 语料：同一个 /w/same 同时挂在本地与远程环境下
# ---------------------------------------------------------------------------

def _tree_doc() -> dict:
    """v10 森林片段：工作区根下两个环境层，各自一个 /w/same 目录节点。"""
    return {
        "version": 10,
        "stats": {},
        "tree": [
            {"id": 1, "name": "主题", "type": "category", "session_count": 3,
             "children": [
                 {"id": 1, "name": "运行时", "type": "category", "session_count": 3,
                  "children": ["s_local_1", "s_local_2", "s_remote_1"], "stats": {}},
             ]},
            {"id": 2, "name": "工作区", "type": "workspace", "session_count": 3,
             "children": [
                 {"id": 1, "name": "本地", "type": "environment", "environment": "local",
                  "environment_id": "", "session_count": 2, "children": [
                      {"id": 1, "name": "same", "type": "workspace", "workspace": LOCAL_WS,
                       "environment": "local", "environment_id": "",
                       "workspace_key": LOCAL_KEY, "session_count": 2,
                       "children": ["s_local_1", "s_local_2"], "stats": {}},
                  ], "stats": {}},
                 {"id": 2, "name": "10.0.0.1:8080", "type": "environment",
                  "environment": "10.0.0.1:8080", "environment_id": REMOTE_ENV,
                  "session_count": 1, "children": [
                      {"id": 1, "name": "same", "type": "workspace", "workspace": LOCAL_WS,
                       "environment": "10.0.0.1:8080", "environment_id": REMOTE_ENV,
                       "workspace_key": REMOTE_KEY, "session_count": 1,
                       "children": ["s_remote_1"], "stats": {}},
                  ], "stats": {}},
             ], "stats": {}},
        ],
    }


def _conversation(sid: str, workspace: str, remote_env: str = "",
                  model_id: str = "m-a") -> dict:
    meta = {"session_id": sid, "workspace": workspace, "model_id": model_id,
            "agent_ids": ["a-1"], "tool_ids": ["search_files"],
            "created_at": "2026-11-20T10:00:00"}
    if remote_env:
        meta["remote_env"] = remote_env
    return {"meta": meta,
            "messages": [{"role": "user", "content": f"{sid} 的问题"},
                         {"role": "assistant", "content": f"{sid} 的结论"}]}


@pytest.fixture()
def corpus(tmp_path, monkeypatch):
    """独立 chats_dir + 独立 workspace_docs 目录（默认落 DATA_DIR，测试必须挪走）。"""
    for sid, remote in (("s_local_1", ""), ("s_local_2", ""), ("s_remote_1", REMOTE_ENV)):
        d = tmp_path / sid
        d.mkdir(parents=True, exist_ok=True)
        (d / "conversation.json").write_text(
            json.dumps(_conversation(sid, LOCAL_WS, remote), ensure_ascii=False),
            "utf-8")
    (tmp_path / "tree.json").write_text(json.dumps(_tree_doc(), ensure_ascii=False),
                                        "utf-8")
    monkeypatch.setattr(workspace_store, "workspace_docs_dir",
                        lambda: str(tmp_path / "workspace_docs"))
    return tmp_path


def _mgr(chats_dir) -> SessionManager:
    return SessionManager(str(chats_dir))


def _stub_llm(payload: str):
    def llm(prompt: str) -> str:
        llm.prompts.append(prompt)
        return payload

    llm.prompts = []
    return llm


# ---------------------------------------------------------------------------
# 身份：复合键是唯一真源
# ---------------------------------------------------------------------------

def test_composite_key_separates_same_path_across_environments(corpus):
    mgr = _mgr(corpus)
    assert workspace_store.normalize_key("local", LOCAL_WS) == LOCAL_KEY
    assert workspace_store.normalize_key(REMOTE_ENV, LOCAL_WS) == REMOTE_KEY
    # 规范化：空/Local/带 scheme 的写法落到同一个键，尾分隔符不参与寻址
    assert workspace_store.normalize_key("", LOCAL_WS + "/") == LOCAL_KEY
    assert workspace_store.normalize_key(REMOTE_ENV, " " + LOCAL_WS + " ") == REMOTE_KEY

    assert workspace_store.workspace_session_ids(mgr, "local", LOCAL_WS) == \
        ["s_local_1", "s_local_2"]
    assert workspace_store.workspace_session_ids(mgr, REMOTE_ENV, LOCAL_WS) == \
        ["s_remote_1"]
    # 不同环境同路径：文档路径也必须不同（否则成员/摘要互相覆盖）
    assert workspace_store.workspace_doc_path(LOCAL_KEY) != \
        workspace_store.workspace_doc_path(REMOTE_KEY)


def test_summarize_writes_one_doc_per_composite_key(corpus):
    mgr = _mgr(corpus)
    llm = _stub_llm('{"summary": "本地该目录做过 A", "memory": "- 要点 A"}')
    doc = workspace_store.summarize_workspace(mgr, "local", LOCAL_WS, llm=llm)
    assert doc["workspace_key"] == LOCAL_KEY
    assert doc["environment"] == "local"
    assert doc["workspace"] == LOCAL_WS
    assert doc["session_ids"] == ["s_local_1", "s_local_2"]
    assert doc["session_count"] == 2
    assert doc["summary"] == "本地该目录做过 A"
    assert doc["memory"] == "- 要点 A"
    # 聚合 prompt 带上身份键，避免跨环境混料
    assert len(llm.prompts) == 1 and LOCAL_KEY in llm.prompts[0]
    assert workspace_store.load_workspace_doc(LOCAL_KEY) is not None
    assert workspace_store.load_workspace_doc(REMOTE_KEY) is None
    # 远程同名目录是另一份文档
    remote = workspace_store.summarize_workspace(
        mgr, REMOTE_ENV, LOCAL_WS,
        llm=_stub_llm('{"summary": "远程同路径的另一批会话", "memory": "- 远程"}'))
    assert remote["session_ids"] == ["s_remote_1"]
    assert remote["config"]["remote_env_id"] == REMOTE_ENV
    assert workspace_store.load_workspace_doc(REMOTE_KEY) is not None


def test_summarize_without_members_raises(corpus):
    mgr = _mgr(corpus)
    with pytest.raises(ValueError):
        workspace_store.summarize_workspace(mgr, "local", "/w/never-used",
                                            llm=_stub_llm("{}"))


def test_config_keeps_majority_model_but_node_forces_identity(corpus):
    """聚合众数只能补 model/agent/tool，节点 environment/workspace 是硬约束。"""
    mgr = _mgr(corpus)
    doc = workspace_store.summarize_workspace(
        mgr, REMOTE_ENV, LOCAL_WS, llm=_stub_llm('{"summary": "x", "memory": "y"}'))
    assert doc["config"]["model_id"] == "m-a"          # 成员众数照常复用
    assert doc["config"]["workspace"] == LOCAL_WS      # 节点身份覆盖众数
    assert doc["config"]["remote_env_id"] == REMOTE_ENV

    # 手工写一份身份错位的旧文档（如旧版本按路径猜环境）：读取时必须纠正回来
    stale_doc = {"version": 1, "workspace_key": REMOTE_KEY, "session_ids": ["s_remote_1"],
                 "session_count": 1, "summary": "旧摘要", "memory": "",
                 "config": {"model_id": "m-z", "workspace": "/elsewhere",
                            "remote_env_id": "http://evil"}}
    workspace_store.save_workspace_doc(stale_doc)
    payload = workspace_store.get_workspace_doc(mgr, REMOTE_ENV, LOCAL_WS)
    assert payload["found"] is True
    assert payload["summary"] == "旧摘要"
    assert payload["config"]["model_id"] == "m-z"
    assert payload["config"]["workspace"] == LOCAL_WS
    assert payload["config"]["remote_env_id"] == REMOTE_ENV


def test_get_workspace_doc_exposes_member_drift(corpus):
    """成员删除/改挂到别的 workspace 后，摘要不得被当作完整上下文。"""
    mgr = _mgr(corpus)
    workspace_store.save_workspace_doc(
        {"version": 1, "workspace_key": LOCAL_KEY,
         "session_ids": ["s_local_1", "s_gone"], "session_count": 2,
         "summary": "只覆盖了一条会话", "memory": "",
         "config": {"model_id": "m-a"}})

    payload = workspace_store.get_workspace_doc(mgr, "local", LOCAL_WS)
    assert payload["found"] is True
    assert payload["session_ids"] == ["s_local_1", "s_local_2"]   # 实时成员
    assert payload["missing_session_ids"] == ["s_gone"]
    assert payload["added_session_ids"] == ["s_local_2"]
    assert payload["stale"] is True
    # 快照里已不在的会话不影响 target 身份（新会话仍落到用户选中的节点）
    assert payload["target"]["workspace_key"] == LOCAL_KEY
    assert payload["target"]["forced"] is True


def test_target_missing_environment_is_an_error_signal_not_local(corpus):
    """环境解析不到时必须显式报错，不能静默降级为本地执行。"""
    target = workspace_store.workspace_target(
        str(corpus), "http://9.9.9.9:1", LOCAL_WS)
    assert target["environment"] == "9.9.9.9:1"
    assert target["environment_id"] == ""
    assert target["environment_exists"] is False      # 调用方据此 400
    assert target["workspace"] == LOCAL_WS

    local = workspace_store.workspace_target(str(corpus), "", LOCAL_WS)
    assert local["environment"] == "local"
    assert local["environment_exists"] is True

    known = workspace_store.workspace_target(str(corpus), REMOTE_ENV, LOCAL_WS)
    assert known["environment_exists"] is True
    assert known["environment_id"] == REMOTE_ENV      # 路由用原始 remote_env


# ---------------------------------------------------------------------------
# workspace_origin：独立标记，不与标签互相污染
# ---------------------------------------------------------------------------

def test_on_session_created_records_workspace_origin_apart_from_labels(tmp_path):
    mgr = SessionManager(str(tmp_path))
    mgr.on_session_created("261120_100000", "新问题", source_labels=["标签A"],
                           workspace_origin="local||/w/same")
    entry = mgr.get_session_entry("261120_100000")
    assert entry["labels"] == ["标签A"]
    assert entry["workspace_origin"] == "local||/w/same"

    # 只有工作区来源时不得凭空产生标签
    mgr.on_session_created("261120_100001", "另一个问题",
                           workspace_origin=" 10.0.0.1:8080||/w/same ")
    entry = mgr.get_session_entry("261120_100001")
    assert not entry.get("labels")
    assert entry["workspace_origin"] == "10.0.0.1:8080||/w/same"


def test_set_session_workspace_origin_clears_and_requires_index(tmp_path):
    mgr = SessionManager(str(tmp_path))
    mgr.on_session_created("261120_100002", "问题")
    assert mgr.set_session_workspace_origin("261120_100002", "local||/w/same") \
        == "local||/w/same"
    assert mgr.get_session_entry("261120_100002")["workspace_origin"] \
        == "local||/w/same"

    mgr.set_session_workspace_origin("261120_100002", "")
    assert "workspace_origin" not in mgr.get_session_entry("261120_100002")
    with pytest.raises(FileNotFoundError):
        mgr.set_session_workspace_origin("nope", "local||/w/same")


def test_origin_markers_do_not_cross_contaminate():
    ws_msg = {"role": "system", "content": "【工作区】/w/same 聚合概要",
              WORKSPACE_ORIGIN_KEY: "local||/w/same"}
    label_msg = {"role": "system", "content": "【标签「TTS」聚合概要】",
                 LABEL_ORIGIN_KEY: "TTS"}
    assert workspace_origin_of(ws_msg) == "local||/w/same"
    assert label_origin_of(ws_msg) == ""          # 不是标签来源
    assert label_origin_of(label_msg) == "TTS"
    assert workspace_origin_of(label_msg) == ""   # 不是工作区来源


def test_workspace_origin_system_message_survives_agent_merge():
    """代理提示词在最前，工作区来源系统消息紧随其后，用户消息顺序不变。"""
    ws_msg = {"role": "system", "content": "【工作区 /w/same 聚合】要点",
              WORKSPACE_ORIGIN_KEY: "local||/w/same"}
    plain = {"role": "system", "content": "用户自己贴的旧系统提示"}
    user = {"role": "user", "content": "继续"}

    out = merge_first_turn_system_messages([ws_msg, plain, user],
                                          [{"role": "system", "content": "你是 AI 代理"}])
    systems = [m for m in out if m.get("role") == "system"]
    assert [m["content"] for m in systems] == ["你是 AI 代理",
                                               "【工作区 /w/same 聚合】要点"]
    assert out.index(user) > out.index(ws_msg)     # 非系统消息相对顺序不变

    # 重复来源消息只保留一条（同模板/同文本去重）
    again = merge_first_turn_system_messages([ws_msg, dict(ws_msg), user],
                                             [{"role": "system", "content": "你是 AI 代理"}])
    assert [m["content"] for m in again if m.get("role") == "system"] == \
        ["你是 AI 代理", "【工作区 /w/same 聚合】要点"]


# ---------------------------------------------------------------------------
# HTTP 契约：路由已注册 + 参数校验 + 身份回带
# ---------------------------------------------------------------------------

def test_workspace_origin_parsing_and_environment_authority():
    """解析优先级 + 环境权威：只有 remote_envs.json 登记项能当运行环境。"""
    from runtime.handler_infer import (_workspace_origin_environment_id,
                                       _workspace_origin_from_request)

    body = {"messages": [{"role": "system", "content": "x",
                          "workspace_origin": "10.0.0.1:8080||/w/same"}],
            "workspace_origin": "local||/ignored"}
    assert _workspace_origin_from_request(body) == "10.0.0.1:8080||/w/same"
    assert _workspace_origin_from_request(
        {"workspace_origin": " local||/w/a "}) == "local||/w/a"
    assert _workspace_origin_from_request({}) == ""
    assert _workspace_origin_from_request(None) == ""

    class _Mgr:
        def __init__(self, entries):
            self._entries = entries

        def read(self):
            return self._entries

    class _Srv:
        def __init__(self, entries):
            self.remote_env_manager = _Mgr(entries)

    srv = _Srv([{"id": REMOTE_ENV, "url": REMOTE_ENV}])
    assert _workspace_origin_environment_id(srv, "10.0.0.1:8080") == REMOTE_ENV
    # 只认登记项：会话 meta 里出现过的历史值不算可路由环境（宁可明确报错）
    assert _workspace_origin_environment_id(srv, "9.9.9.9:1") == ""
    assert _workspace_origin_environment_id(object(), "10.0.0.1:8080") == ""


def test_workspace_routes_registered_and_validate(server, tmp_path, monkeypatch):
    monkeypatch.setattr(workspace_store, "workspace_docs_dir",
                        lambda: str(tmp_path / "workspace_docs"))
    srv = server

    status, body = _get(srv, "/v1/sessions/workspaces?workspace_key="
                             "local%7C%7C%2Fw%2Fnever")
    assert status == 200, body
    assert body["status"] == "success"
    assert body["found"] is False
    assert body["target"]["workspace_key"] == "local||/w/never"
    assert body["target"]["forced"] is True
    assert body["session_ids"] == []

    # 环境解析不到 / 无成员：明确 400，而不是静默按本地生成
    status, body = _post(srv, "/v1/sessions/workspaces/summarize",
                         {"environment": "http://9.9.9.9:1", "workspace": "/w/never"})
    assert status == 400, body
    assert "workspace" in body["error"].lower() or "会话" in body["error"]


def test_summarize_answers_with_the_live_view_target(server, tmp_path, monkeypatch):
    """POST summarize 的回执与 GET 同一信封：``doc.target`` 带可路由的 environment_id。

    "发起新会话"在同一次点击里先补生成聚合、再拿节点身份（首次生成 / 成员漂移都是这条
    路）。只回落盘文档就没有 target，调用方会把"缺字段"当成"环境已注销"，于是仍在
    remote_envs.json 登记表里的远端环境被误报成「已不在登记表里」。
    """
    monkeypatch.setattr(workspace_store, "workspace_docs_dir",
                        lambda: str(tmp_path / "workspace_docs"))
    chats = tmp_path / "chat_data"          # server fixture 把 _DATA_DIR 指向 tmp_path
    for sid, remote in (("s_local_1", ""), ("s_remote_1", REMOTE_ENV)):
        d = chats / sid
        d.mkdir(parents=True, exist_ok=True)
        (d / "conversation.json").write_text(
            json.dumps(_conversation(sid, LOCAL_WS, remote), ensure_ascii=False),
            "utf-8")
    (chats / "tree.json").write_text(json.dumps(_tree_doc(), ensure_ascii=False),
                                     "utf-8")
    # 登记表在 chats_dir 的父目录：解析得到 id 才算这个环境仍可路由
    (tmp_path / "remote_envs.json").write_text(json.dumps(
        {"envs": [{"id": REMOTE_ENV, "url": REMOTE_ENV, "name": "Win"}]}), "utf-8")

    status, body = _post(server, "/v1/sessions/workspaces/summarize",
                         {"workspace_key": REMOTE_KEY})
    assert status == 200, body
    doc = body["doc"]
    assert doc["found"] is True
    assert doc["target"] == body["target"]
    assert doc["target"]["workspace_key"] == REMOTE_KEY
    assert doc["target"]["environment"] == "10.0.0.1:8080"
    assert doc["target"]["environment_id"] == REMOTE_ENV   # 路由用原始 remote_env
    assert doc["target"]["environment_exists"] is True
    assert doc["target"]["forced"] is True
    assert doc["config"]["remote_env_id"] == REMOTE_ENV
    assert doc["session_ids"] == ["s_remote_1"]
