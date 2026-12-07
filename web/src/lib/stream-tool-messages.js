/**
 * 工具消息的 id / 归属 / 归一化（审计 §8 的 ChatPage 切分线，R2 §15.4）。
 *
 * 这几个函数原先长在 ChatPage.svelte 里（`:1717-1743`），是**纯函数**：只读 msg，
 * 不碰组件状态。放到 lib 后 ChatPage 继续按同名调用（调用点不变），同时它们能被
 * 直接单测——「谁拥有这张工具卡」是并发多 agent 场景里最容易串扰的一处，值得独立钉住。
 *
 * 语义逐条照搬拆分前：
 *   - `getToolUseId`：只认 `tool_use_id`，没有就 null（不用 tool_call_id 兜底）；
 *   - `getMessageAgentId`：`agent_id` 优先，其次老字段 `assistant_id`；
 *   - `resolveToolOwnerAgentId`：帧自带归属就用它；否则回查声明这次调用的 assistant
 *     消息（老后端/部分重放流里工具帧可能不带 agent_id），拿不到就是 null；
 *   - `normalizeToolMessage`：合并 msg 与 overrides，并把 tool_use_id 补齐
 *     （顺序是 overrides 覆盖 msg，但 tool_use_id 取「msg 有就用 msg」）。
 */
import { assistantIndexForToolCall } from './stream-tool-placement.js'

export function getToolUseId(msg) {
  return msg?.tool_use_id || null
}

export function getMessageAgentId(msg) {
  return msg?.agent_id || msg?.assistant_id || null
}

export function findAssistantIndexForToolCall(messages, toolUseId) {
  return assistantIndexForToolCall(messages, toolUseId)
}

export function resolveToolOwnerAgentId(msg, messages) {
  const explicit = getMessageAgentId(msg)
  if (explicit) return explicit
  const assistantIndex = findAssistantIndexForToolCall(messages, getToolUseId(msg))
  return assistantIndex >= 0 ? getMessageAgentId(messages[assistantIndex]) : null
}

export function normalizeToolMessage(msg, overrides = {}) {
  const toolUseId = getToolUseId(msg) || getToolUseId(overrides)
  return {
    ...msg,
    ...overrides,
    ...(toolUseId ? { tool_use_id: toolUseId } : {}),
  }
}
