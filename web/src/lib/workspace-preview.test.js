/**
 * createWorkspacePreview 的行为测试（不渲染组件，直接测预览子系统的取数/取消/清理）。
 *
 * 覆盖的都是「在浏览器里看不见、出事却很难查」的路径：
 *   - 分块解码（UTF-8 多字节被切断）、CRLF、结尾无换行；
 *   - 陈旧响应丢弃（换文件 / 切目录）与在途 reader 的释放；
 *   - 卸载时真 abort：AbortError 不当错误上报，之后的回调不能把状态写回来；
 *   - 失败路径不走「补满 + 淡出」的 done 阶段；
 *   - 进度条露出策略（大文件立即 / 小文件延迟）与卸载时的计时器清理；
 *   - objectURL 的建立与回收、返回视图快照不被预览内导航覆盖。
 */
import { describe, it, expect, vi, afterEach } from 'vitest'
import { createWorkspacePreview } from './workspace-preview.svelte.js'
import {
  PREVIEW_PROGRESS_DONE_MS,
  PREVIEW_PROGRESS_REVEAL_DELAY_MS,
  PREVIEW_PROGRESS_IMMEDIATE_BYTES,
} from './preview-progress.js'

const enc = (s) => new TextEncoder().encode(s)

/**
 * 可控的响应流：第一块 read 卡在 gate 上，方便在「流已经开了」之后再改主意。
 */
function streamingResponse(chunks, { gate = null, contentType = 'text/plain; charset=utf-8', contentLength = null } = {}) {
  const seen = { released: false, cancelled: false, reads: 0 }
  let index = 0
  let gated = false
  const reader = {
    async read() {
      if (gate && !gated) {
        gated = true
        await gate
      }
      if (index >= chunks.length) return { done: true, value: undefined }
      seen.reads += 1
      return { done: false, value: chunks[index++] }
    },
    async cancel() { seen.cancelled = true },
    releaseLock() { seen.released = true },
  }
  return {
    seen,
    ok: true,
    headers: {
      get(name) {
        if (name === 'Content-Type') return contentType
        if (name === 'Content-Length') return contentLength
        return null
      },
    },
    body: { getReader: () => reader },
  }
}

function simpleResponse(body, { ok = true, status = 200, contentType = 'text/plain; charset=utf-8' } = {}) {
  return {
    ok,
    status,
    headers: { get: (name) => (name === 'Content-Type' ? contentType : null) },
    body: null,
    async text() { return body },
    async blob() { return { size: body.length } },
  }
}

function makePreview(options = {}) {
  const calls = []
  const created = []
  const revoked = []
  const preview = createWorkspacePreview({
    getApi: () => ({ content: (path) => `/v1/workspaces/files/content?path=${encodeURIComponent(path)}` }),
    fetchImpl: async (url, init) => {
      calls.push({ url, signal: init?.signal })
      return options.respond ? options.respond(url, calls.length) : simpleResponse('')
    },
    onError: options.onError,
    createUrl: (blob) => { created.push(blob); return `blob:mock/${created.length}` },
    revokeUrl: (url) => revoked.push(url),
  })
  return { preview, calls, created, revoked }
}

function deferred() {
  let resolve
  const promise = new Promise((r) => { resolve = r })
  return { promise, resolve }
}

afterEach(() => {
  vi.useRealTimers()
})

