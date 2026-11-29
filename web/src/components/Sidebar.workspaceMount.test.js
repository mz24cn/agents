// @vitest-environment jsdom
/**
 * 「即时挂载」的侧边栏行为回归 —— 新建 / 派生 / 老会话再开一轮，都不用刷新页面、
 * 也不额外问后端「这条会话属于哪个月/哪个目录」，当场按后端同一套规则挂好。
 *
 * 覆盖的点（都是用户实测提过的现象）：
 *   1. 新建会话：工作区目录成员 +1，创建月份（202603）当场出现，且**老会话没被搬到
 *      当前月份**（202602 还是 1 条）。
 *   2. 默认工作区归并：请求带的是空 workspace（本地）→ 挂到工作区根上
 *      ``default_workspace_key`` 指的那条路径，而不是凭空多出一个「未指定工作区」桶。
 *   3. 跨环境同路径隔离：同一 ``/data/alpha`` 在两个环境下是两个节点，只有环境匹配的那个
 *      成员数变。
 *   4. 环境未知时不猜：创建事件没带环境、这一页也没读过它的 meta → 只挂月份，
 *      绝不新建/挂进某个环境的目录节点。
 *   5. 老会话再开一轮：回到自己那个月份工作区，不产生当前月份节点。
 *   6. 竞态：晚到的旧列表快照不能把本地刚挂载的那一行抹掉。
 *
 * mock 的 list **故意不返回**这些新会话，等价于线上「后端这一刻的取数里没有它」。
 */
import { describe, it, expect, beforeAll, afterEach, afterAll, vi } from 'vitest'
import { mount, unmount, flushSync } from 'svelte'
import Sidebar from './Sidebar.svelte'
import * as api from '$lib/api.js'
import { newSessionCreated, sessionForked } from '$lib/session-state.svelte.js'
import { rememberSessionMeta } from '$lib/session-env-registry.svelte.js'

const hub = vi.hoisted(() => ({ push: null }))

vi.mock('$lib/api.js', async () => {
  const actual = await vi.importActual('$lib/api.js')
  return {
    ...actual,
    subscribeSessionEvents: vi.fn((cb) => {
      hub.push = cb
      return () => { hub.push = null }
    }),
    sessions: {
      ...actual.sessions,
      list: vi.fn(async () => ({ sessions: [], has_more: false })),
      tree: vi.fn(async () => ({ tree: [] })),
      search: vi.fn(async () => ({ sessions: [], has_more: false })),
    },
  }
})

const WS_PATH = '2/3'          // 工作区根(2) → alpha(/data/alpha)(3)
const MONTH_PATH = '5/1'       // 会话历史根(5) → 202602(1)

/** 单环境形态（数据里省略环境层）：一个目录 + 一个月份 */
function singleEnvTree() {
  return [
    {
      id: 2, name: '🗂️ 工作区', type: 'workspace', session_count: 1,
      default_workspace_key: 'local||/data/default',
      children: [
        {
          id: 3, name: 'alpha', type: 'workspace', workspace: '/data/alpha',
          environment: 'local', environment_id: '', workspace_key: 'local||/data/alpha',
          session_count: 1, children: ['s1'], stats: {},
        },
      ],
      stats: { workspace_count: 1, environment_count: 1 },
    },
    {
      id: 5, name: '📅 会话历史', type: 'history', session_count: 1,
      children: [
        { id: 1, name: '202602', type: 'month', session_count: 1, children: ['s1'], stats: {} },
      ],
      stats: { month_count: 1 },
    },
  ]
}

/** 多环境形态：同一个 /data/alpha 在 local 与 srv2:8080 下是两个节点 */
function twoEnvTree() {
  const wsNode = (id, envKey, envId) => ({
    id, name: 'alpha', type: 'workspace', workspace: '/data/alpha',
    environment: envKey, environment_id: envId,
    workspace_key: `${envKey}||/data/alpha`,
    session_count: 1, children: ['s1'], stats: {},
  })
  return [
    {
      id: 2, name: '🗂️ 工作区', type: 'workspace', session_count: 2,
      default_workspace_key: 'local||/data/default',
      children: [
        {
          id: 1, name: '本地', type: 'environment', environment: 'local', environment_id: '',
          session_count: 1, children: [wsNode(3, 'local', '')], stats: {},
        },
        {
          id: 2, name: 'srv2:8080', type: 'environment', environment: 'srv2:8080',
          environment_id: 'http://srv2:8080',
          session_count: 1, children: [wsNode(4, 'srv2:8080', 'http://srv2:8080')], stats: {},
        },
      ],
      stats: { workspace_count: 2, environment_count: 2 },
    },
    {
      id: 5, name: '📅 会话历史', type: 'history', session_count: 1,
      children: [
        { id: 1, name: '202602', type: 'month', session_count: 1, children: ['s1'], stats: {} },
      ],
      stats: { month_count: 1 },
    },
  ]
}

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

