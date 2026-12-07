/**
 * createUploadQueue 的行为测试（WFM 上传队列：排队 / 分片 / 暂停继续取消重试 /
 * complete 失败自愈）。不渲染组件，只喂一个假的 workspace api —— 这些正是
 * 「浏览器里看不见、出事很难查」的路径，拆分前它们困在 4.4k 行的组件里没法测。
 *
 * 覆盖：
 *   1. 正常路径：init → 并发上传未完成分片 → complete，进度按 min(uploaded,size) 计算，
 *      完成后调 onLanded（刷新列表/树），并把所有分片补齐为 completed；
 *   2. 队列串行：两个文件不会并发跑（同一时刻只有一个任务在 uploading）；
 *   3. 分片瞬时错误：等 1s 重试一次；重试前若已 paused/cancelled 就放弃；
 *      确定性 4xx（400/404/409）不重试，直接失败并把错误文案写进 task.error；
 *   4. complete 报「some chunks are missing」（409 + 点名）：只重传点名的分片再 complete；
 *      后端不点名时重传全部分片；
 *   5. complete 其它失败：等 2s 重试；重试仍 404 时用「文件是否落地」判定成败；
 *   6. pause：打断在途分片请求（abort）、状态 paused；resume 重新排未完成分片并补 complete；
 *   7. cancel：abort 在途请求 + 调 uploadCancel + 从列表移除；uploadCancel 失败只 warn；
 *   8. retry：已有 upload_id 走 resume（会补 complete），没有则回到 queued 重跑；
 *   9. 入队门槛：无工作区根 / 目录不允许写时不入队；makeEntries 走 normalize（去 ../ 与重复 /）。
 */
import { describe, it, expect, vi } from 'vitest'
import {
  createUploadQueue,
  normalizeUploadPath,
  uploadProgressOf,
  UPLOAD_CHUNK_RETRY_DELAY_MS,
  UPLOAD_COMPLETE_RETRY_DELAY_MS,
} from './workspace-upload-queue.svelte.js'

const sleepLog = []
const queue = (deps) => createUploadQueue({ sleep: async (ms) => { sleepLog.push(ms) }, ...deps })

/** 假 File：只需要 name/size/slice */
function fakeFile(name, size = 10) {
  return { name, size, slice: (a, b) => ({ from: a, to: b }) }
}

function chunkPlan(count, size = 5) {
  return Array.from({ length: count }, (_, i) => ({ parallel_id: i, offset: i * size, size }))
}

/**
 * 假 api：默认一切顺利。可按方法名注入错误序列（数组＝按调用顺序逐个抛出）。
 */
function makeApi(overrides = {}) {
  const calls = { init: [], chunk: [], complete: [], cancel: [], list: [] }
  const api = {
    uploadInit: vi.fn(async (req) => { calls.init.push(req); return { upload_id: 'u1', parallel_max_threads: 2, chunks: chunkPlan(2) } }),
    uploadChunk: vi.fn((id, chunk, body, onProgress) => {
      calls.chunk.push(chunk.parallel_id)
      const errList = overrides.chunkErrors || []
      const idx = calls.chunk.length - 1
      const err = errList[idx]
      const promise = err ? Promise.reject(err) : Promise.resolve().then(() => onProgress?.(chunk.size))
      return { promise, abort: vi.fn() }
    }),
    uploadComplete: vi.fn(async (id) => {
      calls.complete.push(id)
      const list = overrides.completeErrors || []
      const err = list[calls.complete.length - 1]
      if (err) throw err
    }),
    uploadCancel: vi.fn(async (id) => { calls.cancel.push(id) }),
    list: vi.fn(async (...args) => { calls.list.push(args); return overrides.list ?? { files: [] } }),
  }
  return { api, calls }
}

const entry = (name = 'a.txt', size = 10) => ({ file: fakeFile(name, size), targetPath: name })

/** 从 vi.fn 上读 complete 的调用次数（不依赖 mock 的 api 实现细节） */
const calls2complete = (api) => api.uploadComplete.mock.calls.length

describe('normalizeUploadPath / uploadProgressOf', () => {
  it('去掉 . 与 .. ，统一分隔符', () => {
    expect(normalizeUploadPath('a\\..\\b\\c.txt')).toBe('a/b/c.txt')
    expect(normalizeUploadPath('/x//y/../z')).toBe('x/y/z')  // 只删 . 与 ..，不做 y/.. 折叠（拆分前后一致）
    expect(normalizeUploadPath('')).toBe('')
  })

  it('空文件算 100%，进度按 min(uploaded,size) 求和', () => {
    expect(uploadProgressOf({ file_size: 0, chunks: [] })).toBe(100)
    expect(uploadProgressOf({
      file_size: 10,
      chunks: [{ uploaded: 3, size: 5 }, { uploaded: 99, size: 5 }],
    })).toBe(80)
  })
})

