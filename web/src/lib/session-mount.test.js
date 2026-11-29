/**
 * session-mount 行为回归：前端即时挂载的归属口径必须与后端 ``_apply_session_facts``
 * 完全一致 —— 两棵树、跨环境隔离、默认 workspace 归并、月份真源优先、扁平 vs 分类副本、
 * 以及"不为归属再请求后端"这条硬约束（整段逻辑零 fetch）。
 */
import { describe, it, expect, vi } from 'vitest'
import {
  detachMismatchedWorkspaceSid,
  environmentDisplayName,
  listPathHoldsNode,
  keepLocalRow,
  monthKey,
  mountSessionInTree,
  moveRowToHead,
  normalizeEnvironment,
  normalizeWorkspace,
  parseWorkspaceKey,
  resolveWorkspaceIdentity,
  subtreeSessionIds,
  workspaceDirectoryKey,
  workspaceDisplayName,
  workspaceEnvironmentOf,
  workspaceKey,
} from './session-mount.js'

/** 一棵贴近真实结构的小树：history（含一个月份）+ workspace（含环境层与目录节点）。 */
const makeTree = () => ([
  { id: 1, name: '近期会话', type: 'recent', session_count: 2, children: ['old_a', 'old_b'], stats: {} },
  {
    id: 2, name: '会话历史', type: 'history', session_count: 3, stats: {}, children: [
      { id: 1, name: '202608', type: 'month', session_count: 3, children: ['old_a', 'old_b', 'old_c'], stats: {} },
    ],
  },
  {
    id: 3, name: '工作区目录', type: 'workspace', session_count: 3, stats: { workspace_count: 2, environment_count: 2 },
    default_workspace_key: 'local||/srv/chat_data',
    children: [
      {
        id: 1, name: '本地', type: 'environment', environment: 'local', environment_id: '',
        session_count: 2, stats: {}, children: [
          {
            id: 1, name: 'alpha', type: 'workspace', workspace: '/data/alpha',
            environment: 'local', environment_id: '', workspace_key: 'local||/data/alpha',
            session_count: 1, children: ['old_a'], stats: {},
          },
          {
            id: 2, name: 'chat_data', type: 'workspace', workspace: '/srv/chat_data',
            environment: 'local', environment_id: '', workspace_key: 'local||/srv/chat_data',
            session_count: 1, children: ['old_b'], stats: {},
          },
        ],
      },
      {
        id: 2, name: 'srv2:8080', type: 'environment', environment: 'srv2:8080', environment_id: 'https://srv2:8080',
        session_count: 1, stats: {}, children: [
          {
            id: 1, name: 'alpha', type: 'workspace', workspace: '/data/alpha',
            environment: 'srv2:8080', environment_id: 'https://srv2:8080',
            workspace_key: 'srv2:8080||/data/alpha',
            session_count: 1, children: ['old_c'], stats: {},
          },
        ],
      },
    ],
  },
])

const byId = (roots, type) => roots.find(n => n.type === type)
const envNode = (roots, env) => byId(roots, 'workspace').children.find(
  c => c.type === 'environment' && c.environment === env)
const wsNode = (roots, env, ws) => envNode(roots, env)?.children.find(
  c => c.type === 'workspace' && c.workspace === ws)
const monthNodes = (roots) => byId(roots, 'history').children

