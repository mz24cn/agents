/**
 * 流式「工具帧」如何落到消息列表里（审计 §8 的 ChatPage 切分线：事件处理职责下沉 /
 * R2 §15.4）。对应拆分前 ChatPage.svelte 里 `onStreamMsg` 的 `msg.role === 'tool'` 分支
 * （`:1913-2058`，146 行）——逐条照搬，只把组件相关的外部依赖做成注入：
 *
 *   ctx = {
 *     msgs,          // 当前会话消息数组（只读快照）
 *     store,         // 会话 store：本函数通过 store.messages = ... 写回（与拆分前一致）
 *     aIdxRef,       // { value, groupMode, groupMap }：assistant 气泡定位游标，工具帧要重置它
 *     sessionKey,    // 本次流写入的 store key（可能是 '__new__'）
 *     sessionIdOf,   // (key) => 真正的 session id（'__new__' 时取当前 sessionId）
 *     settleExternallyAnswered, (sid, callId) => 这个问题是否被别的端答掉了
 *     onSettled,     // 答掉了要通知 UI 重画 AskUser 卡片
 *   }
 *
 * 三条路径（拆分前后完全一致）：
 *   1. `streaming === true`：增量累加。`talk_to` 按 target_agent_id 分别累加到
 *      sub_messages，其它（delegate/老流）直接拼 content；已存在的卡就地更新，
 *      否则用 insertToolMessage 按 tool_use_id 的声明位置插入。**不**重置 aIdxRef。
 *   2. `streaming === false`：结束帧。就地标记 streaming:false，talk_to 要把所有
 *      sub_messages 一起收尾；没有对应卡时只有带 content 才补一条。重置 aIdxRef
 *      （群聊模式下按 agent 清 groupMap）。
 *   3. 正式结果帧（既不是 true 也不是 false）：自流式工具的临时卡就地收尾
 *      （sub_messages 一并 streaming:false），否则新插一条。同样重置 aIdxRef。
 *
 * 另外这里还承担两件「顺带」的事，语义照搬：
 *   - 别的端已回答的 client-side 调用：把本地还在排队的问题撤掉（否则会出现第二次回答）；
 *   - 工具帧不带归属时，从声明这次调用的 assistant 消息找回 agent_id，防止并发 agent 抢卡。
 */
import { insertToolMessage } from './stream-tool-placement.js'
import {
  getToolUseId,
  getMessageAgentId,
  normalizeToolMessage,
  resolveToolOwnerAgentId,
} from './stream-tool-messages.js'