describe('createWorkspacePreview — 取数与解码', () => {
  it('requires an injected fetch (this module stays free of api.js state)', () => {
    expect(() => createWorkspacePreview({ getApi: () => ({}) })).toThrow(/getApi and fetchImpl/)
  })

  it('reassembles UTF-8 across chunk boundaries, keeps CRLF and a missing final newline', async () => {
    // 多字节字符正好被切开；行尾是 CRLF；结尾没有换行 —— 三者都常见于 read 分块
    const res = streamingResponse([enc('你好 wor'), enc('ld\r\nno trailing newline')])
    const { preview } = makePreview({ respond: () => res })

    await preview.open({ file: { path: 'a/b.txt', size: 999 }, kind: 'text', viewMode: 'list' })

    expect(preview.state.content).toBe('你好 world\r\nno trailing newline')
    expect(preview.state.returnView).toBe('list')
    // 没有 Content-Length 时，分母退回列目录时的 size
    expect(preview.state.download.total).toBe(999)
    expect(preview.state.download.received).toBe(enc('你好 world\r\nno trailing newline').byteLength)
    expect(res.seen.released).toBe(true)
    expect(preview.isPending()).toBe(false)
  })

  it('prefers Content-Length over the listed size for the denominator', async () => {
    const res = streamingResponse([enc('abc')], { contentLength: '42' })
    const { preview } = makePreview({ respond: () => res })
    await preview.open({ file: { path: 'a.txt', size: 999 }, kind: 'text' })
    expect(preview.state.download.total).toBe(42)
  })

  it('falls back to response.text() when the body has no reader', async () => {
    const { preview } = makePreview({ respond: () => simpleResponse('inline body') })
    await preview.open({ file: { path: 'a.txt', size: 1 }, kind: 'text' })
    expect(preview.state.content).toBe('inline body')
    expect(preview.state.download.received).toBe(enc('inline body').byteLength)
  })

  it('hands non-ok responses to onError and skips the done phase', async () => {
    const errors = []
    const { preview } = makePreview({
      onError: (m) => errors.push(m),
      respond: () => simpleResponse('', { ok: false, status: 403 }),
    })
    await preview.open({ file: { path: 'a.txt', size: 10 }, kind: 'text' })
    expect(errors).toEqual(['Failed to load file content'])
    expect(preview.state.content).toBe('')
    expect(preview.state.download.done).toBe(false)
    expect(preview.state.download.visible).toBe(false)
    expect(preview.state.download.loading).toBe(false)
  })

  it('does not report an error we caused ourselves (AbortError)', async () => {
    const errors = []
    const abortErr = new Error('This operation was aborted')
    abortErr.name = 'AbortError'
    const { preview } = makePreview({
      onError: (m) => errors.push(m),
      respond: () => { throw abortErr },
    })
    await preview.open({ file: { path: 'a.txt', size: 10 }, kind: 'text' })
    expect(errors).toEqual([])
    expect(preview.state.download.loading).toBe(false)
  })

  it('creates an object URL for blob previews and revokes it on close', async () => {
    const res = streamingResponse([enc('binary-ish')], { contentType: 'video/mp4' })
    const { preview, created } = makePreview({ respond: () => res })
    await preview.open({ file: { path: 'clip.mp4', size: 10 }, kind: 'blob', viewMode: 'grid' })
    expect(created).toHaveLength(1)
    expect(preview.state.objectUrl).toBe('blob:mock/1')
    expect(preview.close()).toBe('grid')
    expect(preview.state.objectUrl).toBe('')
  })
})

