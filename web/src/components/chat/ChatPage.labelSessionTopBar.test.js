// @vitest-environment jsdom
/**
 * 标签节点的「发起新会话」：继承的执行环境 + 工作区目录要在顶栏站住。
 *
 * 标签走的是另一条聚合链路（labelDoc / summarizeLabel，没有 target 信封，也就没有
 * 「缺字段被当成环境注销」那一段），但会话页顶栏那套设置是同一个形状：环境选择器指向
 * 标签众数环境、📁 指向众数目录，而且同样落在**草稿**上（还没有 sessionId）。
 *
 * 单独一个文件，不跟工作区那两个用例串在一起：workspaceSessionRequest / labelSessionRequest
 * 这类"发起新会话"请求不会被消费（token 不清零），新挂载的 ChatPage 会把上一次 latch 的
 * 请求再应用一遍 —— 同文件里前后用例会互相污染。
 */
import { describe, it, expect, beforeAll, afterAll, vi } from 'vitest'
import { mount, unmount, flushSync } from 'svelte'
import { labelSessionRequest } from '$lib/session-state.svelte.js'
import { invalidateRemoteEnvCache } from '$lib/remote-execution.svelte.js'

const CHILD = 'http://192.168.2.5:7989'
const PARENT_WS = '/home/aiagent/aiagent_home/workspace'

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

async function settle(ms = 40, rounds = 12) {
  for (let i = 0; i < rounds; i++) {
    await new Promise(r => setTimeout(r, Math.max(1, Math.floor(ms / rounds))))
    await flushSync()
  }
}

const envLabel = () => document.querySelector('.env-selector .env-label')?.textContent.trim() ?? null
const workspaceTitle = () => document.querySelector('.workspace-indicator')?.getAttribute('title') ?? null

beforeAll(() => {
  window.matchMedia = window.matchMedia
    || (() => ({ matches: false, media: '', addEventListener() {}, removeEventListener() {}, addListener() {}, removeListener() {} }))
  globalThis.ResizeObserver = globalThis.ResizeObserver || class { observe() {} disconnect() {} }
  vi.stubGlobal('fetch', vi.fn(async (url) => {
    const u = String(url)
    if (u.includes('/v1/remote-envs')) {
      return jsonResponse({ envs: [{ id: CHILD, url: CHILD, transport: 'http' }] })
    }
    if (u.includes('/v1/env-proxy/')) {
      return jsonResponse({ env: { AGENTS_WORKSPACE: 'D:/dev/code/work' } })
    }
    if (u.includes('/v1/env')) {
      return jsonResponse({ env: { AGENTS_WORKSPACE: PARENT_WS, APP_TITLE: 'T' } })
    }
    return jsonResponse({})
  }))
  invalidateRemoteEnvCache()
})

afterAll(() => {
  vi.unstubAllGlobals()
  if (app) { unmount(app); app = null }
  host?.remove()
})

describe('标签节点发起新会话：顶栏设置', () => {
  it('继承的众数环境与会话目录在草稿上站住（页面此刻才挂载也一样）', async () => {
    const ws = 'D:/dev/code/work/metrics'
    labelSessionRequest.label = '跨端标签'
    labelSessionRequest.summary = '聚合概要'
    labelSessionRequest.memory = ''
    labelSessionRequest.config = { workspace: ws, remote_env_id: CHILD }
    labelSessionRequest.token += 1

    const ChatPage = (await import('./ChatPage.svelte')).default
    host = document.createElement('div')
    document.body.appendChild(host)
    app = mount(ChatPage, { target: host })
    await settle(200)

    expect(envLabel()).toContain(CHILD)
    expect(workspaceTitle()).toBe(ws)

    unmount(app)
    app = null
    host.remove()
    host = null
  }, 30_000)
})
