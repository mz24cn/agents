/**
 * Per-session execution-environment registry (frontend cache).
 *
 * A chat session that is bound to a child environment runs its tools -- and
 * its interactive terminal -- in that environment.  The page-wide
 * `remoteExecution` binding describes the **current** session only, which is
 * not enough: terminals render for **every** session the user opened one on
 * (the sidebar offers "open terminal" on any row), so a background session's
 * terminal would otherwise be opened as a local channel and spawn a
 * parent-side PTY for a session whose tools actually run in some child.
 *
 * This registry is the per-session answer to "which environment, which
 * workspace".  It is filled from session meta on restore, from the environment
 * selector when the user switches, and from the cheap
 * `GET /v1/sessions/{id}/meta` when a terminal is opened for a session this
 * page load never visited.  It is a cache of server-side truth, so losing it
 * only costs a re-fetch.
 *
 * Terminals need only the env **id**: the tab's single terminal socket routes
 * by `env_id` (web/src/lib/terminals-mux.js), so no child URL or credential
 * travels with it.
 */

/** sid -> env id / sid -> workspace. Plain objects keep Svelte's tracking cheap. */
export const sessionEnvRegistry = $state({ envs: {}, workspaces: {}, metas: {} })

/**
 * 前端界面里的默认工作区（ChatPage 从 ``AGENTS_WORKSPACE`` 读到的那条路径）。
 *
 * 侧边栏本地挂载时要判断「界面默认目录」和「后端启动权威默认目录」是不是同一个：
 * 软链接等情况下两者写法不同，若不归并，同一个默认目录会在前端多出一个节点。
 * 权威值仍然取工作区根上的 ``default_workspace_key``，这里只是用来识别写法差异。
 */
export const frontendDefaultWorkspace = $state({ path: '' })

export function rememberFrontendDefaultWorkspace(path) {
  const next = String(path || '')
  if (frontendDefaultWorkspace.path !== next) frontendDefaultWorkspace.path = next
}

/**
 * 记住**观察过**的归属事实（环境 + 工作区）。
 *
 * 为什么 envs/workspaces 不够：那两个把空值当作"清除"，于是"本地会话（remote_env 为空）"
 * 和"这一页根本没读过它的 meta"在 envs 里长得一样；"工作区就是环境默认目录（空）"和
 * "不知道工作区"也一样。侧边栏要在本地算会话归属（工作区目录 + 创建月份挂载），
 * 猜环境会把会话挂到另一个环境的同名路径节点上（跨环境隔离是硬约束），所以这里
 * 单独记录"观察过"这件事：hasEnv / hasWorkspace 为真才允许按该维度挂载。
 */
export function rememberSessionMeta(sessionId, { env, workspace, hasEnv, hasWorkspace } = {}) {
  if (!sessionId) return
  const prev = sessionEnvRegistry.metas[sessionId] || {}
  const next = { ...sessionEnvRegistry.metas }
  next[sessionId] = {
    env: env !== undefined ? String(env || '') : (prev.env || ''),
    workspace: workspace !== undefined ? String(workspace || '') : (prev.workspace || ''),
    hasEnv: hasEnv !== undefined ? Boolean(hasEnv) : (prev.hasEnv ?? env !== undefined),
    hasWorkspace: hasWorkspace !== undefined ? Boolean(hasWorkspace) : (prev.hasWorkspace ?? workspace !== undefined),
  }
  sessionEnvRegistry.metas = next
}

/** 观察过的归属事实；没观察过 → null（调用方不猜）。 */
export function sessionMetaFacts(sessionId) {
  if (!sessionId) return null
  const entry = sessionEnvRegistry.metas[sessionId]
  return entry ? { env: entry.env || '', workspace: entry.workspace || '',
                   hasEnv: entry.hasEnv === true, hasWorkspace: entry.hasWorkspace === true } : null
}

/** Remember (or clear, with ''/null) the environment a session runs in. */
export function rememberSessionEnv(sessionId, envId) {
  if (!sessionId) return
  const next = { ...sessionEnvRegistry.envs }
  if (envId) next[sessionId] = envId
  else delete next[sessionId]
  sessionEnvRegistry.envs = next
}

/** Remember (or clear) the workspace a session's terminal should start in. */
export function rememberSessionWorkspace(sessionId, workspace) {
  if (!sessionId) return
  const next = { ...sessionEnvRegistry.workspaces }
  if (workspace) next[sessionId] = workspace
  else delete next[sessionId]
  sessionEnvRegistry.workspaces = next
}

/** Drop a session (deleted, or its bindings are no longer known). */
export function forgetSession(sessionId) {
  if (!sessionId) return
  rememberSessionEnv(sessionId, '')
  rememberSessionWorkspace(sessionId, '')
  if (sessionEnvRegistry.metas[sessionId]) {
    const next = { ...sessionEnvRegistry.metas }
    delete next[sessionId]
    sessionEnvRegistry.metas = next
  }
}

/** Last-known environment of a session ('' = local / unknown). */
export function sessionEnvId(sessionId) {
  return (sessionId && sessionEnvRegistry.envs[sessionId]) || ''
}

/** Last-known workspace of a session ('' = let the environment decide). */
export function sessionWorkspace(sessionId) {
  return (sessionId && sessionEnvRegistry.workspaces[sessionId]) || ''
}

/**
 * The environment a session's terminal channel belongs to.
 *
 * The **current** session follows the environment selector: during restore the
 * selector is set synchronously while the env record resolves asynchronously,
 * and the registry would briefly answer "local" for a session that is about to
 * run remotely.  Every other session uses its remembered binding, which is why
 * switching away must not drag a background terminal back to the parent.
 *
 * @param sessionId       session the terminal belongs to
 * @param currentSessionId session currently displayed ('' / null = none)
 * @param selectedEnvId   environment selector value for the current session
 * @returns env id ('' = local)
 */
export function resolveTerminalEnvId(sessionId, currentSessionId, selectedEnvId = '') {
  if (!sessionId) return ''
  if (sessionId === currentSessionId) return selectedEnvId || ''
  return sessionEnvRegistry.envs[sessionId] || ''
}
