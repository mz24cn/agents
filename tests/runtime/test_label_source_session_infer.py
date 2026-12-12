"""端到端：标签来源的新会话在真实推理请求里带上来源标签，且标签系统消息不被
AI 代理系统提示词覆盖（第一阶段需求 2 + 4 的集成面）。

与 tests/test_label_rename_and_system_merge.py 的分工：那边验证纯函数与
SessionManager 落盘语义；这里跑真正的 /v1/infer/stream，断言"模型实际收到的
messages"与"index.json / tree.json 的真实状态"，避免只在单元测试里合并、线上
链路却被旧逻辑覆盖的假绿。
"""
from __future__ import annotations

import json
import os
import re

from tests.runtime.test_incremental_persist_and_continue import (  # noqa: F401
    _make_resp,
    _openai_sse_text,
    _patch_model_urlopen,
    _post_json,
    _post_stream,
    _url,
    continue_server,
)


def _get_json(server, path: str) -> tuple[int, dict]:
    """GET a JSON endpoint on the running test server (the sidebar's own read)."""
    import urllib.request

    with urllib.request.urlopen(_url(server, path), timeout=10) as resp:
        return resp.status, json.loads(resp.read().decode("utf-8", "replace"))


def _capture(side_effect):
    captured: list = []

    def wrapper(request, **kwargs):
        try:
            captured.append(json.loads(request.data.decode("utf-8")))
        except Exception:
            captured.append({})
        return side_effect(request, **kwargs)

    return captured, wrapper


def _scripted(calls):
    import itertools

    counter = itertools.count()

    def _urlopen(request, **kwargs):
        i = next(counter)
        return _make_resp(calls[min(i, len(calls) - 1)])

    return _urlopen


def _new_session_id(body: str) -> str:
    match = re.search(r'"session_id"\s*:\s*"([^"]+)"', body)
    assert match, f"no session_id in SSE body: {body[:300]}"
    return match.group(1)


def _systems(model_request: dict) -> list:
    return [m for m in model_request.get("messages", [])
            if m.get("role") == "system"]


LABEL_TEXT = "【标签「TTS」聚合概要】\n上一批会话的要点"
AGENT_PROMPT = "你是 TTS 代理的维护助手"

TREE_DOC = {
    "version": 8,
    "stats": {},
    "tree": [
        {"id": 1, "name": "主题", "type": "category", "session_count": 0,
         "children": []},
        {"id": 2, "name": "工作区", "type": "workspace", "session_count": 0,
         "children": []},
        {"id": 6, "name": "标签", "type": "labels", "session_count": 0,
         "children": [], "stats": {}},
        {"id": 3, "name": "本地终端", "type": "terminal", "session_count": 0,
         "environment": "local", "env_id": "", "children": []},
        {"id": 5, "name": "会话历史", "type": "history", "session_count": 0,
         "children": [], "stats": {}},
    ],
}


def _seed_tree(srv) -> None:
    """标签挂载是 tree.json 上的增量操作：没有 tree.json 时 _sync_tree_labels
    直接跳过（线上由分类树构建器保证文件存在），测试里先落一份最小森林。"""
    path = srv._session_manager._category_tree_path
    if callable(path):
        path = path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(TREE_DOC, fh, ensure_ascii=False)


def _index_of(srv) -> dict:
    path = srv._session_manager._index_path
    if callable(path):
        path = path()
    return json.loads(open(path, encoding="utf-8").read())


def _label_children(srv, label: str) -> list:
    tree = srv._session_manager.get_category_tree()
    root = next((t for t in tree["tree"] if t.get("type") == "labels"), None)
    if not root:
        return []
    node = next((c for c in root["children"]
                 if isinstance(c, dict) and c.get("name") == label), None)
    return sorted(node["children"]) if node else []


