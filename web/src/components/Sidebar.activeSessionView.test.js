// @vitest-environment jsdom
/**
 * 「按刷新后的效果显示」的侧边栏回归 —— 不刷页面也要看得见刚活跃的会话。
 *
 * 复现的两条（用户实测）：
 *   1. 标签节点下「发起新会话」：新会话在**当前标签列表**和**最近会话（整体列表）**里都看不见，
 *      刷页面才出现。前者是后端已经把来源标签挂进 index.json / tree.json，前端却不知道；
 *      后者是整体列表的缓存视图被原样还原，新会话根本没进去。
 *   2. 老会话在标签列表里发起新一轮：它在整体列表里按最后活跃时间排在很后面（首页根本没有），
 *      刷新后它必然排最顶端 —— 但不刷新时哪儿都没有这一行。
 *   3. 派生会话同理（刷新后就在最前）。
 *
 * 关键前提：整体列表的 mock **故意不返回**这些会话，等价于线上「这一页里没有它」。
 * 实现若只改当前可见行、没改缓存视图（或反过来），下面的断言就会失败。
 */
import { describe, it, expect, beforeAll, afterAll, afterEach, vi } from 'vitest'
import { mount, unmount, flushSync } from 'svelte'
import Sidebar from './Sidebar.svelte'
import * as api from '$lib/api.js'
import { newSessionCreated, sessionForked } from '$lib/session-state.svelte.js'

const LABEL_PATH = '2/3'
const hub = vi.hoisted(() => ({ push: null }))

vi.mock('$lib/api.js', async () => {
  const actual = await vi.importActual('$lib/api.js')
  return {
    ...actual,
    // SSE 订阅改成可注入的假 hub：测试可以直接推后端帧
    subscribeSessionEvents: vi.fn((cb) => {
      hub.push = cb
      return () => { hub.push = null }
    }),
    sessions: {
      ...actual.sessions,
      list: vi.fn(async () => ({ sessions: [], has_more: false })),
      tree: vi.fn(async () => ({ tree: [] })),
    },
  }
})

const TREE = [
  {
    id: 1, name: '主题', type: 'category', session_count: 2, children: [
      { id: 1, name: '分类A', type: 'category', session_count: 2, children: ['s1', 's2'] },
    ],
  },
  {
    id: 2, name: '标签', type: 'labels', session_count: 1, children: [
      { id: 3, name: '冒烟', type: 'label', session_count: 1, children: ['s1'], stats: {} },
    ],
  },
]

/** 标签下只有 s1；整体列表只返回「最近那一页」，s1 / 新会话都不在其中 */
function listShowsOldSessionMissing() {
  api.sessions.tree.mockResolvedValue({ tree: TREE })
  api.sessions.list.mockImplementation(async (page, size, category) => (
    category === LABEL_PATH
      ? { sessions: [{ session_id: 's1', title: '标签里的老会话' }], has_more: false }
      : { sessions: [{ session_id: 's0', title: '整体列表原有的会话' }], has_more: true }
  ))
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

async function drain(rounds = 12) {
  for (let i = 0; i < rounds; i++) await Promise.resolve()
  await flushSync()
}

async function mountSidebar() {
  host = document.createElement('div')
  document.body.appendChild(host)
  instance = mount(Sidebar, { target: host })
  await drain(20)
}

function modeBtn(keyword) {
  return [...document.querySelectorAll('.session-panel-heading .mode-btn')]
    .find(b => (b.getAttribute('aria-label') || '').includes(keyword))
}

/** 进入标签模式并选中「冒烟」叶子节点 */
async function selectLabelNode() {
  const btn = modeBtn('标签')
  expect(btn, '未找到标签模式按钮').toBeTruthy()
  btn.click()
  await drain(20)
  const leaf = document.querySelector(`.category-row[data-category-path="${LABEL_PATH}"]`)
  expect(leaf, '标签节点未出现').toBeTruthy()
  leaf.click()
  await drain(20)
}

async function backToRecent() {
  const btn = modeBtn('最近')
  expect(btn, '未找到最近会话模式按钮').toBeTruthy()
  btn.click()
  await drain(20)
}

/** 列表里可见会话的顺序 */
function visibleOrder() {
  return [...document.querySelectorAll('.session-list .session-row')]
    .map(r => r.getAttribute('data-session-id'))
}
function rowTitle(sid) {
  // 标题直接渲染在 .session-item 里（getSessionDisplay().display），没有单独的标题节点
  return document.querySelector(`.session-list .session-row[data-session-id="${sid}"] .session-item`)?.textContent || ''
}
function rowClass(sid) {
  return document.querySelector(`.session-list .session-row[data-session-id="${sid}"] .session-item`)?.className || ''
}
function emit(frame) {
  expect(hub.push, 'SSE 订阅未建立').toBeTruthy()
  hub.push(frame)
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
  newSessionCreated.sessionId = null
  newSessionCreated.firstUserMessage = null
  newSessionCreated.title = null
  newSessionCreated.labels = null
  sessionForked.sessionId = null
  sessionForked.parentSessionId = null
  sessionForked.title = null
  api.sessions.list.mockReset()
  api.sessions.list.mockImplementation(async () => ({ sessions: [], has_more: false }))
  api.sessions.tree.mockReset()
  api.sessions.tree.mockResolvedValue({ tree: [] })
})

