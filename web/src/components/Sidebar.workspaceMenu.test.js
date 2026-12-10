// @vitest-environment jsdom
/**
 * 工作区目录节点右键菜单测试（与标签节点共享同一套聚合流程/UI）。
 *
 * 验证：
 *   1. **扁平形态**（目录 children 直接是会话 id）与**仍有主题分类副本**的目录都有
 *      且只有两项：生成概要和记忆 / 发起新会话（措辞与标签节点一致）。
 *   2. **排除**：环境容器节点、以及没有身份字段（workspace / workspace_key 都没有）的
 *      遗留节点 —— 不能确定「是哪一个目录」就不出现菜单，绝不猜路径。
 *   3. 生成概要和记忆 → POST 用节点的复合身份键（``规范化环境||规范化路径``）。
 *   4. 发起新会话：已有聚合文档就直接用；成员变了（stale）先重新生成；交给
 *      workspaceSessionRequest 的 config 里，环境 + 工作区是节点强制值（聚合众数不得改写），
 *      并跳转 #/chat。
 *   5. 环境已注销（非本地环境解析不到 environment_id）→ 明确报错，不发起、不降级到本地。
 */
import { describe, it, expect, beforeAll, afterAll, afterEach, vi } from 'vitest'
import { mount, unmount, flushSync } from 'svelte'
import Sidebar from './Sidebar.svelte'
import * as api from '$lib/api.js'
import { workspaceSessionRequest } from '$lib/session-state.svelte.js'

const FLAT_PATH = '2/3'        // 工作区根(2) → /data/alpha(3)，children 是会话 id
const DEEP_PATH = '2/4'        // 同一个目录，但 children 是主题分类副本
const LEGACY_PATH = '2/5'      // 遗留节点：没有 workspace / workspace_key

/** 单环境形态：工作区根下直接是目录节点（后端省略环境层） */
const TREE = [
  {
    id: 2, name: '🗂️ 工作区', type: 'workspace', session_count: 4,
    default_workspace_key: 'local||/data/default',
    children: [
      {
        id: 3, name: 'alpha', type: 'workspace', workspace: '/data/alpha',
        environment: 'local', environment_id: '', workspace_key: 'local||/data/alpha',
        session_count: 2, children: ['s1', 's2'], stats: {},
      },
      {
        id: 4, name: 'beta', type: 'workspace', workspace: '/data/beta',
        environment: 'local', environment_id: '', workspace_key: 'local||/data/beta',
        session_count: 2,
        children: [
          { id: 1, name: '部署', type: 'category', session_count: 1, children: ['s3'], stats: {} },
          { id: 2, name: '未分类', type: 'category', session_count: 1, children: ['s4'], stats: {} },
        ],
        stats: {},
      },
      // 遗留节点：只有名字，没有任何身份字段 → 无法确定是哪一个目录，不能出菜单
      { id: 5, name: 'gamma', type: 'workspace', session_count: 1, children: ['s5'], stats: {} },
    ],
    stats: { workspace_count: 3, environment_count: 1 },
  },
  {
    id: 7, name: '💻 终端', type: 'terminal', session_count: 0,
    children: [{ id: 1, name: '本地', type: 'terminal', env_id: '', children: [], stats: {} }],
    stats: {},
  },
]

/** 多环境形态：环境容器（2/1）下才是目录（2/1/3）；两个环境的 id 都可路由 */
function envTree(envKey, envId) {
  return [
    {
      id: 2, name: '🗂️ 工作区', type: 'workspace', session_count: 1,
      children: [
        {
          id: 1, name: envKey, type: 'environment', environment: envKey,
          environment_id: envId, session_count: 1,
          children: [
            {
              id: 3, name: 'alpha', type: 'workspace', workspace: '/data/alpha',
              environment: envKey, environment_id: envId,
              workspace_key: `${envKey}||/data/alpha`,
              session_count: 1, children: ['s9'], stats: {},
            },
          ],
          stats: {},
        },
      ],
      stats: { workspace_count: 1, environment_count: 1 },
    },
  ]
}

const VALID_ENV_TREE = envTree('srv2:8080', 'http://srv2:8080')
/** 远端环境已注销：environment_id 是空占位，不能拿它发起新会话 */
const STALE_ENV_TREE = envTree('srv2:8080', '')