export function applyToolFrame(input, ctx = {}) {
  const {
    msgs,
    store,
    aIdxRef,
    sessionKey,
    sessionIdOf = (key) => key,
    settleExternallyAnswered = () => false,
    onSettled = () => {},
  } = ctx
  if (!store || !Array.isArray(msgs)) return
  let msg = input

  // Another client of this session answered a client-side call (the result
  // frame is brokered to everyone, including the clients that cannot run
  // the tool). A question still queued here is stale: it asks the user for
  // a decision that is already made, and answering it would put a second
  // result on a call that has one.
  const answeredCallId = getToolUseId(msg) || msg.tool_call_id
  if (answeredCallId) {
    const sid = sessionIdOf(sessionKey)
    if (settleExternallyAnswered(sid, answeredCallId)) onSettled()
  }

  // Formal/streaming tool frames should already carry the caller's
  // agent_id. Recover it from the declaring assistant call for older or
  // partially replayed streams, so concurrent agents cannot steal each
  // other's tool card or reset the wrong assistant route.
  const toolOwnerAgentId = resolveToolOwnerAgentId(msg, msgs)
  if (toolOwnerAgentId && !getMessageAgentId(msg)) {
    msg = { ...msg, agent_id: toolOwnerAgentId }
  }
  if (msg.streaming === true) {
    const delta = msg.delta || ''
    const tcId = getToolUseId(msg)
    const isTalkTo = msg.name === 'talk_to'
    const existingIdx = tcId
      ? msgs.findLastIndex(m => m.role === 'tool' && getToolUseId(m) === tcId)
      : -1

    if (isTalkTo && msg.target_agent_id) {
      // talk_to delta: the outer tool message belongs to the caller
      // (msg.agent_id), while each streamed child reply is keyed by its
      // explicit target_agent_id.
      const agentKey = msg.target_agent_id
      const subMessage = {
        agent_id: agentKey,
        agent_nickname: msg.target_agent_nickname || agentKey,
        content: delta,
        streaming: true,
      }
      if (existingIdx >= 0) {
        const arr = [...msgs]
        const existing = arr[existingIdx]
        const subMsgs = { ...(existing.sub_messages || {}) }
        const prev = subMsgs[agentKey]
        subMsgs[agentKey] = {
          ...subMessage,
          content: (prev?.content || '') + delta,
        }
        arr[existingIdx] = normalizeToolMessage(msg, {
          ...existing,
          content: (existing.content || '') + delta,
          streaming: true,
          sub_messages: subMsgs,
        })
        store.messages = arr
      } else {
        store.messages = insertToolMessage(msgs, normalizeToolMessage(msg, {
          role: 'tool',
          name: msg.name || '',
          content: delta,
          streaming: true,
          sub_messages: { [agentKey]: subMessage },
        }), tcId)
      }
    } else if (existingIdx >= 0) {
      // delegate / legacy tool streaming: concatenate to content
      const arr = [...msgs]
      const newMsg = normalizeToolMessage(msg, { ...arr[existingIdx] })
      newMsg.content = (arr[existingIdx].content || '') + delta
      arr[existingIdx] = newMsg
      store.messages = arr
    } else {
      store.messages = insertToolMessage(msgs, normalizeToolMessage(msg, {
        role: 'tool',
        name: msg.name || '',
        content: delta,
        streaming: true,
      }), tcId)
    }
    // 流式帧不重置 aIdxRef，让 assistant 消息继续累积
  } else if (msg.streaming === false) {
    // delegate / talk_to 结束帧：标记流式消息框已完成
    const tcId = getToolUseId(msg)
    const existingIdx = tcId
      ? msgs.findLastIndex(m => m.role === 'tool' && getToolUseId(m) === tcId)
      : -1
    if (existingIdx >= 0) {
      const arr = [...msgs]
      const existing = arr[existingIdx]
      const newMsg = normalizeToolMessage(msg, { ...existing, streaming: false })
      if (msg.content) {
        newMsg.content = msg.content
      }
      // For talk_to, finalize all sub_messages as well
      if (existing.sub_messages) {
        const finalized = {}
        for (const [k, v] of Object.entries(existing.sub_messages)) {
          finalized[k] = { ...v, streaming: false }
        }
        newMsg.sub_messages = finalized
      }
      arr[existingIdx] = newMsg
      store.messages = arr
    } else if (msg.content) {
      store.messages = [...msgs, normalizeToolMessage(msg, { role: 'tool' })]
    }
    aIdxRef.value = -1
    // Group-chat: reset per-agent index so next assistant frame creates new bubble
    if (aIdxRef.groupMode) {
      const agId = msg.agent_id || msg.assistant_id
      if (agId) delete aIdxRef.groupMap[agId]
    }
  } else {
    // Formal tool result. Self-streaming tools already have a temporary
    // message with this tool_use_id, so finalize it in place.
    const tcId = getToolUseId(msg)
    const existingIdx = tcId
      ? msgs.findLastIndex(m => m.role === 'tool' && getToolUseId(m) === tcId)
      : -1
    if (existingIdx >= 0) {
      const arr = [...msgs]
      const existing = arr[existingIdx]
      let subMessages = existing.sub_messages
      if (subMessages) {
        subMessages = Object.fromEntries(
          Object.entries(subMessages).map(([key, value]) => [key, { ...value, streaming: false }])
        )
      }
      arr[existingIdx] = normalizeToolMessage(msg, {
        ...existing,
        ...msg,
        role: 'tool',
        streaming: false,
        ...(subMessages ? { sub_messages: subMessages } : {}),
      })
      store.messages = arr
    } else {
      store.messages = insertToolMessage(msgs, normalizeToolMessage(msg, { role: 'tool' }), tcId)
    }
    aIdxRef.value = -1
    // Group-chat: reset per-agent index
    if (aIdxRef.groupMode) {
      const agId = msg.agent_id || msg.assistant_id
      if (agId) delete aIdxRef.groupMap[agId]
    }
  }
}