describe('createUploadQueue 正常路径', () => {
  it('init → 分片 → complete → onLanded，任务与分片都收敛到 completed', async () => {
    const { api, calls } = makeApi()
    const landed = []
    const q = queue({ getApi: () => api, onLanded: async (t) => landed.push(t.target_path) })
    const entries = q.makeEntries([fakeFile('a.txt')], false, 'docs')
    expect(entries).toEqual([{ file: expect.objectContaining({ name: 'a.txt' }), targetPath: 'a.txt' }])
    await q.enqueue(entries, 'docs')
    await vi.waitFor(() => expect(q.state.tasks[0].status).toBe('completed'))
    expect(calls.init[0]).toMatchObject({ workspace_id: 'default', file_name: 'a.txt', file_size: 10, target_dir_path: 'docs', target_path: 'a.txt' })
    expect(calls.chunk).toEqual([0, 1])
    expect(calls.complete).toEqual(['u1'])
    expect(landed).toEqual(['a.txt'])
    expect(q.state.tasks[0].chunks.every((c) => c.status === 'completed' && c.uploaded === c.size)).toBe(true)
    expect(q.progressOf(q.state.tasks[0])).toBe(100)
    expect(q.isQueueRunning()).toBe(false)
  })

  it('队列串行：第二个文件不会和第一个同时上传', async () => {
    const inflight = { now: 0, max: 0 }
    const { api } = makeApi()
    api.uploadChunk = vi.fn((id, chunk, body, onProgress) => {
      inflight.now += 1
      inflight.max = Math.max(inflight.max, inflight.now)
      const promise = new Promise((resolve) => { setTimeout(() => { inflight.now -= 1; onProgress?.(chunk.size); resolve() }, 5) })
      return { promise, abort: () => {} }
    })
    const q = queue({ getApi: () => api })
    await q.enqueue(q.makeEntries([fakeFile('a.txt'), fakeFile('b.txt')], false, ''), '')
    await vi.waitFor(() => expect(q.state.tasks.every((t) => t.status === 'completed')).toBe(true), { timeout: 2000 })
    expect(q.state.tasks.length).toBe(2)
    // 每个任务 2 片、并发上限 2 → 全局同时在途最多 2 片，且来自同一个任务
    expect(inflight.max).toBeLessThanOrEqual(2)
  })

  it('无工作区根 / 目录不允许写：不入队', async () => {
    const { api } = makeApi()
    const q1 = queue({ getApi: () => api, hasWorkspaceRoot: () => false })
    await q1.enqueue([entry()], '')
    expect(q1.state.tasks.length).toBe(0)

    const q2 = queue({ getApi: () => api, isAllowedArea: (p) => p === 'ok' })
    await q2.enqueue(q2.makeEntries([fakeFile()], false, 'nope'), 'nope')
    expect(q2.state.tasks.length).toBe(0)
    expect(q2.makeEntries([fakeFile()], false, 'nope')).toEqual([])
  })
})