describe('规范化与身份键（与后端同规则）', () => {
  it('环境键去协议头、空/local 归一，显示名为「本地」', () => {
    expect(normalizeEnvironment('')).toBe('local')
    expect(normalizeEnvironment('LOCAL')).toBe('local')
    expect(normalizeEnvironment('https://srv2:8080/')).toBe('srv2:8080')
    expect(normalizeEnvironment('http://srv2:8080')).toBe('srv2:8080')
    expect(environmentDisplayName('local')).toBe('本地')
    expect(environmentDisplayName('https://srv2:8080')).toBe('srv2:8080')
  })

  it('workspace 保留分隔符风格、合并重复分隔符、去尾部分隔符', () => {
    expect(normalizeWorkspace('  /data/alpha/  ')).toBe('/data/alpha')
    expect(normalizeWorkspace('/data//alpha')).toBe('/data/alpha')
    expect(normalizeWorkspace('C:\\proj\\demo\\')).toBe('C:\\proj\\demo')
    expect(normalizeWorkspace('C:/proj//demo')).toBe('C:/proj/demo')
    expect(normalizeWorkspace('//nas/share')).toBe('//nas/share')
    expect(normalizeWorkspace('')).toBe('')
  })

  it('复合身份键跨环境隔离，键可解析回 (env, ws)', () => {
    expect(workspaceKey('https://srv2:8080', '/data/alpha'))
      .toBe('srv2:8080||/data/alpha')
    expect(workspaceKey('', '/data/alpha')).toBe('local||/data/alpha')
    expect(parseWorkspaceKey('srv2:8080||/data/alpha')).toEqual({
      environment: 'srv2:8080', workspace: '/data/alpha', key: 'srv2:8080||/data/alpha',
    })
    expect(parseWorkspaceKey('没有分隔符')).toBeNull()
  })

  it('显示名取末段、同名时向左多取一段（对齐 _workspace_display_name）', () => {
    expect(workspaceDisplayName('/data/alpha', new Set())).toBe('alpha')
    expect(workspaceDisplayName('/data/alpha', new Set(['alpha']))).toBe('data/alpha')
    expect(workspaceDisplayName('C:\\proj\\demo', new Set(['demo']))).toBe('proj\\demo')
    expect(workspaceDisplayName('', new Set())).toBe('未指定工作区')
  })
})

describe('创建月份：真源优先，sid 仅格式有效时备用，未知不猜', () => {
  it('created_at 优先于 session_id 的时间戳', () => {
    expect(monthKey({ createdAt: '2025-01-09T02:00:00', sessionId: '260801_101010' })).toBe('202501')
  })
  it('没有 created_at 时按 session_id 前缀（YYMMDD_HHmmss[_n]）', () => {
    expect(monthKey({ sessionId: '250315_101010' })).toBe('202503')
    expect(monthKey({ sessionId: '250315_101010_1' })).toBe('202503')
  })
  it('sid 前缀不是合法日期 / 不是时间格式 → 空串（绝不按当前时间猜）', () => {
    expect(monthKey({ sessionId: 'abc' })).toBe('')
    expect(monthKey({ sessionId: '251332_101010' })).toBe('')     // 月/日越界
    expect(monthKey({ createdAt: '不是时间', sessionId: '随手起的名字' })).toBe('')
    expect(monthKey({})).toBe('')
  })
})

describe('默认 workspace 归并（前后端一致）', () => {
  it('本地空 workspace → 后端 default_workspace_key；远端空 workspace 不继承本地默认', () => {
    expect(resolveWorkspaceIdentity({ environment: '', workspace: '', defaultWorkspaceKey: 'local||/srv/chat_data' }))
      .toEqual({ environment: 'local', workspace: '/srv/chat_data', key: 'local||/srv/chat_data', resolvedFrom: 'process-default' })
    const remote = resolveWorkspaceIdentity({ environment: 'https://srv2:8080', workspace: '', defaultWorkspaceKey: 'local||/srv/chat_data' })
    expect(remote.key).toBe('srv2:8080||')
    expect(remote.resolvedFrom).toBe('unspecified')
  })
  it('UI 默认工作区与后端权威默认值不同（软链接）时按后端归并', () => {
    const got = resolveWorkspaceIdentity({
      environment: '', workspace: '/cc/agents',
      defaultWorkspaceKey: 'local||/srv/chat_data', frontendDefaultWorkspace: '/cc/agents',
    })
    expect(got.key).toBe('local||/srv/chat_data')
    expect(got.resolvedFrom).toBe('frontend-default-workspace')
  })
  it('没有权威默认键时不自作主张归并（保持 unspecified，交由调用方不挂目录层）', () => {
    const got = resolveWorkspaceIdentity({ environment: '', workspace: '' })
    expect(got.key).toBe('local||')
    expect(got.resolvedFrom).toBe('unspecified')
  })
})

