// @vitest-environment jsdom
/**
 * 工作区目录节点右键「发起新会话」：会话页顶栏必须**照着节点把这套设置摆好**。
 *
 * 顶栏上有两件事是这条链路欠下的：
 *   1. 执行环境选择器（🌐）要跟节点所在环境一致 —— 节点在远端子端，草稿就不能是本地；
 *   2. 工作区目录（📁）要指向**节点那条路径**，而不是切环境后被子端默认工作区、或母端
 *      AGENTS_WORKSPACE 顶掉。顶栏那条 📁 只在「工作区是自定义的」时出现
 *      （workspacePath 非空、且 != 界面默认工作区），所以它没出现/指错，等于设置没做。
 *
 * 远端这一条尤其容易翻车：切环境本身会把工作区重绑到子端默认值（handleRemoteEnvChange
 * 里的 fetchRemoteWorkspacePath），草稿又没有 sessionId，rememberSessionWorkspace 记不
 * 下来 —— 谁在后面补一手，节点路径就没了。
 */
import { describe, it, expect, beforeAll, afterAll, vi } from 'vitest'
import { mount, unmount, flushSync } from 'svelte'
import { workspaceSessionRequest } from '$lib/session-state.svelte.js'
import { invalidateRemoteEnvCache } from '$lib/remote-execution.svelte.js'

const CHILD = 'http://192.168.2.5:7989'
const PARENT_WS = '/home/aiagent/aiagent_home/workspace'
const CHILD_DEFAULT_WS = 'D:/dev/code/work'
const NODE_WS = 'D:/dev/code/work/metrics'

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

/** Real ticks: the env switch and the child's default workspace resolve async. */
async function settle(ms = 40, rounds = 12) {
  for (let i = 0; i < rounds; i++) {
    await new Promise(r => setTimeout(r, Math.max(1, Math.floor(ms / rounds))))
    await flushSync()
  }
}

const envLabel = () => document.querySelector('.env-selector .env-label')?.textContent.trim() ?? null
const workspaceTitle = () => document.querySelector('.workspace-indicator')?.getAttribute('title') ?? null

async function openChat() {
  const ChatPage = (await import('./ChatPage.svelte')).default
  host = document.createElement('div')
  document.body.appendChild(host)
  app = mount(ChatPage, { target: host })
  await settle(30)
}

function closeChat() {
  unmount(app)
  app = null
  host.remove()
  host = null
}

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
      // The child's own default workspace: switching environments re-binds the
      // workspace to THIS value, which is exactly what must not win.
      return jsonResponse({ env: { AGENTS_WORKSPACE: CHILD_DEFAULT_WS } })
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

describe('工作区节点发起新会话：顶栏设置', () => {
  it('远端节点：执行环境指向该环境，工作区目录是节点那条路径（不是子端默认、也不是母端默认）', async () => {
    await openChat()

    workspaceSessionRequest.workspaceKey = `Win||${NODE_WS}`
    workspaceSessionRequest.name = `Win: ${NODE_WS}`
    workspaceSessionRequest.summary = '聚合概要'
    workspaceSessionRequest.memory = ''
    workspaceSessionRequest.config = { workspace: NODE_WS, remote_env_id: CHILD }
    workspaceSessionRequest.token += 1
    await settle(120)

    expect(envLabel()).toContain(CHILD)
    // 📁 出现，且指向节点路径：既不是切环境带出来的子端默认，也不是母端 AGENTS_WORKSPACE。
    expect(workspaceTitle()).toBe(NODE_WS)

    closeChat()
  }, 30_000)

  it('本地节点：工作区目录同样按节点摆好，且后续环境刷新不会再把它顶回默认', async () => {
    await openChat()

    workspaceSessionRequest.workspaceKey = `local||/home/user/proj-a`
    workspaceSessionRequest.name = `/home/user/proj-a`
    workspaceSessionRequest.summary = '聚合概要'
    workspaceSessionRequest.memory = ''
    workspaceSessionRequest.config = { workspace: '/home/user/proj-a' }
    workspaceSessionRequest.token += 1
    await settle(80)

    expect(workspaceTitle()).toBe('/home/user/proj-a')
    expect(envLabel()).not.toContain(CHILD)

    closeChat()
  }, 30_000)

  it('ChatPage 是这次点击才挂载的（从别的页面进来）：挂载时的 /v1/env 刷新不能把节点目录顶回默认', async () => {
    // 请求先落定、页面后挂载 —— 用户在 #/setup、#/env 上右键发起就是这个顺序：
    // onMount 里的 fetchWorkspacePath() 与「发起新会话」effect 同时起跑，谁后落地谁说话。
    workspaceSessionRequest.workspaceKey = 'local||/home/user/proj-b'
    workspaceSessionRequest.name = '/home/user/proj-b'
    workspaceSessionRequest.summary = '聚合概要'
    workspaceSessionRequest.memory = ''
    workspaceSessionRequest.config = { workspace: '/home/user/proj-b' }
    workspaceSessionRequest.token += 1

    await openChat()
    await settle(200)

    expect(workspaceTitle()).toBe('/home/user/proj-b')

    closeChat()
  }, 30_000)
})