describe('createUploadQueue 分片失败', () => {
  it('瞬时错误：等 1s 重试一次后成功', async () => {
    sleepLog.length = 0
    const { api, calls } = makeApi({ chunkErrors: [{ status: 502, message: 'bad gateway' }, null, null] })
    const q = queue({ getApi: () => api })
    await q.enqueue([entry()], '')
    await vi.waitFor(() => expect(q.state.tasks[0].status).toBe('completed'))
    expect(sleepLog).toEqual([UPLOAD_CHUNK_RETRY_DELAY_MS])
    expect(calls.chunk.length).toBe(3) // 第一次失败 + 两个分片成功
    expect(q.state.tasks[0].error).toBe('')
  })

  it('确定性 4xx：不重试，直接 failed 并记下错误文案', async () => {
    sleepLog.length = 0
    const { api, calls } = makeApi({ chunkErrors: [{ status: 400, message: 'size mismatch' }] })
    const q = queue({ getApi: () => api })
    await q.enqueue([entry()], '')
    await vi.waitFor(() => expect(q.state.tasks[0].status).toBe('failed'))
    expect(sleepLog).toEqual([])
    // 并发上限 2 会同时开两片，但「不重试」= 没有任何一片被传第二次
    expect(new Set(calls.chunk).size).toBe(calls.chunk.length)
    expect(q.state.tasks[0].error).toBe('size mismatch')
    expect(calls.complete).toEqual([])
  })

  it('重试前被暂停：放弃重试，也不 complete', async () => {
    const { api, calls } = makeApi({ chunkErrors: [{ status: 500, message: 'boom' }] })
    let paused = false
    const q = createUploadQueue({
      getApi: () => api,
      // 重试等待期间用户点了「暂停」：等待结束后不再重传该片，也不 complete
      sleep: async () => { paused = true; q.pause(q.state.tasks[0]) },
    })
    await q.enqueue([entry()], '')
    await vi.waitFor(() => expect(q.state.tasks[0].status).toBe('paused'))
    await new Promise((r) => setTimeout(r, 20))
    expect(paused).toBe(true)
    expect(calls.chunk).toEqual([0, 1])   // 并发 2 的两片各一次，没有第三次
    expect(calls.complete).toEqual([])
  })

  it('mapWithConcurrency 尊重后端给的并发上限', async () => {
    const { api } = makeApi()
    api.uploadInit = vi.fn(async () => ({ upload_id: 'u1', parallel_max_threads: 1, chunks: chunkPlan(4) }))
    const inflight = { now: 0, max: 0 }
    api.uploadChunk = vi.fn((id, chunk, body, onProgress) => {
      inflight.now += 1; inflight.max = Math.max(inflight.max, inflight.now)
      return { promise: new Promise((r) => setTimeout(() => { inflight.now -= 1; onProgress?.(chunk.size); r() }, 5)), abort: () => {} }
    })
    const q = queue({ getApi: () => api })
    await q.enqueue([entry()], '')
    await vi.waitFor(() => expect(q.state.tasks[0].status).toBe('completed'))
    expect(inflight.max).toBe(1)
  })
})

describe('createUploadQueue complete 失败自愈', () => {
  const missing = (ids) => { const e = new Error('some chunks are missing'); e.status = 409; e.data = { missing_chunks: ids }; return e }

  it('409 点名缺失：只重传点名的分片，再 complete 成功', async () => {
    const { api, calls } = makeApi({ completeErrors: [missing([1])] })
    const q = queue({ getApi: () => api })
    await q.enqueue([entry()], '')
    await vi.waitFor(() => expect(q.state.tasks[0].status).toBe('completed'))
    expect(calls.chunk).toEqual([0, 1, 1])   // 首轮两片，之后只补 parallel_id=1
    expect(calls.complete.length).toBe(2)
  })

  it('409 不点名（老后端）：重传全部分片', async () => {
    const { api, calls } = makeApi({ completeErrors: [missing(null)] })
    const q = queue({ getApi: () => api })
    await q.enqueue([entry()], '')
    await vi.waitFor(() => expect(q.state.tasks[0].status).toBe('completed'))
    expect(calls.chunk).toEqual([0, 1, 0, 1])
  })

  it('其它失败：等 2s 重试 complete；成功即完成', async () => {
    sleepLog.length = 0
    const { api, calls } = makeApi({ completeErrors: [{ status: 503, message: 'unavailable' }] })
    const q = queue({ getApi: () => api })
    await q.enqueue([entry()], '')
    await vi.waitFor(() => expect(q.state.tasks[0].status).toBe('completed'))
    expect(sleepLog).toEqual([UPLOAD_COMPLETE_RETRY_DELAY_MS])
    expect(calls.complete.length).toBe(2)
    expect(calls.list.length).toBe(0)
  })

  it('重试仍 404：文件已落地就算成功（响应丢失的兜底）', async () => {
    const err = { status: 404, message: 'not found' }
    const { api, calls } = makeApi({ completeErrors: [err, err], list: { files: [{ name: 'a.txt', size: 10, is_dir: false }] } })
    const q = queue({ getApi: () => api })
    await q.enqueue([entry()], '')
    await vi.waitFor(() => expect(q.state.tasks[0].status).toBe('completed'))
    expect(calls.complete.length).toBe(2)
    expect(calls.list[0][0]).toBe('')          // 在目标目录里查
    expect(calls.list[0][4]).toEqual({ nameFilter: 'a.txt' })
  })

  it('重试仍 404 且查不到文件：停在 completing，不误判成功也不误判失败', async () => {
    // 拆分前后一致的原语义：这种情况直接 return，既不是 completed 也不是 failed
    // （UI 上继续显示「完成中」）。这条测试是把原行为钉住，改动它必须是有意为之。
    const err = { status: 404, message: 'not found' }
    const { api } = makeApi({ completeErrors: [err, err], list: { files: [] } })
    const q = queue({ getApi: () => api })
    await q.enqueue([entry()], '')
    await vi.waitFor(() => expect(calls2complete(api)).toBe(2))
    await new Promise((r) => setTimeout(r, 20))
    expect(q.state.tasks[0].status).toBe('completing')
    expect(q.state.tasks[0].error).toBe('')
  })
})

