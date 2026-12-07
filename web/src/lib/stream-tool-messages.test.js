/**
 * 工具消息 id / 归属 / 归一化这几个纯函数的测试（从 ChatPage 里搬过来时逐字照搬，
 * 这里负责把语义钉住：并发多 agent 时「这张工具卡属于谁」不能靠猜）。
 */
import { describe, it, expect } from 'vitest'
import {
  getToolUseId,
  getMessageAgentId,
  findAssistantIndexForToolCall,
  resolveToolOwnerAgentId,
  normalizeToolMessage,
} from './stream-tool-messages.js'

describe('getToolUseId / getMessageAgentId', () => {
  it('只认 tool_use_id，不用 tool_call_id 兜底（后者另有用途）', () => {
    expect(getToolUseId({ tool_use_id: 't1' })).toBe('t1')
    expect(getToolUseId({ tool_call_id: 'c1' })).toBeNull()
    expect(getToolUseId(null)).toBeNull()
    expect(getToolUseId({})).toBeNull()
  })

  it('agent_id 优先，其次老字段 assistant_id', () => {
    expect(getMessageAgentId({ agent_id: 'A', assistant_id: 'B' })).toBe('A')
    expect(getMessageAgentId({ assistant_id: 'B' })).toBe('B')
    expect(getMessageAgentId({})).toBeNull()
    expect(getMessageAgentId(undefined)).toBeNull()
  })
})

describe('归属回查', () => {
  const messages = [
    { role: 'user', content: 'go' },
    { role: 'assistant', agent_id: 'A', tool_calls: [{ id: 't1' }] },
    { role: 'tool', tool_use_id: 't1', content: 'out' },
    { role: 'assistant', assistant_id: 'B', tool_calls: [{ tool_use_id: 't2' }] },
  ]

  it('按 tool_calls 里的 id / tool_use_id 找到声明它的 assistant（取最后一条）', () => {
    expect(findAssistantIndexForToolCall(messages, 't1')).toBe(1)
    expect(findAssistantIndexForToolCall(messages, 't2')).toBe(3)
    expect(findAssistantIndexForToolCall(messages, null)).toBe(-1)
    expect(findAssistantIndexForToolCall(messages, 'nope')).toBe(-1)
  })

  it('帧自带归属就用它；不带就回查 assistant 的归属；查不到返回 null', () => {
    expect(resolveToolOwnerAgentId({ agent_id: 'X' }, messages)).toBe('X')
    expect(resolveToolOwnerAgentId({ tool_use_id: 't2' }, messages)).toBe('B')  // 老字段 assistant_id
    expect(resolveToolOwnerAgentId({ tool_use_id: 't9' }, messages)).toBeNull()
  })

  it('同一 id 被多条 assistant 声明时取最后一条（重放/续写场景）', () => {
    const dup = [
      { role: 'assistant', agent_id: 'first', tool_calls: [{ id: 't' }] },
      { role: 'assistant', agent_id: 'last', tool_calls: [{ id: 't' }] },
    ]
    expect(resolveToolOwnerAgentId({ tool_use_id: 't' }, dup)).toBe('last')
  })
})

describe('normalizeToolMessage', () => {
  it('overrides 覆盖 msg，但 tool_use_id 取「msg 有就用 msg」', () => {
    expect(normalizeToolMessage({ tool_use_id: 't1', content: 'a' }, { content: 'b', tool_use_id: 'zz' }))
      .toEqual({ tool_use_id: 't1', content: 'b' })
  })

  it('msg 没有 tool_use_id 时可以用 overrides 里的补上', () => {
    expect(normalizeToolMessage({ content: 'a' }, { role: 'tool', tool_use_id: 't7' }))
      .toEqual({ content: 'a', role: 'tool', tool_use_id: 't7' })
  })

  it('两边都没有就不写这个键（不产生 tool_use_id: undefined）', () => {
    const out = normalizeToolMessage({ content: 'a' }, { role: 'tool' })
    expect('tool_use_id' in out).toBe(false)
  })
})
