/**
 * 会话归属的本地即时挂载 —— 工作区目录 + 按创建月份的历史。
 *
 * 为什么要在前端算这一份：后端早已按同一套规则挂载（runtime/session_manager.py
 * ``_apply_session_facts``），但前端要等下一次 tree.json 刷新才看得见。而"新会话 /
 * 派生会话 / 老会话再跑一轮"这些事件里，当前页面本来就已经握着归属的全部输入：
 *   * 打开会话时读到的 meta（workspace、remote_env → session-env-registry）；
 *   * 这一轮请求参数（reqBody.workspace、reqBody.remote_env）；
 *   * 创建事件给的 session_id（YYMMDD_HHmmss，本身带创建时刻）与列表行里的 created_at；
 *   * 树上已有的节点事实（根 id、环境容器、目录节点、月份节点）。
 * 所以归属在本地算就够了，不该为了"这条会话属于哪个月/哪个目录"再请求一次后端。
 *
 * 规则与后端逐条对齐（改任何一条都要同步另一侧，两侧都有回归用例）：
 *   * 环境键 / workspace 规范化：``normalize_environment`` / ``_normalize_workspace``；
 *     复合身份键 ``environment||workspace`` —— **同一路径在两个环境下是两个节点**；
 *   * 空 workspace 的本地会话归并到"启动权威默认工作区"，前端读工作区根上的
 *     ``default_workspace_key``（后端补的权威字段），不自己猜默认目录；
 *   * 归属是**移动**语义：换目录/换环境先把 sid 从身份不符的目录节点摘掉，再挂到真源；
 *   * 大 workspace 目录里已经是分类副本时，只补进「未分类」兜底叶子 —— 主题归属是
 *     摘要模型的事，前端不猜分类；目录节点自身的成员与计数仍然一致；
 *   * 月份取 created_at（真源）的 YYYYMM；session_id 只在格式有效时备用；两者都没有
 *     就不挂载，**绝不按"现在"猜**（老会话不会被搬到当前月份）；
 *   * 节点 id 沿用后端增量规则（兄弟层 max(id)+1），前端新建的节点与后端重建的等价；
 *   * ``session_count`` = 子树里去重后的 sid 数（对齐 ``_fill_and_stats`` 的并集口径）。
 *
 * 纯函数、不依赖 Svelte：Sidebar 只负责把结果放进响应式的 categoryTree。
 */

export const LOCAL_ENVIRONMENT_KEY = 'local'
export const LOCAL_ENVIRONMENT_NAME = '本地'
export const WORKSPACE_KEY_SEP = '||'
export const UNKNOWN_WORKSPACE_NAME = '未指定工作区'
export const UNKNOWN_CATEGORY_NAME = '未分类'

const isObj = (v) => v && typeof v === 'object'