/**
 * 线上旧树（TREE_VERSION=9，服务未重启时磁盘上还是这个形状）：环境容器只带
 * ``environment``，目录节点只带 ``workspace`` —— 环境必须从容器补，不能当成 local。
 * 终端根的孩子就是注册表（remote_envs.json）里的环境，用来断定环境是否还能路由。
 */
function legacyTree(withRemoteInRegistry = true) {
  const registry = [
    { id: 1, name: '本地', type: 'terminal', environment: 'local', env_id: '', children: [], stats: {} },
  ]
  if (withRemoteInRegistry) {
    registry.push({
      id: 2, name: '192.168.2.5:7989', type: 'terminal', environment: '192.168.2.5:7989',
      env_id: 'http://192.168.2.5:7989', children: [], stats: {},
    })
  }
  return [
    {
      id: 2, name: '🗂️ 工作区', type: 'workspace', session_count: 12,
      children: [
        {
          id: 2, name: '192.168.2.5:7989', type: 'environment', environment: '192.168.2.5:7989',
          session_count: 12,
          children: [
            {
              id: 1, name: 'hospital_helper', type: 'workspace',
              workspace: 'D:\\Sources\\hospital_helper', session_count: 12,
              children: [
                { id: 1, name: '未分类', type: 'category', session_count: 12, children: ['s7'], stats: {} },
              ],
              stats: {},
            },
          ],
          stats: {},
        },
      ],
      stats: { workspace_count: 1, environment_count: 1 },
    },
    { id: 3, name: '💻 终端', type: 'terminal', session_count: 0, children: registry, stats: {} },
  ]
}

const LEGACY_DIR_PATH = '2/2/1'   // 工作区根 → 环境容器 → 目录
const LEGACY_ENV_PATH = '2/2'     // 环境容器本身
const LEGACY_KEY = '192.168.2.5:7989||D:\\Sources\\hospital_helper'

vi.mock('$lib/api.js', async () => {
  const actual = await vi.importActual('$lib/api.js')
  return {
    ...actual,
    sessions: {
      ...actual.sessions,
      list: vi.fn(async () => ({ sessions: [], has_more: false })),
      tree: vi.fn(async () => ({ tree: TREE })),
      summarizeWorkspace: vi.fn(async (key) => ({
        doc: {
          workspace_key: key, summary: `S(${key})`, memory: `M(${key})`,
          config: { model_id: 'm1', agent_ids: ['a1'], tool_ids: ['t1'], remote_env_id: '', workspace: '' },
        },
      })),
      workspaceDoc: vi.fn(async (key) => ({
        found: true, stale: false, summary: '已有概要', memory: '已有记忆',
        target: { workspace_key: key, environment: 'local', environment_id: '', workspace: '/data/alpha',
                  environment_exists: true, forced: true },
        config: { model_id: 'm1', agent_ids: ['a1'], tool_ids: ['t1'] },
        session_ids: ['s1', 's2'], session_count: 2,
      })),
    },
  }
})

function jsonResponse(payload) {
  return {
    ok: true,
    status: 200,
    json: async () => payload,
    body: { getReader: () => ({ read: async () => ({ done: true, value: undefined }) }) },
  }
}

let host = null
let instance = null

async function drain(rounds = 12) {
  for (let i = 0; i < rounds; i++) await Promise.resolve()
  await flushSync()
}

async function mountSidebarWorkspace(tree = TREE) {
  api.sessions.tree.mockResolvedValue({ tree })
  host = document.createElement('div')
  document.body.appendChild(host)
  instance = mount(Sidebar, { target: host })
  await drain()
  const buttons = document.querySelectorAll('.session-panel-heading .mode-btn')
  const wsButton = [...buttons].find(b => (b.getAttribute('aria-label') || '').includes('工作区'))
  wsButton.click()
  await drain()
}

/** 右键某个树节点；返回菜单项（无菜单 → 空数组） */
async function openMenu(path) {
  const row = document.querySelector(`[data-category-path="${path}"]`)
  expect(row, `节点 ${path} 未出现`).toBeTruthy()
  row.dispatchEvent(new MouseEvent('contextmenu', {
    bubbles: true, cancelable: true, clientX: 30, clientY: 40,
  }))
  await drain()
  return [...document.querySelectorAll('.terminal-node-menu-item')]
}

/** 展开一个树节点（多环境形态下目录挂在环境容器里，要先展开才看得见） */
async function expandNode(path) {
  const row = document.querySelector(`[data-category-path="${path}"]`)
  expect(row, `节点 ${path} 未出现`).toBeTruthy()
  row.click()
  await drain()
}