describe('即时挂载：会话历史（按创建月份）', () => {
  it('新月份沿用兄弟层 max(id)+1，并按名字倒序插在合适位置', () => {
    const roots = makeTree()
    const got = mountSessionInTree(roots, '260901_101010', {
      environment: '', workspace: '/data/alpha', environmentKnown: true, workspaceKnown: true,
      month: monthKey({ createdAt: '2026-09-01T10:10:10' }),
    })
    expect(got.changed).toBe(true)
    const months = monthNodes(roots)
    expect(months.map(m => m.name)).toEqual(['202609', '202608'])
    expect(months[0].id).toBe(2)
    expect(months[0].children).toEqual(['260901_101010'])
    expect(byId(roots, 'history').session_count).toBe(4)
    expect(got.mounted.find(m => m.kind === 'month').path).toBe('2/2')
  })

  it('更老的月份插在已有月份之前（不是简单 push 到尾部）', () => {
    const roots = makeTree()
    byId(roots, 'history').children.push({
      id: 2, name: '202605', type: 'month', session_count: 1, children: ['old_d'], stats: {},
    })
    mountSessionInTree(roots, '260701_101010', {
      environment: '', workspace: '/data/alpha', environmentKnown: true, workspaceKnown: true,
      month: '202607',
    })
    expect(monthNodes(roots).map(m => m.name)).toEqual(['202608', '202607', '202605'])
  })

  it('已打开的老会话再跑一轮：仍挂回它自己的创建月份，不迁到当前月份', () => {
    const roots = makeTree()
    const got = mountSessionInTree(roots, 'old_c', {
      environment: 'https://srv2:8080', workspace: '/data/alpha',
      environmentKnown: true, workspaceKnown: true, month: '202608',
    })
    // 月份层里已有 → 幂等，不重复挂
    expect(monthNodes(roots).find(m => m.name === '202608').children.filter(s => s === 'old_c')).toHaveLength(1)
    // 目录层是同一身份 → 也不重复挂
    expect(wsNode(roots, 'srv2:8080', '/data/alpha').children.filter(s => s === 'old_c')).toHaveLength(1)
    expect(got.changed).toBe(false)
  })

  it('月份未知（sid 非时间格式且无 created_at）→ 不挂月份，也不按当前时间猜', () => {
    const roots = makeTree()
    const got = mountSessionInTree(roots, 'weird-id', {
      environment: '', workspace: '/data/alpha', environmentKnown: true, workspaceKnown: true, month: '',
    })
    expect(monthNodes(roots)).toHaveLength(1)
    expect(got.mounted.filter(m => m.kind === 'month')).toHaveLength(0)
    expect(got.mounted.some(m => m.kind === 'workspace')).toBe(true)
  })

  it('树上月份挂载过期（真源换月）→ 从旧月份搬到真源月份，不重复挂', () => {
    const roots = makeTree()
    mountSessionInTree(roots, 'old_a', {
      environment: '', workspace: '/data/alpha', environmentKnown: true, workspaceKnown: true, month: '202609',
    })
    expect(monthNodes(roots).find(m => m.name === '202609').children).toContain('old_a')
    expect(monthNodes(roots).find(m => m.name === '202608').children).not.toContain('old_a')
  })
})

