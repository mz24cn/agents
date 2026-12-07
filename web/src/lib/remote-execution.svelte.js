/**
 * 远程执行（remote execution）— 会话级执行环境绑定。
 *
 * A chat session bound to a remote environment runs ALL of its tools in the
 * child environment while inference (parent model + conversation history)
 * stays in the parent.  This module owns:
 *
 *  - the active binding (which session + which child env), set by ChatPage
 *    on session restore / env switch,
 *  - child request helpers (workspace files, file journals, tools).  HTTP
 *    always goes through the parent's same-origin bridge
 *    (/v1/env-proxy/{env_id}/...): the browser never needs a route to the
 *    child, carries no child credential, and the parent picks the transport
 *    (reverse WS tunnel or direct HTTP).  The interactive terminal does not
 *    use the bridge path at all: it rides the tab's ONE
 *    ``WS /v1/terminals/ws`` socket like any other terminal, and the frame's
 *    ``env_id`` routes it to this environment (runtime/terminal_env_bridge.py)
 *    — one connection per tab however many environments are open.
 *  - URL helpers derived from the registered setup URL.
 *
 * Revoke stays on the PARENT (it coordinates child journal restore first);
 * session deletion also stays on the parent (fire-and-forget child cleanup).
 */

import { apiFetch, remoteEnv } from './api.js'

/** Active binding for the current chat session.
 *  sessionId: string | null — the session this binding applies to
 *  env: { id, url, base, host, title, prefix, transport } | null
 *    base     — same-origin bridge prefix (…/v1/env-proxy/{env_id}) for HTTP
 *    prefix   — the same prefix as a path (kept for display/debug)
 *    id       — environment id, carried into the terminal mux as env_id
 */
export const remoteExecution = $state({ sessionId: null, env: null })

/**
 * Parse a registered setup URL into base + token.
 *
 * The registered URL is the canonical ``scheme://netloc[/prefix]/v1/setup``
 * form and may carry ``?token=...`` (the only auth channel for URL-typed
 * resources and WebSocket handshakes).
 *
 * @returns {{ base: string, token: string, host: string }}
 *   base — scheme://netloc plus any path prefix before /v1 (no trailing /v1)
 *   token — query token or ''
 *   host — netloc for WebSocket URL construction
 */
export function parseSetupUrl(url) {
  const u = new URL(url)
  let base = `${u.protocol}//${u.host}`
  // Keep any path prefix before the /v1 segment (sub-path deployments).
  const segs = u.pathname.split('/').filter(Boolean)
  const v1Idx = segs.indexOf('v1')
  if (v1Idx > 0) {
    base += '/' + segs.slice(0, v1Idx).join('/')
  } else if (v1Idx === -1) {
    // No /v1 segment (not a setup URL) — keep the whole path.
    base += u.pathname
  }
  const token = u.searchParams.get('token') || ''
  return { base, token, host: u.host }
}

let _envListCache = null
let _envListCacheAt = 0

/** Fetch the parent's registered remote env list (short TTL cache). */
export async function fetchRemoteEnvList(force = false) {
  const now = Date.now()
  if (!force && _envListCache && now - _envListCacheAt < 10_000) {
    return _envListCache
  }
  const data = await remoteEnv.list()
  _envListCache = data.envs || []
  _envListCacheAt = now
  return _envListCache
}

/** Invalidate the list cache (after add/remove/push-update). */
export function invalidateRemoteEnvCache() {
  _envListCache = null
  _envListCacheAt = 0
}

/**
 * Resolve an env id (scheme://netloc) to a registered record.
 * @returns {Promise<object|null>}
 */
export async function resolveRemoteEnv(envId) {
  if (!envId) return null
  const list = await fetchRemoteEnvList()
  return list.find(e => e.id === envId) ?? null
}

/**
 * Bind a session to a remote execution environment (or unbind with ''/null).
 *
 * @param {string|null} sessionId session id the binding applies to
 * @param {string} envId registered env id ('' = local)
 * @returns {Promise<object|null>} the env record or null when local/unknown
 */