function itemText(item) {
  const emoji = item.querySelector('.menu-emoji')
  return (emoji ? item.textContent.replace(emoji.textContent, '') : item.textContent).trim()
}

beforeAll(() => {
  Element.prototype.getBoundingClientRect = () => ({
    width: 0, height: 0, top: 0, left: 0, right: 0, bottom: 0, x: 0, y: 0,
  })
  Object.defineProperty(window, 'innerHeight', { value: 800, configurable: true, writable: true })
  Object.defineProperty(window, 'innerWidth', { value: 1200, configurable: true, writable: true })
  vi.stubGlobal('fetch', vi.fn(async (path) => {
    const url = String(path)
    if (url.startsWith('/v1/sessions/tree')) return jsonResponse({ tree: TREE })
    return jsonResponse({ sessions: [], has_more: false })
  }))
})

afterEach(() => {
  if (instance) unmount(instance)
  instance = null
  host?.remove()
  host = null
  workspaceSessionRequest.token = 0
  workspaceSessionRequest.workspaceKey = ''
  workspaceSessionRequest.summary = ''
  workspaceSessionRequest.memory = ''
  workspaceSessionRequest.config = null
  window.location.hash = ''
  vi.clearAllMocks()
})

afterAll(() => {
  vi.unstubAllGlobals()
})