describe('即时挂载：工作区目录', () => {
  it('已有目录节点：挂进扁平 children，并返回 selectedCategory 同规则的路径', () => {
    const roots = makeTree()
    const got = mountSessionInTree(roots, '260901_101010', {
      environment: '', workspace: '/data/alpha', environmentKnown: true, workspaceKnown: true, month: '202609',
    })
    expect(wsNode(roots, 'local', '/data/alpha').children).toEqual(['old_a', '260901_101010'])
    expect(got.mounted.find(m => m.kind === 'workspace')).toEqual({
      kind: 'workspace', path: '3/1/1', name: 'alpha', leafPath: undefined,
    })
  })

  it('同路径跨环境隔离：本地新会话不会进 srv2 的同名目录，反之亦然', () => {
    const roots = makeTree()
    mountSessionInTree(roots, 'local_new', {
      environment: '', workspace: '/data/alpha', environmentKnown: true, workspaceKnown: true, month: '202609',
    })
    mountSessionInTree(roots, 'remote_new', {
      environment: 'https://srv2:8080', workspace: '/data/alpha', environmentKnown: true, workspaceKnown: true, month: '202609',
    })
    expect(wsNode(roots, 'local', '/data/alpha').children).toContain('local_new')
    expect(wsNode(roots, 'local', '/data/alpha').children).not.toContain('remote_new')
    expect(wsNode(roots, 'srv2:8080', '/data/alpha').children).toContain('remote_new')
    expect(wsNode(roots, 'srv2:8080', '/data/alpha').children).not.toContain('local_new')
  })

  it('新环境：新建环境容器并带上可路由 environment_id，目录节点带复合身份字段', () => {
    const roots = makeTree()
    mountSessionInTree(roots, 'srv3_new', {
      environment: 'http://srv3:9000', workspace: '/data/beta', environmentId: 'http://srv3:9000',
      environmentKnown: true, workspaceKnown: true, month: '202609',
    })
    const env = envNode(roots, 'srv3:9000')
    expect(env).toBeTruthy()
    expect(env.id).toBe(3)                       // 兄弟层 max+1，与后端增量一致
    expect(env.name).toBe('srv3:9000')
    expect(env.environment_id).toBe('http://srv3:9000')
    const node = wsNode(roots, 'srv3:9000', '/data/beta')
    expect(node.workspace_key).toBe('srv3:9000||/data/beta')
    expect(node.environment_id).toBe('http://srv3:9000')
    expect(node.children).toEqual(['srv3_new'])
    expect(byId(roots, 'workspace').session_count).toBe(4)
  })

  it('新 workspace（已有环境下）：新节点 max(id)+1，名字冲突时向左多取一段', () => {
    const roots = makeTree()
    mountSessionInTree(roots, 'beta_local', {
      environment: '', workspace: '/other/alpha', environmentKnown: true, workspaceKnown: true, month: '202609',
    })
    const node = wsNode(roots, 'local', '/other/alpha')
    expect(node.id).toBe(3)
    expect(node.name).toBe('other/alpha')        // 与已有 alpha 同名 → 向左多取一段
    expect(node.children).toEqual(['beta_local'])
  })

  it('本地空 workspace 归并到后端权威默认目录，不新建「未指定工作区」桶', () => {
    const roots = makeTree()
    mountSessionInTree(roots, 'default_ws', {
      environment: '', workspace: '', environmentKnown: true, workspaceKnown: true, month: '202609',
    })
    expect(wsNode(roots, 'local', '/srv/chat_data').children).toContain('default_ws')
    expect(envNode(roots, 'local').children.some(c => c.name === '未指定工作区')).toBe(false)
  })

  it('UI 默认工作区与后端权威值不同（软链接）时仍归到同一个目录节点', () => {
    const roots = makeTree()
    mountSessionInTree(roots, 'softlink_ws', {
      environment: '', workspace: '/cc/agents', environmentKnown: true, workspaceKnown: true,
      month: '202609', frontendDefaultWorkspace: '/cc/agents',
    })
    expect(wsNode(roots, 'local', '/srv/chat_data').children).toContain('softlink_ws')
    expect(envNode(roots, 'local').children.some(c => c.workspace === '/cc/agents')).toBe(false)
  })

  it('归属是移动语义：换目录时先从旧目录摘掉（对齐 _relocate_workspace_sid）', () => {
    const roots = makeTree()
    const got = mountSessionInTree(roots, 'old_a', {
      environment: '', workspace: '/data/beta', environmentKnown: true, workspaceKnown: true, month: '202608',
    })
    expect(wsNode(roots, 'local', '/data/alpha').children).not.toContain('old_a')
    expect(wsNode(roots, 'local', '/data/beta').children).toContain('old_a')
    expect(got.changed).toBe(true)
    // 只知其一（workspace 已知、环境未知）时不搬迁，避免把另一环境的同路径成员摘错
    const roots2 = makeTree()
    const partial = mountSessionInTree(roots2, 'old_c', {
      environment: '', workspace: '/data/alpha', environmentKnown: false, workspaceKnown: true, month: '202608',
    })
    expect(wsNode(roots2, 'srv2:8080', '/data/alpha').children).toContain('old_c')
    expect(partial.changed).toBe(false)
  })

  it('大 workspace 已有主题分类副本：只补进「未分类」兜底叶子，不猜主题分类', () => {
    const roots = ([
      {
        id: 3, name: '工作区目录', type: 'workspace', session_count: 4, stats: {},
        children: [{
          id: 1, name: '本地', type: 'environment', environment: 'local', environment_id: '',
          session_count: 4, children: [{
            id: 1, name: 'big', type: 'workspace', workspace: '/data/big',
            environment: 'local', environment_id: '', workspace_key: 'local||/data/big',
            session_count: 4, stats: {}, children: [
              { id: 1, name: '前端重构', type: 'category', session_count: 2, children: ['s1', 's2'], stats: {} },
              { id: 2, name: '线上事故', type: 'category', session_count: 2, children: ['s3', 's4'], stats: {} },
            ],
          }],
        }],
      },
    ])
    const got = mountSessionInTree(roots, 's5', {
      environment: '', workspace: '/data/big', environmentKnown: true, workspaceKnown: true, month: '202609',
    })
    const ws = roots[0].children[0].children[0]
    expect(ws.children.map(c => c.name)).toEqual(['前端重构', '线上事故', '未分类'])
    expect(ws.children[2].id).toBe(3)
    expect(ws.children[2].children).toEqual(['s5'])
    expect(ws.session_count).toBe(5)
    // 已选中的目录路径仍然看得见（列表取子树），并额外给出兜底叶子路径
    expect(got.mounted.find(m => m.kind === 'workspace')).toEqual({
      kind: 'workspace', path: '3/1/1', name: 'big', leafPath: '3/1/1/3',
    })
  })

  it('已有分类副本里的「未分类」叶子复用，不重复建', () => {
    const roots = ([{
      id: 3, name: '工作区目录', type: 'workspace', session_count: 1, stats: {}, children: [{
        id: 1, name: '本地', type: 'environment', environment: 'local', environment_id: '', session_count: 1, children: [{
          id: 1, name: 'big', type: 'workspace', workspace: '/data/big', environment: 'local',
          environment_id: '', workspace_key: 'local||/data/big', session_count: 1, stats: {}, children: [
            { id: 1, name: '前端重构', type: 'category', session_count: 1, children: ['s1'], stats: {} },
            { id: 2, name: '未分类', type: 'category', session_count: 0, children: [], stats: {} },
          ],
        }],
      }],
    }])
    mountSessionInTree(roots, 's5', {
      environment: '', workspace: '/data/big', environmentKnown: true, workspaceKnown: true, month: '202609',
    })
    mountSessionInTree(roots, 's6', {
      environment: '', workspace: '/data/big', environmentKnown: true, workspaceKnown: true, month: '202609',
    })
    const ws = roots[0].children[0].children[0]
    expect(ws.children.map(c => c.name)).toEqual(['前端重构', '未分类'])
    expect(ws.children[1].children).toEqual(['s5', 's6'])
    expect(ws.session_count).toBe(3)
  })

  it('单环境形态（省略环境层）：直接挂在工作区根下', () => {
    const roots = ([{
      id: 3, name: '工作区目录', type: 'workspace', session_count: 1, stats: {}, children: [{
        id: 1, name: 'alpha', type: 'workspace', workspace: '/data/alpha', environment: 'local',
        environment_id: '', workspace_key: 'local||/data/alpha', session_count: 1, children: ['old_a'], stats: {},
      }],
    }])
    mountSessionInTree(roots, 'new_a', {
      environment: '', workspace: '/data/alpha', environmentKnown: true, workspaceKnown: true, month: '202609',
    })
    const node = roots[0].children[0]
    expect(node.children).toEqual(['old_a', 'new_a'])
    expect(roots[0].session_count).toBe(2)
  })

  // ── 挂载上报的路径必须是**树上真实的 id 链** ────────────────────────────────
  // Sidebar 用这两个字符串做三件事：记进 localMounts（晚到的列表快照靠它保住这一行）、
  // 判断是否等于当前选中的目录（决定要不要自动切走）、以及"当前打开的目录里找不到这条
  // 会话时，退到兜底叶子"。任何一段多写/少写一个 id，三处都失效。
  const resolve = (roots, path) => {
    const parts = String(path || '').split('/')
    let node = roots.find(n => String(n.id) === parts[0])
    for (const part of parts.slice(1)) {
      node = (node?.children || []).find(c => String(c.id) === part)
      if (!node) return null
    }
    return node || null
  }

  it('路径可解析回真节点（多层环境形态）：path 是目录、leafPath 是兜底叶子', () => {
    const roots = ([{
      id: 3, name: '工作区目录', type: 'workspace', session_count: 4, stats: {},
      children: [{
        id: 1, name: '本地', type: 'environment', environment: 'local', environment_id: '',
        session_count: 4, children: [{
          id: 1, name: 'big', type: 'workspace', workspace: '/data/big',
          environment: 'local', environment_id: '', workspace_key: 'local||/data/big',
          session_count: 4, stats: {}, children: [
            { id: 1, name: '前端重构', type: 'category', session_count: 2, children: ['s1', 's2'], stats: {} },
            { id: 2, name: '线上事故', type: 'category', session_count: 2, children: ['s3', 's4'], stats: {} },
          ],
        }],
      }],
    }])
    const got = mountSessionInTree(roots, 's5', {
      environment: '', workspace: '/data/big', environmentKnown: true, workspaceKnown: true, month: '202609',
    })
    const m = got.mounted.find(x => x.kind === 'workspace')
    expect(resolve(roots, m.path)?.name).toBe('big')
    expect(resolve(roots, m.leafPath)?.name).toBe('未分类')
    expect(resolve(roots, m.leafPath)?.children).toEqual(['s5'])
  })

  it('单环境大 workspace（分类副本直接挂工作区节点下）：路径不能重复根 id', () => {
    // 数据里只有一个环境时后端**省略环境层**：wsRoot 的孩子就是工作区节点，工作区节点
    // 的孩子就是主题分类副本。这一形态下 leafPath 曾是 ``3/3/1/3``（根 id 写了两遍），
    // 解析不到任何节点 —— 新会话既进不了当前打开的目录/叶子，晚到的快照也会把它抹掉。
    const roots = ([{
      id: 3, name: '工作区目录', type: 'workspace', session_count: 4, stats: {}, children: [{
        id: 1, name: 'big', type: 'workspace', workspace: '/data/big', environment: 'local',
        environment_id: '', workspace_key: 'local||/data/big', session_count: 4, stats: {}, children: [
          { id: 1, name: '前端重构', type: 'category', session_count: 2, children: ['s1', 's2'], stats: {} },
          { id: 2, name: '线上事故', type: 'category', session_count: 2, children: ['s3', 's4'], stats: {} },
        ],
      }],
    }])
    const got = mountSessionInTree(roots, 's5', {
      environment: '', workspace: '/data/big', environmentKnown: true, workspaceKnown: true, month: '202609',
    })
    const m = got.mounted.find(x => x.kind === 'workspace')
    expect(m.path).toBe('3/1')
    expect(m.leafPath).toBe('3/1/3')
    expect(resolve(roots, m.path)?.name).toBe('big')
    expect(resolve(roots, m.leafPath)?.name).toBe('未分类')
    expect(resolve(roots, m.leafPath)?.children).toEqual(['s5'])
    // 当前打开的是这个工作区节点本身：兜底叶子的路径在它之下，所以这一行落在当前视图里
    expect(listPathHoldsNode(m.path, m.path)).toBe(true)
    expect(listPathHoldsNode('3/1', m.leafPath)).toBe(true)
    expect(listPathHoldsNode('3', m.leafPath)).toBe(true)
    expect(listPathHoldsNode('3/2', m.leafPath)).toBe(false)   // 别的工作区目录看不见
  })

  it('单环境小 workspace（扁平）：path 即工作区节点、无兜底叶子', () => {
    const roots = ([{
      id: 2, name: '工作区目录', type: 'workspace', session_count: 1, stats: {}, children: [{
        id: 1, name: 'alpha', type: 'workspace', workspace: '/data/alpha', environment: 'local',
        environment_id: '', workspace_key: 'local||/data/alpha', session_count: 1, children: ['old_a'], stats: {},
      }],
    }])
    const got = mountSessionInTree(roots, 'new_a', {
      environment: '', workspace: '/data/alpha', environmentKnown: true, workspaceKnown: true, month: '202609',
    })
    const m = got.mounted.find(x => x.kind === 'workspace')
    expect(m.path).toBe('2/1')
    expect(m.leafPath).toBeUndefined()
    expect(resolve(roots, m.path)?.children).toEqual(['old_a', 'new_a'])
  })

  it('事实不足（环境/工作区都不知道）→ 只挂月份，不建目录节点、不猜桶', () => {
    const roots = makeTree()
    const got = mountSessionInTree(roots, 'no_facts', {
      environmentKnown: false, workspaceKnown: true, environment: '', workspace: '',
      defaultWorkspaceKey: '', month: '202609',
    })
    expect(got.mounted.filter(m => m.kind === 'workspace')).toHaveLength(0)
    expect(monthNodes(roots).find(m => m.name === '202609').children).toContain('no_facts')
    expect(byId(roots, 'workspace').children.some(c => c.name === '未指定工作区')).toBe(false)
  })

  it('detachMismatchedWorkspaceSid 只摘身份不符的节点，身份相符的不动', () => {
    const roots = makeTree()
    const changed = detachMismatchedWorkspaceSid(byId(roots, 'workspace'), 'old_c', {
      environment: 'local', workspace: '/data/alpha',
    })
    expect(changed).toBe(true)
    expect(wsNode(roots, 'srv2:8080', '/data/alpha').children).not.toContain('old_c')
    expect(wsNode(roots, 'local', '/data/alpha').children).toContain('old_a')   // 别人的成员不受影响
  })

  it('挂载幂等：重复挂同一条不改变树、不重复计数', () => {
    const roots = makeTree()
    const facts = {
      environment: '', workspace: '/data/alpha', environmentKnown: true, workspaceKnown: true, month: '202609',
    }
    const first = mountSessionInTree(roots, 'dup', facts)
    const second = mountSessionInTree(roots, 'dup', facts)
    expect(first.changed).toBe(true)
    expect(second.changed).toBe(false)
    expect(wsNode(roots, 'local', '/data/alpha').children.filter(s => s === 'dup')).toHaveLength(1)
    expect(byId(roots, 'workspace').session_count).toBe(4)
    expect(byId(roots, 'history').session_count).toBe(4)
  })

  it('整段归属计算不碰网络（不为归属额外请求后端）', async () => {
    const fetchSpy = vi.fn()
    const realFetch = globalThis.fetch
    globalThis.fetch = fetchSpy
    try {
      const roots = makeTree()
      mountSessionInTree(roots, '260901_101010', {
        environment: 'https://srv2:8080', workspace: '/data/new', environmentId: 'https://srv2:8080',
        environmentKnown: true, workspaceKnown: true, month: '202609',
      })
      expect(fetchSpy).not.toHaveBeenCalled()
    } finally {
      globalThis.fetch = realFetch
    }
  })
})