def test_agent_prompt_merges_with_label_system_message(continue_server):
    """选了 AI 代理：代理提示词与标签聚合内容同时到达模型（旧行为会丢掉后者）。"""
    srv = continue_server
    srv._agent_manager.create(agent_id="TTSAgent", model_id="test-model",
                              nickname="T", system_prompt=AGENT_PROMPT)

    captured, wrapper = _capture(_scripted([_openai_sse_text("好的")]))
    status, body = _post_stream(srv, {
        "session_id": "new",
        "model_id": "test-model",
        "agent_ids": ["TTSAgent"],
        "messages": [
            {"role": "system", "content": LABEL_TEXT, "label_origin": "TTS"},
            {"role": "user", "content": "登录崩溃了，修一下"},
        ],
        "source_labels": ["TTS"],
    }, wrapper)
    assert status == 200, body[:400]
    assert captured, "model API was not called"

    systems = _systems(captured[-1])
    assert systems, "第一轮没有任何 system 消息"
    joined = "\n".join(m.get("content") or "" for m in systems)
    assert AGENT_PROMPT in joined, "代理系统提示词必须仍在"
    assert LABEL_TEXT in joined, "标签聚合的系统消息必须与代理提示词合并共存"
    # 协议层把多条前置 system 并成同一条 → 模型侧只看一次 system
    assert len(systems) == 1, [m.get("content") for m in systems]


def test_source_labels_persist_at_session_creation(continue_server):
    """来源标签随创建会话的请求持久化：index.json + tree.json 标签根都挂上。"""
    srv = continue_server
    _seed_tree(srv)
    captured, wrapper = _capture(_scripted([_openai_sse_text("好的")]))
    status, body = _post_stream(srv, {
        "session_id": "new",
        "model_id": "test-model",
        "messages": [
            {"role": "system", "content": LABEL_TEXT, "label_origin": "TTS"},
            {"role": "user", "content": "登录崩溃了，修一下"},
        ],
        "source_labels": ["TTS", "线上"],
    }, wrapper)
    assert status == 200, body[:400]

    sid = _new_session_id(body)
    entry = _index_of(srv).get(sid)
    assert entry is not None, "会话没有建档"
    assert entry["labels"] == ["TTS", "线上"]
    assert _label_children(srv, "TTS") == [sid]
    assert _label_children(srv, "线上") == [sid]

    # 刷新列表可见：侧栏读的就是 GET /v1/sessions，同一行立刻带上来源标签，
    # 不需要等分类树重建或第二次刷新。
    status, listing = _get_json(srv, "/v1/sessions")
    assert status == 200, listing
    row = next((s for s in listing["sessions"] if s.get("session_id") == sid), None)
    assert row is not None, listing
    assert row.get("labels") == ["TTS", "线上"], row

    # 落盘的对话记录里系统消息仍是独立一条（label_origin 是瞬态字段，不落盘）
    conv_path = os.path.join(srv._context_manager._chats_dir, sid,
                             "conversation.json")
    conv = json.loads(open(conv_path, encoding="utf-8").read())
    first = conv["messages"][0] if isinstance(conv, dict) else conv[0]
    assert first["role"] == "system" and LABEL_TEXT in first["content"]
    assert "label_origin" not in first


def test_label_origin_marker_alone_still_tags_the_session(continue_server):
    """请求体没带 source_labels 时，系统消息上的来源标记也足以打标（少一次漏挂）。"""
    srv = continue_server
    _seed_tree(srv)
    captured, wrapper = _capture(_scripted([_openai_sse_text("好的")]))
    status, body = _post_stream(srv, {
        "session_id": "new",
        "model_id": "test-model",
        "messages": [
            {"role": "system", "content": LABEL_TEXT, "label_origin": "TTS"},
            {"role": "user", "content": "登录崩溃了，修一下"},
        ],
    }, wrapper)
    assert status == 200, body[:400]

    sid = _new_session_id(body)
    assert _index_of(srv)[sid]["labels"] == ["TTS"]
    assert _label_children(srv, "TTS") == [sid]


def test_group_chat_label_message_coexists_with_default_prompt(continue_server):
    """群聊路径同样合并：标签聚合内容 + 群聊默认提示词同时在，且来源标签落盘。

    旧行为下标签那条会被当成"已有系统提示词"，导致默认群聊提示词不注入；
    或者反过来把标签那条丢掉——两头都不对。
    """
    srv = continue_server
    _seed_tree(srv)
    srv._agent_manager.create(agent_id="GC甲", model_id="test-model", nickname="甲")
    srv._agent_manager.create(agent_id="GC乙", model_id="test-model", nickname="乙")

    captured, wrapper = _capture(_scripted([_openai_sse_text("好的")]))
    status, body = _post_stream(srv, {
        "session_id": "new",
        "model_id": "test-model",
        "agent_ids": ["GC甲", "GC乙"],
        "messages": [
            {"role": "system", "content": LABEL_TEXT, "label_origin": "TTS"},
            {"role": "user", "content": "两位一起看看这个问题"},
        ],
        "source_labels": ["TTS"],
    }, wrapper)
    assert status == 200, body[:400]
    assert captured, "model API was not called"

    joined = "\n".join(m.get("content") or ""
                       for req in captured for m in _systems(req))
    assert LABEL_TEXT in joined, "标签聚合的系统消息必须进入群聊 system"
    assert "这是一场群聊对话" in joined, "群聊默认提示词也必须注入"

    sid = _new_session_id(body)
    assert _index_of(srv)[sid]["labels"] == ["TTS"]
    assert _label_children(srv, "TTS") == [sid]