async function drain(rounds = 20) {
  for (let i = 0; i < rounds; i++) await Promise.resolve()
  await flushSync()
}

async function mountSidebar() {
  host = document.createElement('div')
  document.body.appendChild(host)
  instance = mount(Sidebar, { target: host })
  await drain(30)
}

function modeBtn(keyword) {
  return [...document.querySelectorAll('.session-panel-heading .mode-btn')]
    .find(b => (b.getAttribute('aria-label') || '').includes(keyword))
}

async function goMode(keyword) {
  const btn = modeBtn(keyword)
  expect(btn, `未找到 ${keyword} 模式按钮`).toBeTruthy()
  btn.click()
  await drain(30)
}

/** 树上某一行的成员计数（节点不存在 → null） */
function nodeCount(path) {
  const row = document.querySelector(`.category-row[data-category-path="${path}"]`)
  if (!row) return null
  return Number(row.querySelector('.category-count')?.textContent ?? NaN)
}
function nodeName(path) {
  return document.querySelector(`.category-row[data-category-path="${path}"] .category-name`)
    ?.textContent || ''
}

async function expand(path) {
  const row = document.querySelector(`.category-row[data-category-path="${path}"]`)
  expect(row, `节点 ${path} 未出现`).toBeTruthy()
  row.click()
  await drain(30)
}

function visibleOrder() {
  return [...document.querySelectorAll('.session-list .session-row')]
    .map(r => r.getAttribute('data-session-id'))
}

function resetSharedState() {
  for (const key of ['sessionId', 'firstUserMessage', 'title', 'labels', 'env', 'workspace', 'createdAt']) {
    newSessionCreated[key] = null
  }
  for (const key of ['sessionId', 'parentSessionId', 'title', 'env', 'workspace', 'createdAt']) {
    sessionForked[key] = null
  }
}

beforeAll(() => {
  Element.prototype.getBoundingClientRect = () => ({
    width: 0, height: 0, top: 0, left: 0, right: 0, bottom: 0, x: 0, y: 0,
  })
  Object.defineProperty(window, 'innerHeight', { value: 800, configurable: true, writable: true })
  Object.defineProperty(window, 'innerWidth', { value: 1200, configurable: true, writable: true })
  vi.stubGlobal('fetch', vi.fn(async () => jsonResponse({ tree: [], sessions: [], has_more: false })))
})

afterEach(() => {
  if (instance) { unmount(instance); instance = null }
  if (host) { host.remove(); host = null }
  hub.push = null
  resetSharedState()
  api.sessions.list.mockReset()
  api.sessions.list.mockImplementation(async () => ({ sessions: [], has_more: false }))
  api.sessions.tree.mockReset()
  api.sessions.tree.mockResolvedValue({ tree: [] })
  api.sessions.search.mockReset()
  api.sessions.search.mockImplementation(async () => ({ sessions: [], has_more: false }))
})

afterAll(() => {
  vi.unstubAllGlobals()
})