afterAll(() => {
  vi.unstubAllGlobals()
})

describe('刚活跃的会话立刻按刷新后的样子出现', () => {
  it('标签节点下发起新会话：当前标签列表立刻有这一行，切回最近会话也在最前', async () => {
    listShowsOldSessionMissing()
    await mountSidebar()
    await selectLabelNode()
    expect(visibleOrder()).toEqual(['s1'])

    // ChatPage 发起成功（后端已把来源标签「冒烟」写进 index.json 并挂到标签根下）
    newSessionCreated.sessionId = 'new1'
    newSessionCreated.firstUserMessage = '按标签发起的一轮'
    newSessionCreated.labels = ['冒烟']
    await drain(20)

    // 当前正在看的标签列表：新会话在最前，原有行还在
    expect(visibleOrder()).toEqual(['new1', 's1'])
    expect(rowTitle('new1')).toContain('按标签发起的一轮')

    // 切到「最近会话」：走的是缓存视图，也必须已经带上这一行且排在最前
    await backToRecent()
    expect(visibleOrder()).toEqual(['new1', 's0'])
  })

  it('老会话不在整体列表已加载的那一页里，开始新一轮后切回来排在最顶端', async () => {
    listShowsOldSessionMissing()
    await mountSidebar()
    await selectLabelNode()
    expect(visibleOrder()).toEqual(['s1'])

    // 新一轮开始：这一行原本不在整体列表那一页里，也要按刷新后的位置出现在最前
    emit({ event: 'message', session_id: 's1', status: 'streaming' })
    await drain(20)

    await backToRecent()
    expect(visibleOrder()).toEqual(['s1', 's0'])
    expect(rowClass('s1')).toContain('status-streaming')
  })

  it('派生会话带着继承的标签：当前标签列表立刻有这一行，切回最近会话也在最前', async () => {
    listShowsOldSessionMissing()
    await mountSidebar()
    await selectLabelNode()

    // 后端 fork 建档时把父会话的标签继承进 index.json 并挂到标签根，响应回带
    sessionForked.sessionId = 'fork1'
    sessionForked.parentSessionId = 's1'
    sessionForked.title = '派生出来的会话'
    sessionForked.labels = ['冒烟']
    await drain(20)

    expect(visibleOrder()).toEqual(['fork1', 's1'])
    expect(rowTitle('fork1')).toContain('派生出来的会话')

    await backToRecent()
    expect(visibleOrder()).toEqual(['fork1', 's0'])
  })

  it('继承来的标签与当前选中的标签无关时，不混进当前标签列表', async () => {
    listShowsOldSessionMissing()
    await mountSidebar()
    await selectLabelNode()

    sessionForked.sessionId = 'fork2'
    sessionForked.parentSessionId = 's1'
    sessionForked.title = '另一个标签下的派生'
    sessionForked.labels = ['论文']
    await drain(20)

    expect(document.querySelector('.session-list .session-row[data-session-id="fork2"]')).toBeNull()

    await backToRecent()
    expect(visibleOrder()).toEqual(['fork2', 's0'])
  })

  it('父会话没有标签（或旧服务没回带 labels）时，派生会话不进标签列表', async () => {
    listShowsOldSessionMissing()
    await mountSidebar()
    await selectLabelNode()

    sessionForked.sessionId = 'fork3'
    sessionForked.parentSessionId = 's1'
    sessionForked.title = '无父标签的派生'
    await drain(20)

    expect(document.querySelector('.session-list .session-row[data-session-id="fork3"]')).toBeNull()

    await backToRecent()
    expect(visibleOrder()).toEqual(['fork3', 's0'])
  })
})