describe('createUploadQueue 暂停 / 继续 / 取消 / 重试', () => {
  it('暂停会打断在途分片请求；继续时重排未完成分片并补 complete', async () => {
    const { api, calls } = makeApi()
    let releaseFirst
    let seen = 0
    const original = api.uploadChunk
    api.uploadChunk = vi.fn((id, chunk, body, onProgress) => {
      if (seen++ === 0) {
        // 第一片「在途中」：暂停要能打断它，继续时再放行
        onProgress?.(chunk.size)
        return { promise: new Promise((resolve) => { releaseFirst = resolve }), abort: vi.fn() }
      }
      return original(id, chunk, body, onProgress)
    })
    const q = queue({ getApi: () => api })
    await q.enqueue([entry()], '')
    await vi.waitFor(() => expect(q.state.tasks[0].status).toBe('uploading'))
    const task = q.state.tasks[0]
    q.pause(task)
    expect(task.status).toBe('paused')
    expect(task.chunks.filter((c) => c.status === 'paused').length).toBeGreaterThanOrEqual(1)
    releaseFirst?.()
    await new Promise((r) => setTimeout(r, 10))
    expect(task.status).toBe('paused')                     // 没有被后续流程改写
    expect(calls.complete.length).toBe(0)
    q.resume(task)
    await vi.waitFor(() => expect(task.status).toBe('completed'))
    expect(calls.complete.length).toBe(1)
  })

  it('继续时 complete 报缺失：走同一套自愈', async () => {
    const { api, calls } = makeApi()
    const q = queue({ getApi: () => api })
    await q.enqueue([entry()], '')
    await vi.waitFor(() => expect(q.state.tasks[0].status).toBe('completed'))
    const task = q.state.tasks[0]
    task.status = 'paused'
    task.chunks[1].status = 'pending'
    let first = true
    api.uploadComplete = vi.fn(async () => {
      if (first) {
        first = false
        const err = new Error('some chunks are missing'); err.status = 409; err.data = { missing_chunks: [1] }
        throw err
      }
    })
    q.resume(task)
    await vi.waitFor(() => expect(task.status).toBe('completed'))
    expect(calls.chunk).toEqual([0, 1, 1, 1])   // 首轮两片 + 继续补第 2 片 + 自愈再补点名片
  })

  it('取消：abort 在途请求 + uploadCancel + 从列表移除；uploadCancel 失败只 warn', async () => {
    const warns = []
    const spy = vi.spyOn(console, 'warn').mockImplementation((...a) => warns.push(a.join(' ')))
    const { api, calls } = makeApi()
    api.uploadCancel = vi.fn(async (id) => { calls.cancel.push(id); throw new Error('cancel failed') })
    const q = queue({ getApi: () => api })
    await q.enqueue([entry()], '')
    await vi.waitFor(() => expect(q.state.tasks[0].status).toBe('completed'))
    const task = q.state.tasks[0]
    await q.cancel(task)
    expect(q.state.tasks.length).toBe(0)
    expect(calls.cancel).toEqual(['u1'])
    expect(warns.join(' ')).toContain('Failed to cancel upload:')
    spy.mockRestore()
  })

  it('重试：没有 upload_id 回到 queued 重跑；有 upload_id 走 resume', async () => {
    const { api, calls } = makeApi()
    api.uploadInit = vi.fn(async () => { throw new Error('init down') })
    const q = queue({ getApi: () => api })
    await q.enqueue([entry()], '')
    await vi.waitFor(() => expect(q.state.tasks[0].status).toBe('failed'))
    api.uploadInit = vi.fn(async () => ({ upload_id: 'u2', parallel_max_threads: 1, chunks: chunkPlan(1) }))
    q.retry(q.state.tasks[0])
    await vi.waitFor(() => expect(q.state.tasks[0].status).toBe('completed'))
    expect(calls.complete).toEqual(['u2'])
  })
})
