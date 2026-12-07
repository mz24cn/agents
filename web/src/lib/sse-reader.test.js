/**
 * createSseLineReader 的行为测试（审计 D4 的前置条件）。
 *
 * 这些是三条 SSE 连接（infer / frames / events）共用同一段读取后要一起塌的地方：
 * 分块切断 UTF-8、行横跨两块、CRLF 行尾、结尾没有换行、halt 后剩余行的补交付、
 * 连接换代、主动取消、read 抛错 —— 以及每个出口都要释放 reader。
 */
import { describe, it, expect, vi } from 'vitest'
import { createSseLineReader } from './sse-reader.js'

const enc = (s) => new TextEncoder().encode(s)

/**
 * 可控响应：按 chunks 逐块给；可选在第 N 块后抛错 / 卡住。
 */
function fakeResponse(chunks, { throwAfter = null, delayBefore = null } = {}) {
  const seen = { released: 0, cancelled: 0, reads: 0 }
  let index = 0
  const reader = {
    async read() {
      if (throwAfter !== null && seen.reads >= throwAfter) {
        const err = new Error('boom')
        err.name = 'AbortError'
        throw err
      }
      if (delayBefore !== null && seen.reads === delayBefore) {
        await new Promise((resolve) => setTimeout(resolve, 5))
      }
      seen.reads += 1
      if (index >= chunks.length) return { done: true, value: undefined }
      return { done: false, value: chunks[index++] }
    },
    async cancel() { seen.cancelled += 1 },
    releaseLock() { seen.released += 1 },
  }
  return { seen, body: { getReader: () => reader } }
}

const drain = async (res, handlers) => {
  const r = createSseLineReader(res, handlers)
  await r.start()
  return r
}

describe('createSseLineReader — 分块与换行', () => {
  it('reassembles a line split across chunks and a UTF-8 char split mid-sequence', async () => {
    const res = fakeResponse([enc('data: 你好'), enc('世界\r\n'), enc('data: end\n')])
    const lines = []
    await drain(res, { onLine: (line) => lines.push(line) })
    expect(lines).toEqual(['data: 你好世界', 'data: end'])
    expect(res.seen.released).toBe(1)   // EOF 后释放，不留在锁上的 reader
  })

  it('strips the CR of CRLF lines and keeps the SSE single-line comment heartbeats', async () => {
    const res = fakeResponse([enc(': ping\r\n\r\ndata: a\r\n\r\n')])
    const lines = []
    const bytes = []
    await drain(res, { onLine: (l) => lines.push(l), onBytes: (n) => bytes.push(n) })
    expect(lines).toEqual([': ping', '', 'data: a', ''])
    expect(bytes).toEqual([enc(': ping\r\n\r\ndata: a\r\n\r\n').byteLength])
  })

  it('delivers a final line that arrives without a trailing newline', async () => {
    const res = fakeResponse([enc('data: one\n'), enc('data: last-no-newline')])
    const lines = []
    await drain(res, { onLine: (l) => lines.push(l) })
    expect(lines).toEqual(['data: one', 'data: last-no-newline'])
  })

  it('hands multi-chunk CRLF lines over exactly once, in order', async () => {
    const res = fakeResponse([enc('data: a\r'), enc('\ndata: b\r\n')])
    const lines = []
    await drain(res, { onLine: (l) => lines.push(l) })
    expect(lines).toEqual(['data: a', 'data: b'])
  })
})

describe('createSseLineReader — halt / resume / 取消 / 错误', () => {
  it('halts on request, keeps the rest of the chunk for resume(), and resumes in order', async () => {
    const res = fakeResponse([enc('data: a\ndata: b\ndata: c\n')], { delayBefore: 1 })
    const lines = []
    const reader = createSseLineReader(res, {
      onLine(line) {
        lines.push(line)
        return line === 'data: a' ? 'halt' : undefined
      },
    })
    await reader.start()
    expect(lines).toEqual(['data: a'])
    expect(reader.deferredLines()).toEqual(['data: b', 'data: c'])
    // halt 不该释放 reader（还要继续用这条连接）
    expect(res.seen.released).toBe(0)

    await reader.resume()
    expect(lines).toEqual(['data: a', 'data: b', 'data: c'])
    expect(reader.deferredLines()).toEqual([])
    expect(res.seen.released).toBe(1)   // 补交付后继续读到 EOF，再释放
  })

  it('stops delivering and cancels the stream once the connection went stale', async () => {
    let stale = false
    const res = fakeResponse([enc('data: a\n'), enc('data: b\n')], { delayBefore: 1 })
    const onLine = vi.fn()
    const reader = createSseLineReader(res, { onLine, isStale: () => stale })
    const running = reader.start()
    stale = true
    await running
    // 换代之后一帧都不许再交付
    expect(onLine).not.toHaveBeenCalled()
    expect(res.seen.cancelled).toBe(1)
    expect(res.seen.released).toBe(1)
    expect(reader.isStopped()).toBe(true)
  })

  it('stop() cancels the underlying stream and releases the reader', async () => {
    const res = fakeResponse([enc('data: a\n')], { delayBefore: 1 })
    const reader = createSseLineReader(res, { onLine: () => undefined })
    const running = reader.start()
    await reader.stop()
    await running
    expect(res.seen.cancelled).toBe(1)
    expect(res.seen.released).toBe(1)
  })

  it('reports a read error once, releases the reader, and lets the caller classify AbortError', async () => {
    const res = fakeResponse([enc('data: a\n'), enc('data: b\n')], { throwAfter: 1 })
    const errors = []
    const lines = []
    await drain(res, { onLine: (l) => lines.push(l), onError: (e) => errors.push(e) })
    expect(lines).toEqual(['data: a'])
    expect(errors).toHaveLength(1)
    expect(errors[0].name).toBe('AbortError')   // 分档（取消 vs 失败）是调用点的语义，不在这里替它决定
    expect(res.seen.released).toBe(1)
  })

  it('runs onEof exactly once, after the tail line was delivered', async () => {
    const res = fakeResponse([enc('data: tail-without-newline')])
    const lines = []
    let eofCalls = 0
    await drain(res, { onLine: (l) => lines.push(l), onEof: () => { eofCalls += 1 } })
    expect(lines).toEqual(['data: tail-without-newline'])
    expect(eofCalls).toBe(1)
  })
})
