/**
 * applyToolFrame：流式「工具帧」并进消息列表的行为测试（对应 ChatPage 里
 * `msg.role === 'tool'` 分支，拆分前后逐条对照）。
 *
 * 这些是「界面上看不出来、出事却很难查」的路径：并发 agent 抢卡、talk_to 子回复串话、
 * 收尾帧没把 sub_messages 一起关掉、群聊游标没重置导致下一条 assistant 并进旧气泡……
 */
import { describe, it, expect, vi } from 'vitest'
import { applyToolFrame } from './stream-tool-frames.js'

function makeCtx(overrides = {}) {
  const store = { messages: [] }
  const aIdxRef = { value: -1, groupMode: false, groupMap: {} }
  const ctx = {
    msgs: store.messages,
    store,
    aIdxRef,
    sessionKey: '42',
    sessionIdOf: vi.fn((key) => key),
    settleExternallyAnswered: vi.fn(() => false),
    onSettled: vi.fn(),
    ...overrides,
  }
  return ctx
}

// 拆分前 onStreamMsg 每次都把 store.messages 重新读一遍；这里模拟同一帧序列的连续调用
function step(ctx, msg) {
  applyToolFrame(msg, { ...ctx, msgs: ctx.store.messages })
  ctx.msgs = ctx.store.messages
  return ctx
}

const cards = (ctx) => ctx.store.messages.filter((m) => m.role === 'tool')

describe('流式增量（streaming === true）', () => {
  it('第一帧建卡：content=delta、streaming=true、tool_use_id 保留、游标不动', () => {
    let ctx = makeCtx({ aIdxRef: { value: 2, groupMode: false, groupMap: {} } })
    step(ctx, { role: 'tool', name: 'bash', tool_use_id: 't1', streaming: true, delta: 'ls ' })
    expect(cards(ctx)).toEqual([expect.objectContaining({ role: 'tool', name: 'bash', content: 'ls ', streaming: true, tool_use_id: 't1' })])
    expect(ctx.aIdxRef.value).toBe(2)   // 流式帧不重置 assistant 游标
  })

  it('后续帧就地累加，不产生第二张卡', () => {
    let ctx = makeCtx()
    for (const delta of ['ls ', '-la ', '/tmp']) step(ctx, { role: 'tool', name: 'bash', tool_use_id: 't1', streaming: true, delta })
    expect(cards(ctx).length).toBe(1)
    expect(cards(ctx)[0].content).toBe('ls -la /tmp')
  })

  it('没有 tool_use_id 的流式帧：不去重，每帧各一张（与拆分前一致）', () => {
    let ctx = makeCtx()
    step(ctx, { role: 'tool', name: 'x', streaming: true, delta: 'a' })
    step(ctx, { role: 'tool', name: 'x', streaming: true, delta: 'b' })
    expect(cards(ctx).map((c) => c.content)).toEqual(['a', 'b'])
  })

  it('talk_to：子回复按 target_agent_id 分别累加，外层 content 也累加', () => {
    let ctx = makeCtx()
    step(ctx, { role: 'tool', name: 'talk_to', tool_use_id: 'call-1', streaming: true, delta: 'to-A ', target_agent_id: 'agentA', target_agent_nickname: '小A' })
    step(ctx, { role: 'tool', name: 'talk_to', tool_use_id: 'call-1', streaming: true, delta: 'go ', target_agent_id: 'agentA' })
    step(ctx, { role: 'tool', name: 'talk_to', tool_use_id: 'call-1', streaming: true, delta: 'hi ', target_agent_id: 'agentB' })
    const card = cards(ctx)[0]
    expect(cards(ctx).length).toBe(1)
    expect(card.content).toBe('to-A go hi ')
    // 注意（拆分前后一致的原语义）：昵称只在带 target_agent_nickname 的那一帧生效，
    // 后续不带昵称的帧会用 agentKey 覆盖 —— 这里把它钉住，将来要改必须是有意为之。
    expect(card.sub_messages.agentA).toEqual({ agent_id: 'agentA', agent_nickname: 'agentA', content: 'to-A go ', streaming: true })
    expect(card.sub_messages.agentB).toEqual({ agent_id: 'agentB', agent_nickname: 'agentB', content: 'hi ', streaming: true })
  })

  it('talk_to 但没有 target_agent_id：走普通累加路径（不建 sub_messages）', () => {
    let ctx = makeCtx()
    step(ctx, { role: 'tool', name: 'talk_to', tool_use_id: 'c', streaming: true, delta: 'a' })
    step(ctx, { role: 'tool', name: 'talk_to', tool_use_id: 'c', streaming: true, delta: 'b' })
    expect(cards(ctx)[0].content).toBe('ab')
    expect(cards(ctx)[0].sub_messages).toBeUndefined()
  })
})

