// @vitest-environment jsdom
/**
 * 终端窗口的「销毁」这一半：关闭按钮双击 → destroyTerminal()。
 *
 * 审计 §10 P1-11 点名的 ChatPage `bind:this={termData.ref}` 不只是个告警问题：实例引用
 * 塞在 Map 条目里，Svelte 报 binding_property_non_reactive（绑定写到一次性快照上），
 * destroyTerminal 里那句 `termData.ref.destroy()` 就可能静默失效 —— 而 destroy() 的作用
 * 是在组件从 Map 移除、卸载之前先把 destroyed=true 置上，挡住那些 $effect/自动重连抢回
 * 一条通道。引用归属错了，「关掉终端」就可能变成「关了又自己重开」。
 *
 * 三件事：
 *   1. 双击关闭后母端收到 DELETE /v1/terminals/<sid>（销毁真的发生了，不只是隐藏）；
 *   2. 销毁之后不再有新的 WebSocket 被建出来（没有自动重连）；
 *   3. 实例引用绑在可追踪宿主 terminalRefs[termId] 上，destroyTerminal 走同一宿主取实例，
 *      销毁时按 id 收回 —— 这条是源码契约（bind:this 绑回 Map 条目会重新引入上述静默失效）。
 */
import { describe, it, expect, beforeAll, afterAll, vi } from 'vitest'
import { mount, unmount, flushSync } from 'svelte'
import { readFileSync } from 'node:fs'
import { join } from 'node:path'
import { sessionRestore } from '$lib/session-state.svelte.js'
import { invalidateRemoteEnvCache } from '$lib/remote-execution.svelte.js'

const SID = 's-terminal-destroy'

let frames = []
const sockets = []

class FakeWS {
  static OPEN = 1
  constructor(url) {
    this.url = url
    this.readyState = 1
    this.closed = false
    sockets.push(this)
    setTimeout(() => this.onopen?.(), 0)
  }
  send(text) {
    const msg = JSON.parse(text)
    frames.push(msg)
    if (msg.op === 'open') {
      setTimeout(() => this.onmessage?.({ data: JSON.stringify({ op: 'opened', c: msg.c }) }), 0)
    }
  }
  close() { this.closed = true; this.readyState = 3 }
}

function jsonResponse(payload) {
  return {
    ok: true, status: 200,
    json: async () => payload,
    text: async () => JSON.stringify(payload),
    body: { getReader: () => ({ read: async () => ({ done: true, value: undefined }) }) },
  }
}

let host = null
let app = null
let fetchMock = null

async function settle(ms = 40, rounds = 12) {
  for (let i = 0; i < rounds; i++) {
    await new Promise(r => setTimeout(r, Math.max(1, Math.floor(ms / rounds))))
    await flushSync()
  }
}

const showBtn = () => document.querySelector('.terminal-show-btn')
const closeBtn = () => document.querySelector('.terminal-close-btn')

beforeAll(async () => {
  window.matchMedia = window.matchMedia
    || (() => ({ matches: false, media: '', addEventListener() {}, removeEventListener() {}, addListener() {}, removeListener() {} }))
  globalThis.ResizeObserver = globalThis.ResizeObserver || class { observe() {} disconnect() {} }
  invalidateRemoteEnvCache()
  fetchMock = vi.fn(async (url) => {
    if (String(url).includes('/v1/env')) return jsonResponse({ env: {} })
    return jsonResponse({})
  })
  vi.stubGlobal('fetch', fetchMock)
  vi.stubGlobal('WebSocket', FakeWS)
})

afterAll(() => {
  vi.unstubAllGlobals()
  if (app) { unmount(app); app = null }
  host?.remove()
  host = null
})

describe('终端窗口销毁（关闭按钮双击）', () => {
  it('双击关闭：DELETE 落到母端，且不会自己重连', async () => {
    const ChatPage = (await import('./ChatPage.svelte')).default
    host = document.createElement('div')
    document.body.appendChild(host)
    app = mount(ChatPage, { target: host })
    await settle(30)

    frames = []
    sessionRestore.pending = {
      sessionId: SID,
      messages: [{ role: 'user', content: 'hi' }],
      meta: { terminal: 'enabled', tool_ids: ['read_file', 'exec_cli'] },
    }
    await settle(300)

    // 先展开面板，让关闭按钮出现（单击=隐藏、双击=销毁）
    showBtn().click()
    await settle(120)
    const btn = closeBtn()
    expect(btn).toBeTruthy()

    // 双击：两次点击要在 250ms 的单击判定窗口之内
    btn.click()
    await new Promise(r => setTimeout(r, 30))
    await flushSync()
    closeBtn()?.click()
    await settle(300)

    const deletes = fetchMock.mock.calls.filter(([url, init]) =>
      String(url).includes(`/v1/terminals/${SID}`) && (init?.method || '').toUpperCase() === 'DELETE')
    expect(deletes.length).toBe(1)

    // 销毁不是隐藏：顶栏的 💻 也没了
    expect(closeBtn()).toBeFalsy()
    expect(showBtn()).toBeFalsy()

    // 也没有「关掉又自己重开」：销毁之后再等一轮，连接实例数量不能增长
    const socketCount = sockets.length
    expect(socketCount).toBeGreaterThan(0)
    await settle(400)
    expect(sockets.length).toBe(socketCount)
    expect(sockets.some(s => s.closed)).toBe(true)

    unmount(app)
    app = null
    host.remove()
    host = null
  }, 30_000)

  it('实例引用绑在可追踪宿主上，destroyTerminal 走同一宿主并按 id 收回', () => {
    const src = readFileSync(join(__dirname, 'ChatPage.svelte'), 'utf8')

    // 绑回 Map 条目会重新触发 binding_property_non_reactive，绑定落到一次性快照上
    expect(src).toContain('bind:this={terminalRefs[termId]}')
    expect(src).not.toMatch(/bind:this=\{termData\.ref\}/)
    // 声明处必须是 $state 宿主（普通对象写进去不会被追踪，销毁时也就没地方收回引用）
    expect(src).toMatch(/let terminalRefs = \$state\(\{\}\)/)
    const fn = src.slice(src.indexOf('function destroyTerminal'))
    expect(fn).toContain('terminalRefs[sid]')
    expect(fn).toContain('termRef.destroy()')
    expect(fn).toContain('delete terminalRefs[sid]')
  })
})