def test_plain_system_message_without_label_is_untouched(continue_server):
    """不带来源标记、也没有代理：系统消息按原样透传，不会被打标签或改写。"""
    srv = continue_server
    captured, wrapper = _capture(_scripted([_openai_sse_text("好的")]))
    status, body = _post_stream(srv, {
        "session_id": "new",
        "model_id": "test-model",
        "messages": [
            {"role": "system", "content": "用户自选的系统提示词"},
            {"role": "user", "content": "问题"},
        ],
    }, wrapper)
    assert status == 200, body[:400]

    systems = _systems(captured[-1])
    assert [m.get("content") for m in systems] == ["用户自选的系统提示词"]
    sid = _new_session_id(body)
    assert "labels" not in _index_of(srv)[sid]


# ---------------------------------------------------------------------------
# 工作区聚合（阶段一后端契约）：workspace_origin 与 label_origin 各自独立
# ---------------------------------------------------------------------------

WORKSPACE_TEXT = "【工作区「/w/same」聚合概要】\n这个目录里做过的事与未决项"
WS_KEY = "local||/w/same"


def _root_sids(srv, kind: str) -> set:
    """tree.json 里某类根（workspace / labels）承载的全部会话 id。"""
    root = next((t for t in srv._session_manager.get_category_tree()["tree"]
                 if t.get("type") == kind), None)
    found: set = set()
    stack = [root] if root else []
    while stack:
        for k in stack.pop().get("children") or []:
            if isinstance(k, dict):
                stack.append(k)
            else:
                found.add(str(k))
    return found


def test_workspace_origin_persists_at_creation_without_labels(continue_server):
    """工作区节点发起的新会话：workspace_origin 独立落 index，不产生标签。

    同时钉住两件事：请求体里的 workspace 是会话事实（工作区根按它归并，不受进程
    默认目录影响）；工作区聚合的系统消息照常进入模型上下文。
    """
    srv = continue_server
    _seed_tree(srv)
    captured, wrapper = _capture(_scripted([_openai_sse_text("好的")]))
    status, body = _post_stream(srv, {
        "session_id": "new",
        "model_id": "test-model",
        "workspace": "/w/same",
        "workspace_origin": WS_KEY,
        "messages": [
            {"role": "system", "content": WORKSPACE_TEXT, "workspace_origin": WS_KEY},
            {"role": "user", "content": "继续这个目录里的活"},
        ],
    }, wrapper)
    assert status == 200, body[:400]

    sid = _new_session_id(body)
    entry = _index_of(srv).get(sid)
    assert entry is not None, "会话没有建档"
    assert entry.get("workspace_origin") == WS_KEY
    assert not entry.get("labels"), "workspace_origin 不得污染 labels"
    assert sid not in _root_sids(srv, "labels"), "标签根里不该出现这条会话"
    assert sid in _root_sids(srv, "workspace"), "会话没按请求 workspace 归入工作区根"

    systems = _systems(captured[-1])
    joined = "\n".join(m.get("content") or "" for m in systems)
    assert WORKSPACE_TEXT in joined, "工作区聚合的系统消息必须进入模型上下文"


def test_workspace_and_label_origins_stay_in_separate_lanes(continue_server):
    """同一请求里两种来源并存：标签走 labels/标签根，工作区走 workspace_origin。"""
    srv = continue_server
    _seed_tree(srv)
    captured, wrapper = _capture(_scripted([_openai_sse_text("好的")]))
    status, body = _post_stream(srv, {
        "session_id": "new",
        "model_id": "test-model",
        "workspace": "/w/same",
        "messages": [
            {"role": "system", "content": LABEL_TEXT, "label_origin": "TTS"},
            {"role": "system", "content": WORKSPACE_TEXT, "workspace_origin": WS_KEY},
            {"role": "user", "content": "两边都要"},
        ],
    }, wrapper)
    assert status == 200, body[:400]

    sid = _new_session_id(body)
    entry = _index_of(srv).get(sid)
    assert entry["labels"] == ["TTS"]            # 只有标签来源进 labels
    assert entry.get("workspace_origin") == WS_KEY
    assert _label_children(srv, "TTS") == [sid]

    joined = "\n".join(m.get("content") or ""
                       for req in captured for m in _systems(req))
    assert LABEL_TEXT in joined and WORKSPACE_TEXT in joined