describe('结束帧（streaming === false）', () => {
  it('就地收尾：streaming=false，带 content 时覆盖，sub_messages 一并收尾', () => {
    let ctx = makeCtx({ aIdxRef: { value: 3, groupMode: false, groupMap: {} } })
    step(ctx, { role: 'tool', name: 'talk_to', tool_use_id: 'c1', streaming: true, delta: 'partial ', target_agent_id: 'agentA' })
    step(ctx, { role: 'tool', name: 'talk_to', tool_use_id: 'c1', streaming: false, content: 'final text' })
    const card = cards(ctx)[0]
    expect(cards(ctx).length).toBe(1)
    expect(card.streaming).toBe(false)
    expect(card.content).toBe('final text')
    expect(card.sub_messages.agentA.streaming).toBe(false)
    expect(ctx.aIdxRef.value).toBe(-1)
  })

  it('没有对应卡时：带 content 才补一条；不带 content 什么都不加', () => {
    let ctx = makeCtx()
    step(ctx, { role: 'tool', name: 't', tool_use_id: 'z', streaming: false, content: 'done' })
    expect(cards(ctx).length).toBe(1)
    cleanupStore(ctx)
    step(ctx, { role: 'tool', name: 't', tool_use_id: 'z2', streaming: false })
    expect(cards(ctx).length).toBe(0)
  })

  it('收尾帧重置群聊游标：只清这一个 agent 的索引', () => {
    const aIdxRef = { value: 5, groupMode: true, groupMap: { A: 1, B: 2 } }
    let ctx = makeCtx({ aIdxRef })
    step(ctx, { role: 'tool', tool_use_id: 'c', streaming: false, content: 'x', agent_id: 'A' })
    expect(aIdxRef.value).toBe(-1)
    expect(aIdxRef.groupMap).toEqual({ B: 2 })
  })
})

describe('正式结果帧（既不是 true 也不是 false）', () => {
  it('临时卡就地收尾：existing 与 msg 合并、sub_messages 关掉 streaming', () => {
    let ctx = makeCtx()
    step(ctx, { role: 'tool', name: 'bash', tool_use_id: 't9', streaming: true, delta: 'half', target_agent_id: 'agentA' })
    step(ctx, { role: 'tool', name: 'bash', tool_use_id: 't9', content: 'RESULT', exit_code: 0 })
    const card = cards(ctx)[0]
    expect(cards(ctx).length).toBe(1)
    expect(card).toMatchObject({ role: 'tool', name: 'bash', tool_use_id: 't9', content: 'RESULT', exit_code: 0, streaming: false })
    expect(ctx.aIdxRef.value).toBe(-1)
  })

  it('没有临时卡：新插一条并保留 tool_use_id', () => {
    let ctx = makeCtx()
    step(ctx, { role: 'tool', name: 'read_file', tool_use_id: 't10', content: 'body' })
    expect(cards(ctx)).toEqual([expect.objectContaining({ role: 'tool', name: 'read_file', tool_use_id: 't10', content: 'body' })])
  })

  it('按 tool_use_id 的声明位置插入，而不是简单追加到末尾', () => {
    const store = {
      messages: [
        { role: 'user', content: 'go' },
        { role: 'assistant', content: '我调用工具', tool_calls: [{ id: 't11', name: 'bash' }] },
        { role: 'assistant', content: '后面还有一条' },
      ],
    }
    let ctx = makeCtx({ store, msgs: store.messages })
    step(ctx, { role: 'tool', name: 'bash', tool_use_id: 't11', content: 'out' })
    const idx = ctx.store.messages.findIndex((m) => m.role === 'tool')
    expect(idx).toBe(2)   // 紧跟声明它的 assistant（insertToolMessage 的落位规则）
  })
})