export async function bindSessionToRemoteEnv(sessionId, envId) {
  if (!envId) {
    remoteExecution.sessionId = null
    remoteExecution.env = null
    return null
  }
  let record = null
  try {
    record = await resolveRemoteEnv(envId)
  } catch {
    record = null
  }
  if (!record) {
    remoteExecution.sessionId = null
    remoteExecution.env = null
    return null
  }
  remoteExecution.sessionId = sessionId ?? null
  // Every remote environment is reached through the parent's same-origin
  // bridge /v1/env-proxy/{env_id}/... — the browser must NOT talk to the child
  // directly: a direct child may be firewalled so that only the parent can
  // reach it (that is the whole point of the tunnel variant), and going
  // through the parent also means cookies work, there is no CORS, and the
  // child token never appears in a browser URL (the parent injects it from
  // the registered record).  Transport is chosen on the parent: a tunnel env
  // is dialed over its reverse WS tunnel, a direct env with plain HTTP.
  const prefix = `/v1/env-proxy/${encodeURIComponent(record.id)}`
  const bridgeBase = `${location.protocol}//${location.host}${prefix}`
  const isTunnel = record.id.startsWith('tunnel:') || record.transport === 'ws-tunnel'
  // url/host describe the parent↔child hop only (a tunnel env has no such URL
  // to speak of); the browser itself always talks to the parent.
  const childHost = isTunnel ? location.host : parseSetupUrl(record.url).host
  remoteExecution.env = {
    id: record.id,
    url: isTunnel ? '' : record.url,
    base: bridgeBase,
    host: childHost,
    title: record.app_title || record.title || '',
    prefix,
    transport: isTunnel ? 'ws-tunnel' : (record.transport || 'http'),
  }
  return remoteExecution.env
}

export function clearRemoteBinding() {
  remoteExecution.sessionId = null
  remoteExecution.env = null
}

/** True when the given session (or the bound one when omitted) is remote. */
export function isRemoteSession(sessionId = null) {
  if (!remoteExecution.env) return false
  if (sessionId === null || sessionId === undefined) return true
  return remoteExecution.sessionId === sessionId
}

/**
 * Resolve the remote env a panel targets, following the active binding.
 *
 * Unlike the terminal (always session-scoped, only reachable from a session),
 * the workspace file manager can be opened *before* the first message creates
 * a session.  In that state ``handleRemoteEnvChange`` binds the selected env
 * with ``sessionId = null``, so comparing ``remoteExecution.sessionId ===
 * sessionId`` (both null) already matches and the panel follows the
 * execution-environment selector instead of silently falling back to local.
 *
 * @param {string|null} sessionId currently displayed session (null = none yet)
 * @param {boolean} [localMode] force local (e.g. "open session log dir")
 * @returns {object|null} env record to target, or null for the local env
 */
export function resolvePanelRemoteEnv(sessionId = null, localMode = false) {
  if (localMode || !remoteExecution.env) return null
  return remoteExecution.sessionId === (sessionId ?? null)
    ? remoteExecution.env
    : null
}

/**
 * Build a same-origin bridge URL for a child /v1/ path.
 *
 * The URL points at the parent (/v1/env-proxy/{env_id}/...); the parent
 * forwards it to the child and streams the answer back.  Suitable for fetch()
 * and for media src attributes (img/audio/video/document previews): same
 * origin, so cookies ride along, there is no CORS, and the child's token never
 * enters a browser-visible URL.
 */
export function buildRemoteUrl(path, { query = {} } = {}) {
  const env = remoteExecution.env
  if (!env) throw new Error('No remote environment bound')
  const u = new URL(env.base + path)
  for (const [k, v] of Object.entries(query)) {
    if (v !== undefined && v !== null) u.searchParams.set(k, String(v))
  }
  return u.toString()
}

function throwRemoteError(res, data) {
  const msg = data?.message
    || data?.error
    || (Array.isArray(data?.errors) ? data.errors.join('\n') : null)
    || `Remote request failed: ${res.status}`
  const err = new Error(msg)
  err.status = res.status
  err.data = data
  err.code = data?.error
  throw err
}

/**
 * fetch() the bound child environment with JSON in/out.
 *
 * @param {string} method HTTP method
 * @param {string} path   absolute /v1/ path (query included as needed)
 * @param {object|null} body JSON body (omitted for GET/DELETE)
 * @returns {Promise<any>} parsed JSON
 */