def test_unknown_workspace_origin_environment_is_rejected(continue_server):
    """选中节点的环境已不存在：明确报错，不静默按本地跑，也不建档、不打模型。"""
    srv = continue_server
    _seed_tree(srv)
    captured, wrapper = _capture(_scripted([_openai_sse_text("好的")]))
    status, body = _post_stream(srv, {
        "session_id": "new",
        "model_id": "test-model",
        "workspace": "/w/same",
        "messages": [
            {"role": "system", "content": WORKSPACE_TEXT,
             "workspace_origin": "http://9.9.9.9:1||/w/same"},
            {"role": "user", "content": "这个环境已经不在了"},
        ],
    }, wrapper)
    assert status == 400, body[:300]
    assert "environment" in body.lower(), body[:300]
    assert not captured, "环境不存在时不得已经打到模型"

    index = {}
    try:
        index = _index_of(srv)
    except (OSError, json.JSONDecodeError):
        pass
    assert not [e for e in index.values() if e.get("workspace_origin")], \
        "环境不存在时不应留下带工作区来源的会话"


# ---------------------------------------------------------------------------
# 节点目标优先：workspace_origin 与请求体冲突时**强制按用户选中的节点跑**。
# 聚合文档的众数配置只能补 model/agent/tool，不能把会话悄悄挪到别的环境/别的目录；
# 也不能反过来让历史里残留的来源标记把已有会话钉回旧节点。
# ---------------------------------------------------------------------------

def _conversation_meta(srv, sid: str) -> dict:
    """会话真正落盘的执行事实（meta.workspace / meta.remote_env）—— 运行环境的事实层。"""
    path = os.path.join(srv._session_manager._chats_dir, sid, "conversation.json")
    with open(path, encoding="utf-8") as fh:
        return (json.load(fh) or {}).get("meta") or {}


def _workspace_node_of(srv, sid: str) -> dict:
    """tree.json 里真正装着这条会话的那个 workspace 目录节点。"""
    root = next((t for t in srv._session_manager.get_category_tree()["tree"]
                 if t.get("type") == "workspace"), None)
    stack = [root] if root else []
    while stack:
        node = stack.pop()
        children = node.get("children") or []
        if any(isinstance(c, dict) for c in children):
            stack.extend(c for c in children if isinstance(c, dict))
        elif sid in [str(c) for c in children] and node.get("type") == "workspace":
            return node
    return {}


def _register_env(srv, tmp_path, url: str) -> str:
    """把子环境登记进**本次测试专用**的 remote_envs.json（不碰真实 DATA_DIR）。

    handler 读的是 HTTP server 对象上的 ``remote_env_manager``（runtime/server.py 里
    ``self._server.remote_env_manager = ...``），不是 RuntimeHTTPServer 包装器上的属性
    —— 两边都要换，否则换上去的登记表根本不会被读到，"环境不存在"的 400 就是这么来的。
    """
    from runtime.remote_env_manager import RemoteEnvManager

    manager = RemoteEnvManager(str(tmp_path / "remote_envs.json"))
    srv._remote_env_manager = manager
    for holder in (srv, getattr(srv, "_server", None)):
        if holder is not None:
            holder.remote_env_manager = manager
    return manager.upsert(url)[0]["id"]