describe('工作区目录与创建月份的即时挂载', () => {
  it('新建会话：目录成员 +1、创建月份当场出现，老会话不被搬到当前月份', async () => {
    api.sessions.tree.mockResolvedValue({ tree: singleEnvTree() })
    api.sessions.list.mockImplementation(async (page, size, category) => (
      category === WS_PATH
        ? { sessions: [{ session_id: 's1', title: '老会话', created_at: '2026-02-10T10:00:00' }], has_more: false }
        : { sessions: [{ session_id: 's0', title: '整体列表原有会话' }], has_more: true }
    ))
    await mountSidebar()
    await goMode('工作区')
    expect(nodeCount(WS_PATH)).toBe(1)
    const listCalls = api.sessions.list.mock.calls.length
    const treeCalls = api.sessions.tree.mock.calls.length

    // ChatPage 的创建事件带着本轮请求参数（本地 + /data/alpha）与创建时刻
    newSessionCreated.sessionId = '260315_101010'
    newSessionCreated.firstUserMessage = '在 alpha 里新建的一轮'
    newSessionCreated.env = ''
    newSessionCreated.workspace = '/data/alpha'
    await drain(30)

    // 工作区目录：成员数当场变 2（不刷新页面、不再问后端）
    expect(nodeCount(WS_PATH)).toBe(2)
    // 历史模式：新会话按 sid 的创建时刻挂进 202603；202602 还是 1 条（老会话没被搬走）
    await goMode('月')
    expect(nodeCount(MONTH_PATH)).toBe(1)
    const marchRow = [...document.querySelectorAll('.category-row')]
      .find(r => nodeName(r.getAttribute('data-category-path')) === '202603')
    expect(marchRow, '202603 月份节点没有出现').toBeTruthy()
    expect(Number(marchRow.querySelector('.category-count')?.textContent)).toBe(1)
    // 归属是这一页当场算的：不为了「属于哪个月/哪个目录」再问后端一次
    expect(api.sessions.list.mock.calls.length, '不该为归属再请求列表').toBe(listCalls)
    expect(api.sessions.tree.mock.calls.length, '不该为归属再请求整棵树').toBe(treeCalls)
  })

  it('新环境 + 新目录：环境层级与目录节点当场补出，id 沿用同级 max+1', async () => {
    api.sessions.tree.mockResolvedValue({ tree: twoEnvTree() })
    api.sessions.list.mockResolvedValue({ sessions: [], has_more: false })
    await mountSidebar()
    await goMode('工作区')
    // 本地/srv2:8080 两个环境容器（2/1、2/2）
    expect(nodeName('2/1')).toBe('本地')
    expect(nodeCount('2/3')).toBeNull()

    newSessionCreated.sessionId = '260401_080000'
    newSessionCreated.firstUserMessage = '新环境里的一轮'
    newSessionCreated.env = 'http://srv3:9000'
    newSessionCreated.workspace = '/data/gamma'
    await drain(30)

    // 环境容器 id = 兄弟层 max(1,2)+1 = 3；新容器下的目录节点从 1 起（后端也是「同级 max+1」）
    expect(nodeName('2/3')).toBe('srv3:9000')
    await expand('2/3')
    expect(nodeName('2/3/1')).toBe('gamma')
    expect(nodeCount('2/3/1')).toBe(1)
    expect(nodeCount('2/3')).toBe(1)
    // 另外两个环境的同路径节点不受影响（跨环境同路径是两条独立成员关系）
    await expand('2/1')
    await expand('2/2')
    expect(nodeCount('2/1/3')).toBe(1)
    expect(nodeCount('2/2/4')).toBe(1)
  })

  it('本地空 workspace 归并到权威默认工作区，而不是新建「未指定工作区」桶', async () => {
    api.sessions.tree.mockResolvedValue({ tree: singleEnvTree() })
    await mountSidebar()
    await goMode('工作区')
    expect(nodeCount(WS_PATH)).toBe(1)

    // 请求带的是本地 + 空 workspace（= 用环境默认目录），权威默认值是 /data/default
    newSessionCreated.sessionId = '260315_111111'
    newSessionCreated.firstUserMessage = '默认目录里新建'
    newSessionCreated.env = ''
    newSessionCreated.workspace = ''
    await drain(30)

    // 新节点挂在 default_workspace_key 的那条路径上，alpha 目录不受影响
    expect(nodeCount(WS_PATH)).toBe(1)
    const created = [...document.querySelectorAll('.category-row')]
      .map(r => r.getAttribute('data-category-path'))
      .filter(p => p && p.startsWith('2/') && p !== WS_PATH)
    expect(created.length, '应当新增一个目录节点').toBe(1)
    expect(nodeName(created[0])).toBe('default')
    expect(nodeCount(created[0])).toBe(1)
  })

  it('跨环境同路径隔离：只有环境匹配的目录节点成员变', async () => {
    api.sessions.tree.mockResolvedValue({ tree: twoEnvTree() })
    await mountSidebar()
    await goMode('工作区')
    // 环境容器需要展开才能看到下面的目录节点
    await expand('2/1')
    await expand('2/2')
    expect(nodeCount('2/1/3')).toBe(1)
    expect(nodeCount('2/2/4')).toBe(1)

    newSessionCreated.sessionId = '260315_121212'
    newSessionCreated.firstUserMessage = '远端同路径目录下新建'
    newSessionCreated.env = 'http://srv2:8080'
    newSessionCreated.workspace = '/data/alpha'
    await drain(30)

    expect(nodeCount('2/2/4'), '远端环境的同名目录应当 +1').toBe(2)
    expect(nodeCount('2/1/3'), '本地同名目录不能被算进去').toBe(1)
  })

  it('环境未知就不挂目录层：只挂月份，不猜环境', async () => {
    api.sessions.tree.mockResolvedValue({ tree: twoEnvTree() })
    await mountSidebar()
    await goMode('工作区')
    await expand('2/1')
    await expand('2/2')
    const before = [...document.querySelectorAll('.category-row')]
      .map(r => r.getAttribute('data-category-path'))

    // 创建事件没带环境，这一页也没读过这条会话的 meta（registry 里没有）
    newSessionCreated.sessionId = 'unknown_env_sid'
    newSessionCreated.firstUserMessage = '环境未知的一轮'
    await drain(30)

    const after = [...document.querySelectorAll('.category-row')]
      .map(r => r.getAttribute('data-category-path'))
    expect(after, '目录层不该多出节点').toEqual(before)
    // sid 不是 YYMMDD_HHmmss 格式 → 月份也不能猜，什么也不挂
    await goMode('月')
    expect(nodeCount(MONTH_PATH)).toBe(1)
  })

  it('老会话再开一轮：留在自己那个月份，不产生当前月份节点', async () => {
    api.sessions.tree.mockResolvedValue({ tree: singleEnvTree() })
    api.sessions.list.mockImplementation(async (page, size, category) => (
      category === MONTH_PATH
        ? { sessions: [{ session_id: 's1', title: '二月里的会话', created_at: '2026-02-10T10:00:00' }], has_more: false }
        : { sessions: [{ session_id: 's0', title: '整体列表原有会话' }], has_more: true }
    ))
    await mountSidebar()
    await goMode('月')
    expect(nodeCount(MONTH_PATH)).toBe(1)

    // 打开过这条会话（ChatPage 读过 meta）→ 环境/工作区是观察过的事实
    rememberSessionMeta('s1', { env: '', workspace: '/data/alpha', hasEnv: true, hasWorkspace: true })
    // 再开一轮：SSE streaming 事件到
    hub.push({ event: 'message', session_id: 's1', status: 'streaming' })
    await drain(30)

    // 仍在 202602（不会跳到当前月份），目录成员也没有重复计
    expect(nodeCount(MONTH_PATH)).toBe(1)
    expect([...document.querySelectorAll('.category-row')]
      .some(r => nodeName(r.getAttribute('data-category-path')) === '202603')).toBe(false)
    await goMode('工作区')
    expect(nodeCount(WS_PATH)).toBe(1)
  })

  it('派生会话：继承父会话归属挂进同一目录，月份是自己的创建月份', async () => {
    api.sessions.tree.mockResolvedValue({ tree: singleEnvTree() })
    await mountSidebar()
    await goMode('工作区')
    expect(nodeCount(WS_PATH)).toBe(1)

    rememberSessionMeta('s1', { env: '', workspace: '/data/alpha', hasEnv: true, hasWorkspace: true })
    sessionForked.sessionId = '260315_131313'
    sessionForked.parentSessionId = 's1'
    sessionForked.title = '派生自二月那条'
    sessionForked.env = ''
    sessionForked.workspace = '/data/alpha'
    await drain(30)

    expect(nodeCount(WS_PATH), '同一目录成员 +1').toBe(2)
    await goMode('月')
    expect(nodeCount(MONTH_PATH), '父会话不被搬走').toBe(1)
    const marchRow = [...document.querySelectorAll('.category-row')]
      .find(r => nodeName(r.getAttribute('data-category-path')) === '202603')
    expect(marchRow, '派生会话在自己的创建月份下').toBeTruthy()
  })

  it('竞态：晚到的旧列表快照不能抹掉本地刚挂载的行', async () => {
    api.sessions.tree.mockResolvedValue({ tree: singleEnvTree() })
    let release = null
    api.sessions.list.mockImplementation((page, size, category) => {
      if (category === WS_PATH) {
        return new Promise(resolve => {
          release = () => resolve({
            // 这份取数是本地挂载之前做的：里面没有 new1
            sessions: [{ session_id: 's1', title: '老会话' }], has_more: false,
          })
        })
      }
      return Promise.resolve({ sessions: [{ session_id: 's0', title: '整体列表' }], has_more: true })
    })
    await mountSidebar()
    await goMode('工作区')
    const row = document.querySelector(`.category-row[data-category-path="${WS_PATH}"]`)
    expect(row, '工作区目录节点未出现').toBeTruthy()
    row.click()                       // 发起一次目录列表请求（尚未返回）
    await drain(5)

    // 请求期间新建会话：本地挂载先把这一行插进当前目录列表
    newSessionCreated.sessionId = 'new1'
    newSessionCreated.firstUserMessage = '竞态里新建的会话'
    newSessionCreated.env = ''
    newSessionCreated.workspace = '/data/alpha'
    await drain(30)
    // 此刻列表在 loading（旧请求还没回），本地挂载的那一行必须在
    expect(visibleOrder()).toEqual(['new1'])

    // 旧快照此刻才回来：不能把 new1 抹掉，老行也照常补齐
    release()
    await drain(30)
    expect(visibleOrder()).toEqual(['new1', 's1'])
  })

  it('搜索时不污染搜索结果，recent 缓存也不被搜索条件阻断', async () => {
    api.sessions.tree.mockResolvedValue({ tree: singleEnvTree() })
    api.sessions.list.mockResolvedValue({
      sessions: [{ session_id: 's0', title: '整体列表原有会话' }], has_more: true,
    })
    api.sessions.search.mockImplementation(async () => ({
      sessions: [{ session_id: 'hit1', title: '命中关键词的旧会话' }], has_more: false,
    }))
    await mountSidebar()
    // 先把分类树取到（工作区模式下后来搜索，树上挂载照常进行）
    await goMode('工作区')
    await goMode('最近会话')

    // 打开搜索 → 输入关键词 → 回车
    const toggle = document.querySelector('.search-toggle-btn')
    expect(toggle, '搜索按钮未出现').toBeTruthy()
    toggle.click()
    await drain(10)
    const input = document.querySelector('.session-search-input')
    expect(input, '搜索输入框未出现').toBeTruthy()
    const setter = Object.getOwnPropertyDescriptor(
      Object.getPrototypeOf(input), 'value').set
    setter.call(input, '关键词')
    input.dispatchEvent(new Event('input', { bubbles: true }))
    input.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true }))
    await drain(30)
    expect(visibleOrder()).toEqual(['hit1'])

    newSessionCreated.sessionId = 'new1'
    newSessionCreated.firstUserMessage = '搜索期间新建的会话'
    newSessionCreated.env = ''
    newSessionCreated.workspace = '/data/alpha'
    await drain(30)
    // 搜索结果不被污染：这条不命中关键词就不该出现（命中与否由搜索本身决定）
    expect(visibleOrder()).toEqual(['hit1'])
    // 但树上的挂载照常进行（工作区目录成员 +1）
    await goMode('工作区')
    expect(nodeCount(WS_PATH)).toBe(2)

    // 切走再回最近视图：recent 缓存必须已经把它放到最前（搜索状态没有阻断缓存）
    await goMode('标签')
    await goMode('最近会话')
    expect(visibleOrder()).toEqual(['new1', 's0'])
  })
})