describe('列表视图一致性（当前行 + 已加载缓存）', () => {
  it('listPathHoldsNode：目录节点的列表取子树，祖先同样可见', () => {
    expect(listPathHoldsNode('3', '3/1/1')).toBe(true)
    expect(listPathHoldsNode('3/1', '3/1/2')).toBe(true)
    expect(listPathHoldsNode('3/1/1', '3/1/1/3')).toBe(true)
    expect(listPathHoldsNode('3/1/1', '3/1/1')).toBe(true)
    expect(listPathHoldsNode('3/1/2', '3/1/1')).toBe(false)
    expect(listPathHoldsNode('2/1', '3/1/1')).toBe(false)
    expect(listPathHoldsNode('', '3/1/1')).toBe(false)
  })

  it('subtreeSessionIds：扁平与分类副本两种形态都能取到成员', () => {
    const flat = { children: ['a', 'b'] }
    const nested = { children: [{ children: ['a'] }, { children: ['c', 'c'] }] }
    expect([...subtreeSessionIds(flat)]).toEqual(['a', 'b'])
    expect([...subtreeSessionIds(nested)]).toEqual(['a', 'c'])
  })

  it('moveRowToHead：新会话/老会话再跑一轮都置顶且不重复 key', () => {
    const rows = [{ session_id: 'a', title: 'A' }, { session_id: 'b', title: 'B' }]
    const added = moveRowToHead(rows, 'c', { title: 'C', is_streaming: 1 })
    expect(added.map(r => r.session_id)).toEqual(['c', 'a', 'b'])
    expect(added[0].is_streaming).toBe(1)
    const moved = moveRowToHead(added, 'b', { is_streaming: 1 })
    expect(moved.map(r => r.session_id)).toEqual(['b', 'c', 'a'])
    expect(moved[0].title).toBe('B')            // 保留原行字段，只补已知增量
    expect(moveRowToHead(null, 'x')).toEqual([{ session_id: 'x' }])
    expect(moveRowToHead(rows, '').length).toBe(2)
  })

  it('竞态：晚到的旧列表快照不能覆盖本地刚挂载的行', () => {
    const locallyMounted = new Map([['new_sid', 100]])
    expect(keepLocalRow(locallyMounted, 'new_sid', 50)).toBe(true)    // 请求发在挂载之前
    expect(keepLocalRow(locallyMounted, 'new_sid', 150)).toBe(false)  // 请求发在挂载之后 → 后端已含
    expect(keepLocalRow(locallyMounted, 'other', 50)).toBe(false)
    expect(keepLocalRow(new Map(), 'new_sid', 50)).toBe(false)
    // 侧边栏登记的是 {at, paths}（paths 用来判断这行属于哪个列表）—— 同样要认
    const withPaths = new Map([['new_sid', { at: 100, paths: ['2/3'] }]])
    expect(keepLocalRow(withPaths, 'new_sid', 50)).toBe(true)
    expect(keepLocalRow(withPaths, 'new_sid', 150)).toBe(false)
  })
})
describe('目录节点身份键（菜单只对「一个具体目录」出现）', () => {
  const v10 = {
    type: 'workspace', workspace: '/data/alpha', environment: 'local',
    environment_id: '', workspace_key: 'local||/data/alpha',
  }
  it('v10 节点自带复合键时直接用；环境容器与工作区根都不是目录', () => {
    expect(workspaceDirectoryKey(v10)).toBe('local||/data/alpha')
    expect(workspaceDirectoryKey({ type: 'environment', environment: 'srv2:8080' })).toBeNull()
    expect(workspaceDirectoryKey({ type: 'workspace', children: [] })).toBeNull()
  })

  it('旧树（v9）：环境取外层环境容器，绝不把缺字段当成 local', () => {
    const container = { type: 'environment', environment: '192.168.2.5:7989' }
    const legacy = { type: 'workspace', workspace: 'D:\\Sources\\hospital_helper' }
    // 反斜杠原样保留（与后端 _normalize_workspace 一致），环境用容器的那个
    expect(workspaceDirectoryKey(legacy, container)).toBe('192.168.2.5:7989||D:\\Sources\\hospital_helper')
    // 没有容器、节点自己也没写环境 → 不猜 local，直接不给身份（宁可不出现菜单）
    expect(workspaceDirectoryKey(legacy)).toBeNull()
  })

  it('环境事实：v10 空 environment_id 能断定失效；旧树两处都缺字段时断定不了', () => {
    expect(workspaceEnvironmentOf({ type: 'workspace', workspace: '/x', environment: 'srv:1', environment_id: '' }))
      .toEqual({ environment: 'srv:1', environmentId: '', environmentIdKnown: true })
    expect(workspaceEnvironmentOf({ type: 'workspace', workspace: '/x' },
      { type: 'environment', environment: 'http://srv:1' }))
      .toEqual({ environment: 'srv:1', environmentId: '', environmentIdKnown: false })
    expect(workspaceEnvironmentOf({ type: 'workspace', workspace: '/x' }).environment).toBe('')
  })
})