export async function remoteRequest(method, path, body = null) {
  // 这里刻意不套 apiFetch：buildRemoteUrl 给出的是绝对地址（母端 /v1/env-proxy/{id}/…
  // 再由母端转发到子端），apiFetch 的「401 → 弹母端登录框 → 重试」只对本站相对路径
  // 成立；桥请求的 401/502 说的是子端或转发链路，拿母端登录框去解会指错方向。
  // JSON 解析失败、非 2xx 的报错形状也由 throwRemoteError 单独定义（保留 status/code）。
  // 同源桥请求：母端自身的会话凭据（cookie）就是认证，子端 token 由母端在
  // 转发时注入，浏览器不需要携带任何子端凭据。
  const url = buildRemoteUrl(path)
  const headers = { 'Content-Type': 'application/json' }
  const opts = { method, headers }
  if (body !== null && body !== undefined) opts.body = JSON.stringify(body)
  const res = await fetch(url, opts)
  const data = await res.json().catch(() => null)
  if (!res.ok) throwRemoteError(res, data)
  // 2xx 但非 JSON（如误命中静态页面 / 空响应）：给出可读错误，
  // 而不是让调用方读到 null 后在属性访问上抛 TypeError。
  if (data === null) {
    const err = new Error(`Remote returned non-JSON response: ${res.status}`)
    err.status = res.status
    throw err
  }
  return data
}

/**
 * Child workspace API — mirrors the parent `workspace` object from api.js.
 * All paths are identical on the child; only the host + token differ.
 */
export const remoteWorkspace = {
  list: (path, page = 1, pageSize = 50, restrict = true, { sort = 'name', nameFilter = '' } = {}) => {
    const params = new URLSearchParams({
      path, page: String(page), page_size: String(pageSize),
      restrict: restrict ? '1' : '0', sort,
    })
    if (nameFilter) params.set('name_filter', nameFilter)
    return remoteRequest('GET', `/v1/workspace/list?${params.toString()}`)
  },
  // Mirror of api.js `workspace`: there is no `/v1/workspace/tree` route on the
  // backend (local or env-proxy), so the tree is only ever walked via children.
  children: (path) => remoteRequest('GET', `/v1/workspace/children?path=${encodeURIComponent(path)}`),
  search: (path, query, nameFilter = '') => {
    const params = new URLSearchParams({ path, query })
    if (nameFilter) params.set('name_filter', nameFilter)
    return remoteRequest('GET', `/v1/workspace/search?${params.toString()}`)
  },
  content: (path, restrict = true) => buildRemoteUrl(
    `/v1/workspace/content?path=${encodeURIComponent(path)}&restrict=${restrict ? 1 : 0}`),
  download: (path, restrict = true) => buildRemoteUrl(
    `/v1/workspace/download?path=${encodeURIComponent(path)}&restrict=${restrict ? 1 : 0}`),
  thumbnail: (path, restrict = true) => buildRemoteUrl(
    `/v1/workspace/thumbnail?path=${encodeURIComponent(path)}&restrict=${restrict ? 1 : 0}`),
  pasteDir: () => remoteRequest('GET', '/v1/workspace/paste-dir'),
  rename: (path, newName) => remoteRequest('POST', '/v1/workspace/rename', { path, new_name: newName }),
  mkdir: (parentPath, name) => remoteRequest('POST', '/v1/workspace/mkdir', { parent_path: parentPath, name }),
  duplicate: (path) => remoteRequest('POST', '/v1/workspace/duplicate', { path }),
  delete: (path) => remoteRequest('DELETE', '/v1/workspace/delete', { path }),
  move: (paths, destDir, overwrite = false) => remoteRequest('POST', '/v1/workspace/move', { paths, dest_dir: destDir, overwrite }),
  copy: (paths, destDir, overwrite = false) => remoteRequest('POST', '/v1/workspace/copy', { paths, dest_dir: destDir, overwrite }),
  uploadInit: (data) => remoteRequest('POST', '/v1/workspace/upload/init', data),
  uploadChunk: (uploadId, chunk, blob, onProgress) => {
    // XHR for progress reporting (mirrors parent uploadChunkWithProgress).
    //
    // The return shape MUST match the parent workspace.uploadChunk
    // (`{ promise, abort }`): callers await `request.promise` for the chunk
    // to actually finish before they complete the upload, and abort
    // in-flight chunks via `request.abort()` on pause/cancel.  Returning a
    // bare promise made `await request.promise` resolve on `await undefined`
    // -- every remote chunk was marked "completed" the moment its PUT was
    // *sent* -- so complete ran while the chunk was still in flight and the
    // child answered UPLOAD_NOT_READY: some chunks are missing (it had not
    // received the chunk yet), which is unfixable by re-uploading.
    let xhr = null
    let rejectPromise = null
    const promise = new Promise((resolve, reject) => {
      rejectPromise = reject
      xhr = new XMLHttpRequest()
      const u = new URL(buildRemoteUrl(
        `/v1/workspace/upload/${encodeURIComponent(uploadId)}/chunk/${chunk.parallel_id}`))
      xhr.open('PUT', u.toString())
      xhr.setRequestHeader('Content-Type', 'application/octet-stream')
      xhr.setRequestHeader('X-Upload-Offset', String(chunk.offset))
      xhr.setRequestHeader('X-Upload-Size', String(chunk.size))
      xhr.setRequestHeader('X-File-Size', String(chunk.file_size))
      xhr.upload.onprogress = (event) => {
        if (event.lengthComputable && onProgress) onProgress(event.loaded)
      }
      xhr.onload = () => {
        let data = null
        try { data = xhr.responseText ? JSON.parse(xhr.responseText) : null } catch { data = xhr.responseText }
        if (xhr.status >= 200 && xhr.status < 300) resolve(data)
        else {
          const message = data?.message || data?.error || xhr.responseText || `Request failed: ${xhr.status}`
          const err = new Error(message)
          err.status = xhr.status
          err.data = data
          reject(err)
        }
      }
      xhr.onerror = () => reject(new Error('Upload network error'))
      xhr.onabort = () => reject(new DOMException('Upload aborted', 'AbortError'))
      xhr.send(blob)
    })
    return {
      promise,
      abort: () => {
        if (xhr) xhr.abort()
        else if (rejectPromise) rejectPromise(new DOMException('Upload aborted', 'AbortError'))
      },
    }
  },
  uploadComplete: (uploadId) => remoteRequest('POST', `/v1/workspace/upload/${encodeURIComponent(uploadId)}/complete`, {}),
  uploadCancel: (uploadId) => remoteRequest('DELETE', `/v1/workspace/upload/${encodeURIComponent(uploadId)}`),
}