/**
 * 单环境**大 workspace**：数据里省略环境层，工作区节点（2/3）下面是主题分类副本
 * （2/3/1、2/3/2…），新会话落在「未分类」兜底叶子里。这一形态曾把挂载路径写成重复的
 * id 链（leafPath 多了一段根 id），于是「当前打开的列表」与「晚到的列表快照」两处都
 * 认不出这一行 —— 挂载上报的路径必须能沿树上的真实 id 链走回去。
 */
describe('单环境大 workspace（主题分类副本）：真实路径 / 当前视图 / 晚到快照', () => {
  const WS_NODE = '2/3'          // 工作区根(2) → big(/data/big)(3)
  const TOPIC = '2/3/1'          // big 下的主题副本「前端重构」
  const UNCATEGORIZED = '2/3/2'  // big 下的兜底叶子「未分类」

  /** 已有主题副本 + 已有「未分类」叶子的大 workspace（单环境：省略环境层）。 */
  function bigWorkspaceTree({ withUncategorized = true } = {}) {
    const copies = [
      { id: 1, name: '前端重构', type: 'category', session_count: 2, children: ['s1', 's2'], stats: {} },
    ]
    if (withUncategorized) {
      copies.push({ id: 2, name: '未分类', type: 'category', session_count: 0, children: [], stats: {} })
    }
    return [
      {
        id: 2, name: '🗂️ 工作区', type: 'workspace', session_count: 2,
        default_workspace_key: 'local||/data/default',
        children: [{
          id: 3, name: 'big', type: 'workspace', workspace: '/data/big',
          environment: 'local', environment_id: '', workspace_key: 'local||/data/big',
          session_count: 2, stats: {}, children: copies,
        }],
        stats: { workspace_count: 1, environment_count: 1 },
      },
      {
        id: 5, name: '📅 会话历史', type: 'history', session_count: 2,
        children: [
          { id: 1, name: '202602', type: 'month', session_count: 2, children: ['s1', 's2'], stats: {} },
        ],
        stats: { month_count: 1 },
      },
    ]
  }

  /** 展开工作区节点，点开「未分类」叶子：这才是这一形态下用户真正在看的列表。 */
  async function openUncategorizedLeaf() {
    await goMode('工作区')
    await expand(WS_NODE)
    const leaf = document.querySelector(`.category-row[data-category-path="${UNCATEGORIZED}"]`)
    expect(leaf, `叶子节点 ${UNCATEGORIZED} 未出现`).toBeTruthy()
    leaf.click()
    await drain(30)
  }

  it('新建：补进已有的「未分类」叶子，当前打开的列表当场出现这一行', async () => {
    api.sessions.tree.mockResolvedValue({ tree: bigWorkspaceTree() })
    api.sessions.list.mockImplementation(async (page, size, category) => (
      category === UNCATEGORIZED
        ? { sessions: [], has_more: false }
        : { sessions: [{ session_id: 's0', title: '整体列表原有会话' }], has_more: true }
    ))
    await mountSidebar()
    await openUncategorizedLeaf()
    expect(nodeCount(TOPIC)).toBe(2)
    expect(nodeCount(UNCATEGORIZED)).toBe(0)
    const listCalls = api.sessions.list.mock.calls.length
    const treeCalls = api.sessions.tree.mock.calls.length

    newSessionCreated.sessionId = 'new1'
    newSessionCreated.firstUserMessage = '大 workspace 里新建的一轮'
    newSessionCreated.env = ''
    newSessionCreated.workspace = '/data/big'
    await drain(30)

    // 挂在真实的兜底叶子（路径 2/3/2）上：叶子计数、目录计数都跟着变
    expect(nodeName(UNCATEGORIZED)).toBe('未分类')
    expect(nodeCount(UNCATEGORIZED)).toBe(1)
    expect(nodeCount(WS_NODE)).toBe(3)
    // 当前打开的就是那条叶子：挂载路径 == 选中路径 → 这一行立刻进列表头部
    expect(visibleOrder()).toEqual(['new1'])
    // 归属是这一页算的：不为此多要一次列表，也不多要一次整棵树
    expect(api.sessions.list.mock.calls.length, '不该为归属再请求列表').toBe(listCalls)
    expect(api.sessions.tree.mock.calls.length, '不该为归属再请求整棵树').toBe(treeCalls)
  })

  it('新建（没有「未分类」叶子时补一个）：节点路径就是同级 max+1，可点进去', async () => {
    api.sessions.tree.mockResolvedValue({ tree: bigWorkspaceTree({ withUncategorized: false }) })
    api.sessions.list.mockImplementation(async (page, size, category) => (
      category === TOPIC
        ? { sessions: [{ session_id: 's1', title: '前端重构里的一条' }], has_more: false }
        : category === UNCATEGORIZED
          ? { sessions: [{ session_id: 'new1', title: '没有兜底叶子时新建' }], has_more: false }
          : { sessions: [{ session_id: 's0', title: '整体列表原有会话' }], has_more: true }
    ))
    await mountSidebar()
    await goMode('工作区')
    await expand(WS_NODE)
    document.querySelector(`.category-row[data-category-path="${TOPIC}"]`).click()
    await drain(30)
    expect(nodeCount(TOPIC)).toBe(2)

    newSessionCreated.sessionId = 'new1'
    newSessionCreated.firstUserMessage = '没有兜底叶子时新建'
    newSessionCreated.env = ''
    newSessionCreated.workspace = '/data/big'
    await drain(30)

    // 兜底叶子被补出来，id = 同级 max+1 = 2 → 树上真实路径 2/3/2，点得开
    expect(nodeName(UNCATEGORIZED)).toBe('未分类')
    expect(nodeCount(UNCATEGORIZED)).toBe(1)
    // 点开这条叶子：路径就是它在这一页挂出来的那条（后端此刻也已把会话挂进同一叶子）
    document.querySelector(`.category-row[data-category-path="${UNCATEGORIZED}"]`).click()
    await drain(30)
    expect(visibleOrder()).toEqual(['new1'])
  })

  it('晚到的旧列表快照不能抹掉挂在兜底叶子里的行', async () => {
    api.sessions.tree.mockResolvedValue({ tree: bigWorkspaceTree() })
    let release = null
    api.sessions.list.mockImplementation((page, size, category) => {
      if (category === UNCATEGORIZED) {
        return new Promise(resolve => {
          // 这份取数发生在本地挂载之前：里面没有 new1
          release = () => resolve({ sessions: [{ session_id: 's9', title: '叶子里的旧会话' }], has_more: false })
        })
      }
      return Promise.resolve({ sessions: [{ session_id: 's0', title: '整体列表' }], has_more: true })
    })
    await mountSidebar()
    await openUncategorizedLeaf()
    await drain(5)

    newSessionCreated.sessionId = 'new1'
    newSessionCreated.firstUserMessage = '请求期间新建的会话'
    newSessionCreated.env = ''
    newSessionCreated.workspace = '/data/big'
    await drain(30)
    expect(visibleOrder()).toEqual(['new1'])          // loading 中，本地挂载的那一行在

    release()
    await drain(30)
    // 旧快照回来：不能把 localMounts 记着的那一行判成"不属于这里"抹掉
    expect(visibleOrder()).toEqual(['new1', 's9'])
    expect(nodeCount(UNCATEGORIZED)).toBe(1)
  })

  it('派生会话：继承归属挂进同一叶子，不为此刷新整棵树', async () => {
    api.sessions.tree.mockResolvedValue({ tree: bigWorkspaceTree() })
    api.sessions.list.mockImplementation(async (page, size, category) => (
      category === UNCATEGORIZED
        ? { sessions: [{ session_id: 's9', title: '叶子里的旧会话' }], has_more: false }
        : { sessions: [{ session_id: 's0', title: '整体列表原有会话' }], has_more: true }
    ))
    await mountSidebar()
    await openUncategorizedLeaf()
    expect(visibleOrder()).toEqual(['s9'])
    const treeCalls = api.sessions.tree.mock.calls.length

    rememberSessionMeta('s1', { env: '', workspace: '/data/big', hasEnv: true, hasWorkspace: true })
    sessionForked.sessionId = '260315_131313'
    sessionForked.parentSessionId = 's1'
    sessionForked.title = '派生自前端重构那条'
    sessionForked.env = ''
    sessionForked.workspace = '/data/big'
    sessionForked.createdAt = '2026-03-15T13:13:13'
    await drain(30)

    expect(nodeCount(WS_NODE)).toBe(3)
    expect(nodeCount(UNCATEGORIZED)).toBe(1)
    // 刷新整棵树会让服务端快照换掉本地那棵树，localMounts 里记的路径与实际节点不再对应，
    // 当前打开的叶子立刻看不见这条会话 —— 所以派生会话的归属只在本地算。
    expect(api.sessions.tree.mock.calls.length, '派生会话不该为归属刷新整棵树').toBe(treeCalls)
    expect(visibleOrder()).toEqual(['260315_131313', 's9'])
    await goMode('月')
    const marchRow = [...document.querySelectorAll('.category-row')]
      .find(r => nodeName(r.getAttribute('data-category-path')) === '202603')
    expect(marchRow, '派生会话挂在自己的创建月份下').toBeTruthy()
    expect(nodeCount(MONTH_PATH), '父会话不被搬走').toBe(2)
  })
})