describe('工作区目录节点右键菜单', () => {
  it('扁平形态目录：两项动作，措辞与标签节点一致', async () => {
    await mountSidebarWorkspace()
    const items = await openMenu(FLAT_PATH)
    expect(items.length).toBe(2)
    expect(itemText(items[0])).toBe('生成概要和记忆')
    expect(itemText(items[1])).toBe('发起新会话')
  })

  it('仍有主题分类副本的目录：同样两项（目录本身的成员/聚合照样能算）', async () => {
    await mountSidebarWorkspace()
    const items = await openMenu(DEEP_PATH)
    expect(items.length).toBe(2)
    expect(itemText(items[0])).toBe('生成概要和记忆')
    expect(itemText(items[1])).toBe('发起新会话')
  })

  it('缺身份字段的遗留节点不出现菜单（无法确定是哪条路径就不猜）', async () => {
    await mountSidebarWorkspace()
    expect(await openMenu(LEGACY_PATH)).toEqual([])
  })

  it('环境容器节点不出现菜单（它不是目录）', async () => {
    await mountSidebarWorkspace(STALE_ENV_TREE)
    expect(await openMenu('2/1')).toEqual([])
  })

  it('生成概要和记忆：按节点的复合身份键请求', async () => {
    await mountSidebarWorkspace()
    const items = await openMenu(DEEP_PATH)
    items[0].click()
    await drain()
    expect(api.sessions.summarizeWorkspace).toHaveBeenCalledWith('local||/data/beta')
    expect(document.querySelector('.label-action-status')).toBeTruthy()
  })

  it('发起新会话：已有文档直接用，环境+工作区是节点强制值，并跳转 #/chat', async () => {
    await mountSidebarWorkspace()
    const items = await openMenu(FLAT_PATH)
    items[1].click()
    await drain()
    // 已有可用文档 → 不重新生成
    expect(api.sessions.summarizeWorkspace).not.toHaveBeenCalled()
    expect(api.sessions.workspaceDoc).toHaveBeenCalledWith('local||/data/alpha')
    expect(workspaceSessionRequest.workspaceKey).toBe('local||/data/alpha')
    expect(workspaceSessionRequest.summary).toBe('已有概要')
    expect(workspaceSessionRequest.token).toBe(1)
    // 聚合众数只补 model/agent/tool，环境与工作区由节点强制
    expect(workspaceSessionRequest.config.model_id).toBe('m1')
    // 本地节点：不注入远端环境（聚合里若有陈旧 remote_env_id 也不能带进来）
    expect(workspaceSessionRequest.config.workspace).toBe('/data/alpha')
    expect(workspaceSessionRequest.config.remote_env_id ?? '').toBe('')
    expect(window.location.hash).toBe('#/chat')
  })

  it('远端节点：环境+工作区是节点强制值，聚合众数不得改写', async () => {
    // 聚合众数里环境/路径都是别的值 —— 节点说了算，众数只补 model/agent/tool
    api.sessions.workspaceDoc.mockResolvedValueOnce({
      found: true, stale: false, summary: 'S', memory: 'M',
      target: {
        workspace_key: 'srv2:8080||/data/alpha', environment: 'srv2:8080',
        environment_id: 'http://srv2:8080', workspace: '/data/alpha',
        environment_exists: true, forced: true,
      },
      config: { model_id: 'm9', workspace: '/some/other', remote_env_id: 'http://stale-env' },
    })
    await mountSidebarWorkspace(VALID_ENV_TREE)
    await expandNode('2/1')
    const items = await openMenu('2/1/3')
    expect(items.length).toBe(2)
    items[1].click()
    await drain()
    expect(workspaceSessionRequest.workspaceKey).toBe('srv2:8080||/data/alpha')
    expect(workspaceSessionRequest.config.model_id).toBe('m9')
    expect(workspaceSessionRequest.config.workspace).toBe('/data/alpha')
    expect(workspaceSessionRequest.config.remote_env_id).toBe('http://srv2:8080')
  })

  it('远端节点 + 这次点击里才生成聚合：summarize 只回落盘文档时不得把在用环境判成失效', async () => {
    // 后端 POST summarize 返回的是落盘文档本身，没有 GET 那层 target 信封（旧服务端
    // 进程未重启时就是这个形状）。首次生成 / 成员漂移（stale）都要在这一跳里重新生成，
    // 此时若因为"缺 target"就丢掉节点的环境 id，就会出现「明明注册在表里、却报
    // 执行环境已不在登记表里」。
    api.sessions.workspaceDoc.mockResolvedValueOnce({
      found: false, stale: false, summary: '', memory: '', config: {},
      target: {
        workspace_key: 'srv2:8080||/data/alpha', environment: 'srv2:8080',
        environment_id: 'http://srv2:8080', workspace: '/data/alpha',
        environment_exists: true, forced: true,
      },
      session_ids: ['s9'], session_count: 1,
    })
    api.sessions.summarizeWorkspace.mockResolvedValueOnce({
      doc: {
        workspace_key: 'srv2:8080||/data/alpha', environment: 'srv2:8080',
        workspace: '/data/alpha', summary: '新概要', memory: '新记忆',
        config: { model_id: 'm1', workspace: '/data/alpha', remote_env_id: 'http://srv2:8080' },
      },
    })
    await mountSidebarWorkspace(VALID_ENV_TREE)
    await expandNode('2/1')
    const items = await openMenu('2/1/3')
    items[1].click()
    await drain(20)
    expect(api.sessions.summarizeWorkspace).toHaveBeenCalledWith('srv2:8080||/data/alpha')
    const status = document.querySelector('.label-action-status.error')
    expect(status, '不该报环境失效').toBeFalsy()
    expect(workspaceSessionRequest.token, '新会话应当发起').toBe(1)
    expect(workspaceSessionRequest.summary).toBe('新概要')
    expect(workspaceSessionRequest.workspaceKey).toBe('srv2:8080||/data/alpha')
    expect(workspaceSessionRequest.config.workspace).toBe('/data/alpha')
    expect(workspaceSessionRequest.config.remote_env_id).toBe('http://srv2:8080')
    expect(window.location.hash).toBe('#/chat')
  })

  it('同上，落盘文档里也没有 remote_env_id/workspace：退回节点身份，而不是当成 local', async () => {
    api.sessions.workspaceDoc.mockResolvedValueOnce({
      found: true, stale: true, summary: '旧概要', memory: '', config: {},
      target: {
        workspace_key: 'srv2:8080||/data/alpha', environment: 'srv2:8080',
        environment_id: 'http://srv2:8080', workspace: '/data/alpha',
        environment_exists: true, forced: true,
      },
      session_ids: ['s9'], session_count: 1,
    })
    api.sessions.summarizeWorkspace.mockResolvedValueOnce({
      doc: {
        workspace_key: 'srv2:8080||/data/alpha', environment: 'srv2:8080',
        workspace: '', summary: 'S', memory: 'M',
        config: { model_id: 'm1', workspace: '', remote_env_id: '' },
      },
    })
    await mountSidebarWorkspace(VALID_ENV_TREE)
    await expandNode('2/1')
    const items = await openMenu('2/1/3')
    items[1].click()
    await drain(20)
    const status = document.querySelector('.label-action-status.error')
    expect(status, '不该报环境失效').toBeFalsy()
    expect(workspaceSessionRequest.token).toBe(1)
    expect(workspaceSessionRequest.config.remote_env_id).toBe('http://srv2:8080')
    expect(workspaceSessionRequest.config.workspace).toBe('/data/alpha')
  })

  it('成员已变化（stale）：先重新生成，不把缺口当完整上下文', async () => {
    api.sessions.workspaceDoc.mockResolvedValueOnce({
      found: true, stale: true, summary: '旧概要', memory: '旧记忆',
      target: { workspace_key: 'local||/data/alpha', environment: 'local',
                environment_id: '', workspace: '/data/alpha', environment_exists: true },
      config: {},
    })
    await mountSidebarWorkspace()
    const items = await openMenu(FLAT_PATH)
    items[1].click()
    await drain(20)
    expect(api.sessions.summarizeWorkspace).toHaveBeenCalledWith('local||/data/alpha')
    expect(workspaceSessionRequest.summary).toBe('S(local||/data/alpha)')
    expect(workspaceSessionRequest.token).toBe(1)
  })

  it('环境已注销：明确报错，不发起新会话，也不静默降级到本地', async () => {
    await mountSidebarWorkspace(STALE_ENV_TREE)
    await expandNode('2/1')
    const items = await openMenu('2/1/3')
    expect(items.length).toBe(2)
    items[1].click()
    await drain()
    expect(api.sessions.workspaceDoc).not.toHaveBeenCalled()
    expect(workspaceSessionRequest.token).toBe(0)
    const status = document.querySelector('.label-action-status')
    expect(status, '应显示环境失效提示').toBeTruthy()
    expect(status.textContent).toContain('srv2:8080')
    expect(window.location.hash).not.toBe('#/chat')
  })
  it('旧树（v9）形状：目录菜单取外层容器的环境，不猜 local', async () => {
    await mountSidebarWorkspace(legacyTree(true))
    await expandNode(LEGACY_ENV_PATH)
    const items = await openMenu(LEGACY_DIR_PATH)
    expect(items.length, '旧树里的目录节点也要有菜单').toBe(2)
    items[0].click()
    await drain()
    // 复合键里的环境来自容器（当成 local 就会把远端目录的会话聚合到本地）
    expect(api.sessions.summarizeWorkspace).toHaveBeenCalledWith(LEGACY_KEY)
  })

  it('旧树里的环境容器仍不出菜单；登记表里有的环境不被误判失效', async () => {
    await mountSidebarWorkspace(legacyTree(true))
    expect(await openMenu(LEGACY_ENV_PATH)).toEqual([])
    await expandNode(LEGACY_ENV_PATH)
    api.sessions.workspaceDoc.mockResolvedValueOnce({
      found: true, stale: false, summary: 'S', memory: 'M',
      target: {
        workspace_key: LEGACY_KEY, environment: '192.168.2.5:7989',
        environment_id: 'http://192.168.2.5:7989', workspace: 'D:\\Sources\\hospital_helper',
        environment_exists: true, forced: true,
      },
      config: {},
    })
    const items = await openMenu(LEGACY_DIR_PATH)
    items[1].click()
    await drain(20)
    expect(api.sessions.workspaceDoc).toHaveBeenCalledWith(LEGACY_KEY)
    expect(workspaceSessionRequest.token).toBe(1)
    expect(workspaceSessionRequest.config.remote_env_id).toBe('http://192.168.2.5:7989')
    expect(workspaceSessionRequest.config.workspace).toBe('D:\\Sources\\hospital_helper')
  })

  it('旧树里环境不在登记表：后端说 environment_exists=false 就明确报错，不发起', async () => {
    await mountSidebarWorkspace(legacyTree(false))
    await expandNode(LEGACY_ENV_PATH)
    api.sessions.workspaceDoc.mockResolvedValueOnce({
      found: true, stale: false, summary: 'S', memory: 'M',
      target: {
        workspace_key: LEGACY_KEY, environment: '192.168.2.5:7989', environment_id: '',
        workspace: 'D:\\Sources\\hospital_helper', environment_exists: false, forced: true,
      },
      config: {},
    })
    const items = await openMenu(LEGACY_DIR_PATH)
    items[1].click()
    await drain(20)
    expect(workspaceSessionRequest.token).toBe(0)
    const status = document.querySelector('.label-action-status')
    expect(status, '应显示环境失效提示').toBeTruthy()
    expect(status.textContent).toContain('192.168.2.5:7989')
    expect(window.location.hash).not.toBe('#/chat')
  })
})