/** 与后端 ``normalize_environment`` 同规则：去协议头、去尾斜杠；空/local → 'local'。 */
export function normalizeEnvironment(value) {
  const raw = String(value ?? '').trim()
  if (!raw || raw.toLowerCase() === LOCAL_ENVIRONMENT_KEY) return LOCAL_ENVIRONMENT_KEY
  const stripped = raw.replace(/^[a-zA-Z][a-zA-Z0-9+.-]*:\/\//, '')
    .replace(/^\/+|\/+$/g, '')
  return stripped || LOCAL_ENVIRONMENT_KEY
}

/** 环境层显示名：本地 → "本地"，其余就是环境键本身（对齐 environment_display_name）。 */
export function environmentDisplayName(key) {
  const envKey = normalizeEnvironment(key)
  return envKey === LOCAL_ENVIRONMENT_KEY ? LOCAL_ENVIRONMENT_NAME : envKey
}

/**
 * 与后端 ``_normalize_workspace`` 同规则：去首尾空白、合并重复分隔符、去掉尾部分隔符；
 * **保留原始分隔符风格**（Windows 反斜杠原样保留），UNC 前导 ``//`` / ``\\`` 保留。
 */
export function normalizeWorkspace(value) {
  const text = String(value ?? '').trim()
  if (!text) return ''
  let ws
  if (text.startsWith('//') || text.startsWith('\\\\')) {
    const sep = text[0]
    ws = sep + sep + text.slice(2).replace(/[/\\]{2,}/g, sep)
  } else {
    ws = text.replace(/\/{2,}/g, '/').replace(/\\{2,}/g, '\\')
  }
  ws = ws.replace(/[/\\]+$/, '')
  if (!ws) return text[0]      // 根 '/' 或 '\' 本身
  return ws
}

/** ``(environment, workspace)`` → 复合身份键（两侧都以它为准）。 */
export function workspaceKey(environment, workspace) {
  return `${normalizeEnvironment(environment)}${WORKSPACE_KEY_SEP}${normalizeWorkspace(workspace)}`
}

/** 复合键 → ``{environment, workspace}``；按第一个分隔符切分（对齐后端 partition）。 */
export function parseWorkspaceKey(key) {
  const raw = String(key ?? '')
  const index = raw.indexOf(WORKSPACE_KEY_SEP)
  if (index < 0) return null
  const environment = normalizeEnvironment(raw.slice(0, index))
  const workspace = normalizeWorkspace(raw.slice(index + WORKSPACE_KEY_SEP.length))
  return { environment, workspace, key: `${environment}${WORKSPACE_KEY_SEP}${workspace}` }
}

/**
 * 归属身份解析（含默认 workspace 归并）：
 *   * 本地空 workspace → 后端 ``default_workspace_key``（权威值，没有就不归并）；
 *   * UI 默认工作区与后端权威默认值不同（软链接等）→ 按后端口径归并，避免同一个
 *     默认目录在前端多出第二个节点。
 */
export function resolveWorkspaceIdentity({
  environmentKnown = true,
  environment, workspace, defaultWorkspaceKey, frontendDefaultWorkspace,
} = {}) {
  let envKey = normalizeEnvironment(environment)
  let ws = normalizeWorkspace(workspace)
  const authoritative = parseWorkspaceKey(defaultWorkspaceKey)
  if (authoritative && ws && environmentKnown && frontendDefaultWorkspace
      && ws === normalizeWorkspace(frontendDefaultWorkspace)
      && ws !== authoritative.workspace) {
    return { ...authoritative, resolvedFrom: 'frontend-default-workspace' }
  }
  // 环境未知时不归并到本地默认目录：空 workspace 既可能是本地默认、也可能是远端会话
  // （远端空 workspace 不继承本地默认），猜一个会把成员混进别的聚合里。
  if (!ws && environmentKnown && envKey === LOCAL_ENVIRONMENT_KEY && authoritative) {
    return { ...authoritative, resolvedFrom: 'process-default' }
  }
  return {
    environment: envKey,
    workspace: ws,
    key: `${envKey}${WORKSPACE_KEY_SEP}${ws}`,
    resolvedFrom: ws ? 'meta' : 'unspecified',
  }
}

/**
 * 创建月份 YYYYMM：``created_at`` 是真源；``session_id``（YYMMDD_HHmmss[_n]）只在
 * 格式有效时备用；两者都拿不到就返回 ''，调用方不挂载 —— 不按当前时间猜。
 */
export function monthKey({ createdAt, sessionId } = {}) {
  const iso = /^\s*(\d{4})-(\d{2})/.exec(String(createdAt ?? ''))
  if (iso) return `${iso[1]}${iso[2]}`
  const sid = /^(\d{2})(\d{2})(\d{2})_\d{6}(?:_\d+)?$/.exec(String(sessionId ?? ''))
  if (!sid) return ''
  const month = Number(sid[2])
  const day = Number(sid[3])
  if (month < 1 || month > 12 || day < 1 || day > 31) return ''
  return `20${sid[1]}${sid[2]}`
}

/** 与后端 ``_workspace_display_name`` 同规则：取末段，同名冲突时向左多取一段。 */
export function workspaceDisplayName(ws, usedNames = new Set()) {
  const text = String(ws ?? '')
  const segs = text.split(/[/\\]+/).filter(Boolean)
  if (!segs.length) return UNKNOWN_WORKSPACE_NAME
  const sep = text.includes('\\') ? '\\' : '/'
  for (let take = 1; take <= segs.length; take += 1) {
    const candidate = segs.slice(-take).join(sep)
    if (take === segs.length || !usedNames.has(candidate)) {
      usedNames.add(candidate)
      return candidate
    }
  }
  return text
}

/**
 * 目录节点「所属环境」这一个事实：节点自己写的优先（v10 树里目录节点都带
 * ``environment`` / ``environment_id``）。旧树（v9）只有外层**环境容器**带
 * ``environment``、目录节点自己没写 —— 这时用容器补，但绝不把「缺字段」当成 local：
 * 同一 ``workspace`` 路径在两个环境下是两个节点，猜成本地会把远端会话塞进本地目录。
 *
 * ``environmentIdKnown`` = 前端能不能断定这个环境可不可路由：树里带
 * ``environment_id`` 字段（v10）就能断定（空串 = 已注销，必须报错）；两处都没这个字段
 * （旧树）就断定不了，交给后端 ``target.environment_exists`` 与推理入口的 400 去判。
 */
export function workspaceEnvironmentOf(node, container = null) {
  const own = isObj(node) ? String(node.environment ?? '') : ''
  const fromBox = isObj(container) ? String(container.environment ?? '') : ''
  const raw = own || fromBox
  if (!raw) return { environment: '', environmentId: '', environmentIdKnown: false }
  const known = (isObj(node) && 'environment_id' in node)
    || (isObj(container) && 'environment_id' in container)
  const id = String((isObj(node) ? node.environment_id : '')
    || (isObj(container) ? container.environment_id : '') || '')
  return { environment: normalizeEnvironment(raw), environmentId: id, environmentIdKnown: known }
}

/**
 * 工作区目录节点 → 聚合身份键（``规范化环境||规范化路径``）；无法确定身份时返回 null。
 *
 * 排除掉的正是用户要求不出现菜单的那两类：**工作区根**（没有 ``workspace`` 字段，
 * 它是分组容器）与**环境容器**（type=environment）。扁平形态（children 直接是 sid）
 * 和仍有主题分类副本的形态都返回同一个键 —— 菜单两项动作在两种形态下都可用，
 * 后端按同一 composite key 找成员（子树去重）。
 *
 * ``container`` 是外层环境容器（旧树里只有它带环境）；两个来源都给不出环境时返回 null，
 * 宁可不出现菜单也不猜环境。
 */
export function workspaceDirectoryKey(node, container = null) {
  if (!isObj(node) || (node.type || '') !== 'workspace') return null
  const raw = String(node.workspace_key || '')
  if (raw.includes(WORKSPACE_KEY_SEP)) return parseWorkspaceKey(raw)?.key || null
  if (!('workspace' in node)) return null       // 工作区根：只有 children/stats
  const env = workspaceEnvironmentOf(node, container)
  if (!env.environment) return null             // 环境这一个事实拿不到：不猜
  const ws = normalizeWorkspace(node.workspace ?? '')
  if (!ws && String(node.name || '').trim() !== UNKNOWN_WORKSPACE_NAME) {
    // 旧树里没有 workspace 字段也没有「未指定工作区」这个名字：不猜路径
    return null
  }
  return `${env.environment}${WORKSPACE_KEY_SEP}${ws}`
}

/** 子树里的全部会话 id（去重）；目录节点可能直挂 sid，也可能挂分类副本。 */
export function subtreeSessionIds(node) {
  const found = new Set()
  for (const kid of node?.children || []) {
    if (isObj(kid)) for (const sid of subtreeSessionIds(kid)) found.add(sid)
    else if (kid !== null && kid !== undefined) found.add(String(kid))
  }
  return found
}

/** ``session_count`` = 子树去重 sid 数（对齐后端 ``_fill_and_stats`` 的并集口径）。 */
function fillCounts(node) {
  const kids = node.children || []
  if (kids.some(isObj)) {
    const found = new Set()
    for (const kid of kids.filter(isObj)) for (const sid of fillCounts(kid)) found.add(sid)
    node.session_count = found.size
    return found
  }
  const ids = new Set(kids.filter(k => !isObj(k) && k !== null && k !== undefined).map(String))
  node.session_count = ids.size
  return ids
}

function nextSiblingId(nodes) {
  return (nodes || []).reduce((max, n) => Math.max(max, Number(n?.id) || 0), 0) + 1
}

function detachSidFromLeaf(node, sid) {
  const kids = node.children || []
  if (kids.some(isObj)) {
    return kids.filter(isObj).reduce((hit, kid) => detachSidFromLeaf(kid, sid) || hit, false)
  }
  if (!kids.some(k => String(k) === sid)) return false
  node.children = kids.filter(k => String(k) !== sid)
  return true
}

/** 与后端 ``_relocate_workspace_sid`` 同规则：把 sid 从身份不符的目录节点摘掉。 */
export function detachMismatchedWorkspaceSid(wsRoot, sid, identity) {
  const owns = (node, containerEnv) => {
    if (normalizeWorkspace(node.workspace || '') !== identity.workspace) return false
    const nodeEnv = String(node.environment || containerEnv || '')
    return !nodeEnv || nodeEnv === identity.environment
  }
  const containers = [
    wsRoot,
    ...(wsRoot.children || []).filter(c => isObj(c) && (c.type || '') === 'environment'),
  ]
  let changed = false
  for (const container of containers) {
    const envOf = container === wsRoot ? '' : normalizeEnvironment(container.environment)
    for (const node of (container.children || []).filter(
      c => isObj(c) && (c.type || '') === 'workspace' && 'workspace' in c)) {
      if (owns(node, envOf)) continue
      if (detachSidFromLeaf(node, sid)) changed = true
    }
  }
  return changed
}

function findWorkspaceNode(container, identity) {
  return (container.children || []).find((c) => {
    if (!isObj(c) || (c.type || '') !== 'workspace') return false
    if (identity.workspace) return normalizeWorkspace(c.workspace || '') === identity.workspace
    return String(c.name || '') === UNKNOWN_WORKSPACE_NAME
  })
}

/** 挂到目录节点：扁平形态直挂 sid；已有分类副本时只补「未分类」兜底叶子。 */
function attachSidToWorkspaceNode(node, sid) {
  const kids = (node.children = node.children || [])
  if (!kids.length || !kids.some(isObj)) {
    if (!kids.some(k => String(k) === sid)) kids.push(sid)
    return node
  }
  const categories = kids.filter(isObj)
  let leaf = categories.find(c => String(c.name || '') === UNKNOWN_CATEGORY_NAME)
  if (!leaf) {
    leaf = {
      id: nextSiblingId(categories), name: UNKNOWN_CATEGORY_NAME, type: 'category',
      session_count: 0, children: [], stats: {},
    }
    kids.push(leaf)
  }
  const leafKids = (leaf.children = leaf.children || [])
  if (!leafKids.some(k => String(k) === sid)) leafKids.push(sid)
  return leaf
}

/**
 * 把一条会话挂进「会话历史（按创建月份）」与「工作区目录」两棵树，原地修改。
 *
 * @param roots    categoryTree（森林根数组）
 * @param sid      会话 id
 * @param facts    ``{ environment, workspace, environmentId, month,
 *                   environmentKnown, workspaceKnown, defaultWorkspaceKey,
 *                   frontendDefaultWorkspace }``
 *                 ``*Known`` 表示这一项是**观察到的事实**（meta / 本轮请求参数），
 *                 不是"不知道"：不知道时只挂月份，不去新建/搬迁目录节点。
 * @returns ``{ changed, mounted }``；``mounted`` 是 ``[{kind, path, name}]``，
 *          ``path`` 与侧边栏 ``selectedCategory`` 同一套 id 路径，调用方据此把这一行
 *          补进已加载的列表/缓存视图。
 */
export function mountSessionInTree(roots, sid, facts = {}) {
  const id = String(sid ?? '')
  if (!id || !Array.isArray(roots)) return { changed: false, mounted: [] }
  const top = roots.filter(isObj)
  let changed = false
  const mounted = []

  // ---- 会话历史：YYYYMM 月份节点（时间倒序），新会话在最近活动 → 头部 ----
  const month = facts.month || ''
  const historyRoot = top.find(n => (n.type || '') === 'history')
  if (historyRoot && month) {
    const kids = (historyRoot.children = historyRoot.children || [])
    const months = kids.filter(isObj)
    let target = months.find(c => String(c.name ?? '') === month)
    let attached = false
    if (!target) {
      target = {
        id: nextSiblingId(months), name: month, type: 'month',
        session_count: 1, children: [id], stats: {},
      }
      const insertAt = kids.findIndex(c => isObj(c) && String(c.name ?? '') < month)
      if (insertAt >= 0) kids.splice(insertAt, 0, target)
      else kids.push(target)
      attached = true
    } else if (!(target.children || []).some(k => String(k) === id)) {
      ;(target.children = target.children || []).unshift(id)
      attached = true
    }
    // 别的月份里已经有 = 树上那份挂载过期了（换过真源、旧数据）：搬过来，不重复挂
    const elsewhere = months.some(c => c !== target && (c.children || []).some(k => String(k) === id))
    if (elsewhere) months.filter(c => c !== target).forEach(c => detachSidFromLeaf(c, id))
    if (attached || elsewhere) changed = true
    fillCounts(historyRoot)
    mounted.push({ kind: 'month', path: `${historyRoot.id}/${target.id}`, name: month })
  }

  // ---- 工作区目录：环境层（若存在）→ 目录节点 → 未分类兜底 ----
  const wsRoot = top.find(n => (n.type || '') === 'workspace')
  if (!wsRoot || !facts.workspaceKnown) return { changed, mounted }
  const envKnown = facts.environmentKnown === true
  const identity = resolveWorkspaceIdentity({
    environment: facts.environment,
    workspace: facts.workspace,
    environmentKnown: envKnown,
    defaultWorkspaceKey: wsRoot.default_workspace_key || facts.defaultWorkspaceKey,
    frontendDefaultWorkspace: facts.frontendDefaultWorkspace,
  })
  const kids = (wsRoot.children = wsRoot.children || [])
  const envContainers = kids.filter(c => isObj(c) && (c.type || '') === 'environment')

  // 移动语义只在两个事实都已知时做：只知其一就搬迁会把同路径的另一环境成员摘错。
  if (envKnown && detachMismatchedWorkspaceSid(wsRoot, id, identity)) changed = true

  let container = null
  let node = null
  if (!envKnown) {
    // 环境这一事实没拿到（老会话没打开过、registry 里也没有）：只按 workspace 在已有
    // 目录节点里找**唯一**匹配；有歧义（同路径挂在多个环境下）或找不到就不挂目录层 ——
    // 猜一个环境会把会话塞进别的环境的聚合里，月份层照常挂上就够了。
    if (!identity.workspace) return { changed, mounted }
    const candidates = []
    for (const box of (envContainers.length ? envContainers : [wsRoot])) {
      const hit = findWorkspaceNode(box, { environment: '', workspace: identity.workspace })
      if (hit) candidates.push([box, hit])
    }
    if (candidates.length !== 1) return { changed, mounted }
    ;[container, node] = candidates[0]
  } else {
    if (envContainers.length) {
      container = envContainers.find(
        c => normalizeEnvironment(c.environment) === identity.environment)
      if (!container) {
        // 新增环境层级：id 沿用兄弟层 max+1（后端增量同一规则）
        container = {
          id: nextSiblingId(envContainers),
          name: environmentDisplayName(identity.environment),
          type: 'environment',
          environment: identity.environment,
          environment_id: facts.environmentId || '',
          session_count: 0, children: [], stats: {},
        }
        kids.push(container)
        changed = true
      }
    } else {
      // 单环境形态（数据里省略环境层）：直接挂在工作区根下
      container = wsRoot
    }
    node = findWorkspaceNode(container, identity)
  }
  if (!node) {
    // 「未指定工作区」桶只在环境已知时新建：环境也不知道时干脆不挂（远端空 workspace
    // 与本地空 workspace 是两回事，猜一个桶会把成员混进别人的聚合里）
    if (!identity.workspace && !envKnown) return { changed, mounted }
    const siblings = (container.children || []).filter(isObj)
    const usedNames = new Set(siblings.map(c => String(c.name || '')))
    node = {
      id: nextSiblingId(siblings),
      name: identity.workspace
        ? workspaceDisplayName(identity.workspace, usedNames)
        : UNKNOWN_WORKSPACE_NAME,
      type: 'workspace',
      workspace: identity.workspace,
      environment: identity.environment,
      environment_id: facts.environmentId || '',
      workspace_key: identity.key,
      session_count: 0,
      children: [],
      stats: {},
    }
    container.children = container.children || []
    container.children.push(node)
    changed = true
  } else if (identity.workspace && !node.workspace_key) {
    // 旧树里的节点缺身份字段：补齐，前端这侧的副本与后端重建后保持一致
    node.workspace = identity.workspace
    node.workspace_key = identity.key
    node.environment = node.environment || identity.environment
    changed = true
  }

  const before = JSON.stringify(node.children || [])
  const leaf = attachSidToWorkspaceNode(node, id)
  if (JSON.stringify(node.children || []) !== before) changed = true
  fillCounts(wsRoot)
  // 路径必须与**树上真实的 id 链**一致：单环境形态（数据里省略环境层）目录节点
  // 直接挂在工作区根下，此时 container === wsRoot —— 少了这一分支就会把根 id 重复一次
  // （扁平形态写成 ``2/2``、大 workspace 的兜底叶子写成 ``3/3/1/3``），选中的目录/兜底
  // 叶子都对不上，那一行既进不了当前列表，晚到的列表快照也会把它当"不属于这里"抹掉。
  const prefix = container === wsRoot ? `${wsRoot.id}` : `${wsRoot.id}/${container.id}`
  mounted.push({
    kind: 'workspace',
    path: `${prefix}/${node.id}`,
    name: node.name,
    leafPath: leaf === node ? undefined : `${prefix}/${node.id}/${leaf.id}`,
  })
  return { changed, mounted }
}

/**
 * 列表路径归属判断：``listPath`` 是 ``nodePath`` 的自身或祖先时，该会话就属于这个
 * 列表（目录节点的会话列表取子树，祖先同样看得见）。
 */
export function listPathHoldsNode(listPath, nodePath) {
  const list = String(listPath || '').split('/').filter(Boolean)
  const node = String(nodePath || '').split('/').filter(Boolean)
  if (!list.length || !node.length || list.length > node.length) return false
  return list.every((seg, i) => seg === node[i])
}

/**
 * 把一行补进/挪到列表头部（后端 list_sessions 按 last_inference_at 降序）：
 * 已存在就搬到最前，不存在就插入 —— 不复制、不重复 key。
 */
export function moveRowToHead(rows, sid, patch = {}) {
  const id = String(sid ?? '')
  if (!id) return rows || []
  const list = rows || []
  const existing = list.find(row => row?.session_id === id)
  const rest = list.filter(row => row?.session_id !== id)
  return [{ ...(existing || {}), ...patch, session_id: id }, ...rest]
}

/**
 * 一份列表响应能不能覆盖这一行：本地在请求发出**之后**才插入/更新过这行时，晚到的
 * 旧快照不能把它抹掉（后端此时也确实还没有这条记录）。
 */
export function keepLocalRow(locallyMounted, sid, requestedAt) {
  // 登记形态有两种：只记时间戳（Map<sid, at>），或连同挂载路径一起记
  // （Map<sid, {at, paths}> —— 侧边栏要用 paths 判断这行属于哪个列表）。
  const hit = locallyMounted?.get?.(String(sid ?? ''))
  const at = typeof hit === 'number' ? hit : hit?.at
  return typeof at === 'number' && at >= Number(requestedAt || 0)
}