describe('顺带的两件事', () => {
  it('别的端已答掉的 client-side 调用：撤掉本地还在排队的问题并通知 UI', () => {
    const settle = vi.fn(() => true)
    let ctx = makeCtx({ sessionKey: '__new__', settleExternallyAnswered: settle, onSettled: vi.fn() })
    step(ctx, { role: 'tool', tool_use_id: 'q1', content: 'answered elsewhere' })
    expect(settle).toHaveBeenCalledWith('__new__', 'q1')   // sessionIdOf 负责 '__new__' → 当前 sid
    expect(ctx.onSettled).toHaveBeenCalledTimes(1)
  })

  it('没有排队问题（false）时不通知 UI；tool_call_id 也能作为兜底 id', () => {
    const settle = vi.fn(() => false)
    let ctx = makeCtx({ settleExternallyAnswered: settle })
    step(ctx, { role: 'tool', tool_call_id: 'q2', content: 'x' })
    expect(settle).toHaveBeenCalledWith('42', 'q2')
    expect(ctx.onSettled).not.toHaveBeenCalled()
  })

  it('工具帧不带归属时从声明它的 assistant 找回 agent_id（并发 agent 不抢卡）', () => {
    const store = {
      messages: [
        { role: 'assistant', content: 'A 调用', agent_id: 'A', tool_calls: [{ id: 't1', name: 'bash' }] },
        { role: 'assistant', content: 'B 调用', agent_id: 'B', tool_calls: [{ id: 't2', name: 'bash' }] },
      ],
    }
    let ctx = makeCtx({ store, msgs: store.messages })
    step(ctx, { role: 'tool', name: 'bash', tool_use_id: 't2', streaming: true, delta: 'x' })
    step(ctx, { role: 'tool', name: 'bash', tool_use_id: 't1', streaming: true, delta: 'y' })
    const byId = Object.fromEntries(cards(ctx).map((c) => [c.tool_use_id, c]))
    expect(byId.t2.agent_id).toBe('B')   // 不能被先到的 A 抢走
    expect(byId.t1.agent_id).toBe('A')
    expect(byId.t1.content).toBe('y')
    expect(byId.t2.content).toBe('x')
  })

  it('帧自带 agent_id 时不改写（不被 assistant 归属覆盖）', () => {
    const store = { messages: [{ role: 'assistant', content: 'A 调用', agent_id: 'A', tool_calls: [{ id: 't1', name: 'bash' }] }] }
    let ctx = makeCtx({ store, msgs: store.messages })
    step(ctx, { role: 'tool', name: 'bash', tool_use_id: 't1', agent_id: 'B', streaming: true, delta: 'x' })
    expect(cards(ctx)[0].agent_id).toBe('B')
  })
})

describe('防御', () => {
  it('store 或 msgs 缺失时直接返回，不抛异常', () => {
    expect(() => applyToolFrame({ role: 'tool' }, {})).not.toThrow()
    expect(() => applyToolFrame({ role: 'tool', streaming: true, delta: 'a' }, { msgs: [], aIdxRef: { value: 0, groupMap: {} } })).not.toThrow()
  })
})

function cleanupStore(ctx) {
  ctx.store.messages = []
  ctx.msgs = ctx.store.messages
}