/**
 * Child session-scoped read APIs (file journals / diffs).
 * Revoke + delete intentionally NOT included — the parent coordinates them.
 */
export const remoteSessions = {
  fileJournals: (sessionId) => remoteRequest('GET', `/v1/sessions/${encodeURIComponent(sessionId)}/file-journals`),
  fileJournalDiff: (sessionId, turnKey) => remoteRequest('GET', `/v1/sessions/${encodeURIComponent(sessionId)}/file-journals/${encodeURIComponent(turnKey)}`),
}

/**
 * Fetch a child's default workspace path (AGENTS_WORKSPACE env var).
 *
 * @param {object|null} [envOverride] env record to target; defaults to the
 *   currently bound env.  Needed when a panel (e.g. file manager) points at a
 *   session's child env that differs from the active binding.
 */
export async function fetchRemoteWorkspacePath(envOverride = null) {
  const env = envOverride || remoteExecution.env
  if (!env) throw new Error('No remote environment bound')
  const res = await fetch(env.base + '/v1/env')
  const data = await res.json().catch(() => null)
  if (!res.ok) throw new Error(`Remote request failed: ${res.status}`)
  return (data?.env || {}).AGENTS_WORKSPACE || ''
}

/**
 * Same-origin bridge prefix for one environment, addressed by id.
 *
 * `remoteExecution` describes the **current** session's binding only; panels
 * that act on a *background* session (its terminal, its workspace) need the
 * bridge addressed explicitly instead of following the active binding.
 */
export function envProxyPrefix(envId) {
  return `/v1/env-proxy/${encodeURIComponent(envId)}`
}

/**
 * Destroy the child terminal for a session (the terminal runs on the child).
 */
export function destroyRemoteTerminal(sessionId) {
  return remoteRequest('DELETE', `/v1/terminals/${encodeURIComponent(sessionId)}`).catch(err => {
    console.warn('Failed to delete remote terminal:', err)
  })
}

/**
 * Destroy a terminal in a specific environment, by env id (background
 * sessions: the active binding belongs to another session).
 */
export function destroyTerminalInEnv(envId, sessionId) {
  // 与 remoteRequest 不同，这里拼的是本站相对桥路径（/v1/env-proxy/{envId}/v1/terminals/…），
  // 所以走 apiFetch（FE-07）：401 说明的是母端会话过期，登录一次再重试才是对的；
  // 状态判定与告警形状保持原样，不改成 request()，因为调用方要的是「失败也不抛出」。
  return apiFetch(envProxyPrefix(envId) + `/v1/terminals/${encodeURIComponent(sessionId)}`, {
    method: 'DELETE',
  })
    .then(res => (res.ok ? null : Promise.reject(new Error(`DELETE terminal: ${res.status}`))))
    .catch(err => { console.warn('Failed to delete remote terminal:', err) })
}