def test_local_origin_overrides_a_conflicting_remote_env_in_the_body(continue_server):
    """选中本地节点，但请求体带着别的环境：强制按本地跑，绝不悄悄转发到那个环境。

    只"缺省补齐"是不够的：body 里已经写了 remote_env 时补齐分支不会触发，会话就会在
    错误的环境上执行（子端连不上时更是一次 404）。这里断言推理确实跑起来了（模型被
    调用一次），且落盘的执行事实是本地 + 选中目录。
    """
    srv = continue_server
    _seed_tree(srv)
    captured, wrapper = _capture(_scripted([_openai_sse_text("好的")]))
    status, body = _post_stream(srv, {
        "session_id": "new",
        "model_id": "test-model",
        "workspace": "/w/other-node",
        "remote_env": "http://9.9.9.9:1",
        "workspace_origin": "local||/w/local-node",
        "messages": [
            {"role": "system", "content": WORKSPACE_TEXT,
             "workspace_origin": "local||/w/local-node"},
            {"role": "user", "content": "就在本地这个目录里跑"},
        ],
    }, wrapper)
    assert status == 200, body[:400]
    assert captured, "冲突不能导致整轮推理被放弃"

    sid = _new_session_id(body)
    meta = _conversation_meta(srv, sid)
    assert not str(meta.get("remote_env") or ""), "本地节点 = 必须在本地执行，不能被 body 的环境覆盖"
    assert meta.get("workspace") == "/w/local-node", "目录也被选中的节点覆盖"
    assert _index_of(srv)[sid].get("workspace_origin") == "local||/w/local-node"
    node = _workspace_node_of(srv, sid)
    assert node.get("workspace") == "/w/local-node", "tree.json 也按强制后的目标挂载"


def test_nonlocal_origin_forces_workspace_and_environment_of_the_node(continue_server, tmp_path):
    """选中远端节点：body 写的目录是别的目录时，按选中节点的环境与目录覆盖。"""
    srv = continue_server
    _seed_tree(srv)
    env_id = _register_env(srv, tmp_path, "http://127.0.0.1:1/v1/setup")
    origin = f"{env_id}||/w/right"
    captured, wrapper = _capture(_scripted([_openai_sse_text("好的")]))
    status, body = _post_stream(srv, {
        "session_id": "new",
        "model_id": "test-model",
        "workspace": "/w/wrong",
        "workspace_origin": origin,
        "messages": [
            {"role": "user", "content": "在那个远端目录里跑"},
        ],
    }, wrapper)
    assert status == 200, body[:400]

    sid = _new_session_id(body)
    meta = _conversation_meta(srv, sid)
    assert meta.get("remote_env") == env_id, "远端节点的环境必须生效"
    assert meta.get("workspace") == "/w/right", "聚合众数/旧会话污染的目录不得盖过选中节点"
    assert _index_of(srv)[sid].get("workspace_origin") == origin
    assert captured, "环境可路由时应正常推理"


def test_origin_with_empty_path_keeps_the_body_workspace(continue_server):
    """``local||`` 这类空路径来源是"未写目录"，不是"清空目录"：保留请求体里的目录。"""
    srv = continue_server
    _seed_tree(srv)
    captured, wrapper = _capture(_scripted([_openai_sse_text("好的")]))
    status, body = _post_stream(srv, {
        "session_id": "new",
        "model_id": "test-model",
        "workspace": "/w/keep",
        "workspace_origin": "local||",
        "messages": [{"role": "user", "content": "沿用手上这个目录"}],
    }, wrapper)
    assert status == 200, body[:400]

    sid = _new_session_id(body)
    assert _conversation_meta(srv, sid).get("workspace") == "/w/keep"


def test_stale_origin_does_not_repin_an_existing_session(continue_server):
    """来源标记只在**创建那一次**定目标。会话已经换了目录后，历史里残留的标记不得把它钉回去。"""
    srv = continue_server
    _seed_tree(srv)
    captured, wrapper = _capture(_scripted([_openai_sse_text("好的")]))
    status, body = _post_stream(srv, {
        "session_id": "new",
        "model_id": "test-model",
        "workspace_origin": "local||/w/first",
        "messages": [
            {"role": "system", "content": WORKSPACE_TEXT,
             "workspace_origin": "local||/w/first"},
            {"role": "user", "content": "第一条"},
        ],
    }, wrapper)
    assert status == 200, body[:400]
    sid = _new_session_id(body)
    assert _conversation_meta(srv, sid).get("workspace") == "/w/first"

    # 继续这条会话：合并后的首轮系统消息里仍带着旧的来源标记，但这一轮请求换了目录
    status2, body2 = _post_stream(srv, {
        "session_id": sid,
        "model_id": "test-model",
        "workspace": "/w/second",
        "messages": [{"role": "user", "content": "第二条，换目录"}],
    }, wrapper)
    assert status2 == 200, body2[:400]
    assert _conversation_meta(srv, sid).get("workspace") == "/w/second", \
        "已有会话的归属跟着当前请求走，旧来源标记不再定目标"