describe('createWorkspacePreview — 取消 / 陈旧 / 卸载', () => {
  it('discards a response that went stale mid-stream and releases its reader', async () => {
    const gate = deferred()
    const res = streamingResponse([enc('first'), enc('second')], { gate: gate.promise })
    const { preview } = makePreview({ respond: () => res })

    const loading = preview.open({ file: { path: 'a.txt', size: 10 }, kind: 'text', viewMode: 'list' })
    await Promise.resolve()          // 第一块 read 已经卡在 gate 上
    preview.cancelStale()            // 换文件 / 切目录：这份结果不要了
    gate.resolve()
    expect(await loading).toBeNull()

    expect(preview.state.content).toBe('')
    expect(res.seen.cancelled).toBe(true)
    expect(res.seen.released).toBe(true)
    expect(preview.state.download.token).toBeGreaterThan(0)
  })

  it('aborts the wire on destroy and refuses to write state afterwards', async () => {
    const gate = deferred()
    const res = streamingResponse([enc('first'), enc('second')], { gate: gate.promise })
    const errors = []
    const { preview, calls } = makePreview({
      onError: (m) => errors.push(m),
      respond: () => res,
    })

    const loading = preview.open({ file: { path: 'a.txt', size: 10 }, kind: 'text', viewMode: 'list' })
    await Promise.resolve()
    expect(calls[0].signal.aborted).toBe(false)
    preview.destroy()                // 面板卸载（切会话 / 切 workspace）
    expect(calls[0].signal.aborted).toBe(true)
    gate.resolve()
    await loading

    expect(preview.isDestroyed()).toBe(true)
    expect(res.seen.cancelled).toBe(true)
    expect(errors).toEqual([])       // abort 不是错误
    expect(preview.state.content).toBe('')
    expect(preview.state.download.visible).toBe(false)
    expect(preview.state.download.loading).toBe(false)
  })

  it('cancels every preview timer on destroy (no post-unmount revive)', async () => {
    vi.useFakeTimers()
    const gate = deferred()
    const res = streamingResponse([enc('x')], { gate: gate.promise })
    const { preview } = makePreview({ respond: () => res })

    // 小文件：进度条延迟露出，此刻 reveal 计时器正在跑
    const loading = preview.open({ file: { path: 'small.txt', size: 1 }, kind: 'text' })
    expect(preview.state.download.visible).toBe(false)
    preview.destroy()
    expect(vi.getTimerCount()).toBe(0)
    vi.advanceTimersByTime(PREVIEW_PROGRESS_REVEAL_DELAY_MS + PREVIEW_PROGRESS_DONE_MS)
    gate.resolve()
    await loading
    expect(preview.state.download.visible).toBe(false)
  })

  it('runs the done phase (fill + fade) only for a bar that was actually shown', async () => {
    vi.useFakeTimers()
    const res = streamingResponse([enc('hello')], { contentLength: '5' })
    const { preview } = makePreview({ respond: () => res })
    // 大文件：立即露出，收尾必须先补满再淡出
    await preview.open({ file: { path: 'big.txt', size: PREVIEW_PROGRESS_IMMEDIATE_BYTES }, kind: 'text' })
    expect(preview.state.download.visible).toBe(true)
    expect(preview.state.download.done).toBe(true)
    expect(preview.state.download.received).toBe(5)
    vi.advanceTimersByTime(PREVIEW_PROGRESS_DONE_MS)
    expect(preview.state.download.done).toBe(false)
    expect(preview.state.download.visible).toBe(false)
  })

  it('reveals a small-file bar only after the anti-flicker delay', async () => {
    vi.useFakeTimers()
    const gate = deferred()
    const res = streamingResponse([enc('hello')], { gate: gate.promise })
    const { preview } = makePreview({ respond: () => res })
    const loading = preview.open({ file: { path: 'small.txt', size: 10 }, kind: 'text' })
    expect(preview.state.download.visible).toBe(false)
    vi.advanceTimersByTime(PREVIEW_PROGRESS_REVEAL_DELAY_MS)
    expect(preview.state.download.visible).toBe(true)
    gate.resolve()
    await loading
  })

  it('keeps the return view across in-preview navigation and clears it on close', async () => {
    const { preview } = makePreview({ respond: () => simpleResponse('one') })
    await preview.open({
      file: { path: 'a.txt', size: 3 },
      kind: 'text',
      viewMode: 'list',
      navList: [{ path: 'a.txt' }, { path: 'b.txt' }],
    })
    expect(preview.state.navList).toHaveLength(2)
    // 预览内 ◀/▶：viewMode 已是 'preview'，不能把返回视图快照成 'preview'
    await preview.open({ file: { path: 'b.txt', size: 3 }, kind: 'text', viewMode: 'preview' })
    expect(preview.state.returnView).toBe('list')
    expect(preview.close()).toBe('list')
    expect(preview.state.file).toBeNull()
    expect(preview.state.navList).toEqual([])
  })

  it('tears down progress and object URL when switching to a PDF/DOCX preview', async () => {
    const { preview, revoked } = makePreview({ respond: () => simpleResponse('ignored') })
    preview.state.objectUrl = 'blob:mock/old'
    await preview.open({ file: { path: 'doc.pdf', size: 10 }, kind: 'none', viewMode: 'list' })
    expect(preview.state.file.path).toBe('doc.pdf')
    expect(preview.state.objectUrl).toBe('')
    expect(revoked).toEqual(['blob:mock/old'])
    expect(preview.state.download.visible).toBe(false)
  })
})
