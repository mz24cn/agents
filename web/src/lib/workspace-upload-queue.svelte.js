/**
 * WorkspaceFileManager 的「上传」子系统（审计 §8 的切分线 / §10-16 后半、R2 §15.7-1）。
 *
 * `lib/workspace-upload.js` 里放的是**无状态的片段级**工具（分片计划、错误分类、
 * 并发上限、落地判定），ChatInput 的粘贴上传走它的 `uploadFileToDir`。这个模块放的是
 * 面板那套**有状态的任务队列**：排队、逐个跑、进度、暂停/继续/取消/重试、
 * 「complete 失败后自愈」的三条分支。拆出来后组件只留 UI 与刷新。
 *
 * 语义逐条照搬拆分前的实现（不做任何行为调整）：
 *   - 队列串行：一个任务跑完才取下一个 `queued`；
 *   - 单个任务：uploadInit → 并发上传未完成分片（并发上限 = 后端给的
 *     `parallel_max_threads`）→ uploadComplete；
 *   - complete 失败分两条自愈路径（`isMissingChunksError` → 重传后端点名的分片后
 *     再 complete；其余 → 等 2s 重试 complete，404 时用「文件是否已落地」判定成功）；
 *   - 分片级：一次瞬时错误重试（等 1s），重试前若任务已 paused/cancelled 直接放弃；
 *   - 进度只统计 `min(chunk.uploaded, chunk.size)`，空文件算 100%。
 *
 * 明确 **不放** 在这里的东西（仍归组件）：i18n 状态文案（`getUploadStatusLabel`）、
 * 文件选择/剪贴板交互（`handleUploadFile` / `handlePasteUpload`）、
 * 「落地后刷新列表与树」（由 `onLanded` 回调注入）。
 */

import {
  chunkRequestPromise,
  fileLanded,
  isMissingChunksError,
  isTransientUploadError,
  mapWithConcurrency,
  missingChunkIds,
} from './workspace-upload.js'

/** 任务重试/自愈等待的毫秒数（拆分前后完全一致，只是给了名字）。 */
export const UPLOAD_CHUNK_RETRY_DELAY_MS = 1000
export const UPLOAD_COMPLETE_RETRY_DELAY_MS = 2000

/** Normalize an upload target path: strip traversal and duplicate separators. */
export function normalizeUploadPath(path) {
  return String(path || '')
    .replace(/\\/g, '/')
    .split('/')
    .filter((part) => part && part !== '.' && part !== '..')
    .join('/')
}

export function uploadProgressOf(task) {
  if (task.file_size === 0) return 100
  const uploaded = task.chunks.reduce((sum, chunk) => sum + Math.min(chunk.uploaded || 0, chunk.size || 0), 0)
  return Math.min(100, Math.floor((uploaded / task.file_size) * 100))
}

/**
 * @param getApi            () => workspace api（uploadInit/uploadChunk/uploadComplete/uploadCancel/list）
 * @param isAllowedArea     (dirPath) => 该目录是否允许写（工作区内或后端批准的上传目录）
 * @param currentDirPath    () => 当前目录（只用于语义对齐，队列本身不读它）
 * @param hasWorkspaceRoot  () => 是否已解析出工作区根（无根时拒绝入队，与拆分前一致）
 * @param onLanded          async (task) => 完成后的刷新动作（列表 + 树）
 * @param sleep             注入定时等待，测试里不真的等 1s/2s
 */
export function createUploadQueue({
  getApi,
  isAllowedArea = () => true,
  currentDirPath = () => '',
  hasWorkspaceRoot = () => true,
  onLanded = async () => {},
  sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms)),
} = {}) {
  if (typeof getApi !== 'function') {
    throw new TypeError('createUploadQueue: getApi is required')
  }

  const state = $state({ tasks: [] })
  let queueRunning = false

  const taskArea = (task) => isAllowedArea(task.target_dir_path)

  /** 任务对象上会被就地改（进度、状态），改完必须换数组身份，外层 $derived 才会重算。 */
  function refresh() {
    state.tasks = [...state.tasks]
  }

  function makeEntries(files, useRelativePath = false, targetDirPath = currentDirPath()) {
    // target_dir_path 已作为 base_dir 发送到后端，target_path 只需文件名即可
    if (!isAllowedArea(targetDirPath)) return []
    return files.map((file) => {
      const relativeName = useRelativePath && file.webkitRelativePath ? file.webkitRelativePath : file.name
      return {
        file,
        targetPath: normalizeUploadPath(relativeName),
      }
    }).filter((entry) => entry.targetPath)
  }

  async function enqueue(entries, targetDirPath = currentDirPath()) {
    if (!hasWorkspaceRoot() || !isAllowedArea(targetDirPath)) return
    const tasks = entries.map((entry) => ({
      client_id: `${Date.now()}-${Math.random().toString(16).slice(2)}`,
      upload_id: null,
      file: entry.file,
      file_name: entry.file.name,
      file_size: entry.file.size,
      target_dir_path: targetDirPath,
      target_path: entry.targetPath,
      chunks: [],
      status: 'queued',
      error: '',
      parallel_max_threads: 1,
    }))
    state.tasks = [...state.tasks, ...tasks]
    if (!queueRunning) runQueue()
  }

  async function runQueue() {
    queueRunning = true
    try {
      while (true) {
        const task = state.tasks.find((item) => item.status === 'queued')
        if (!task) break
        await startTask(task)
      }
    } finally {
      queueRunning = false
    }
  }

  async function startTask(task) {
    const api = getApi()
    try {
      task.status = 'initializing'
      task.error = ''
      refresh()
      const init = await api.uploadInit({
        workspace_id: 'default',
        file_name: task.file_name,
        file_size: task.file_size,
        target_dir_path: task.target_dir_path,
        target_path: task.target_path,
      })
      task.upload_id = init.upload_id
      task.parallel_max_threads = init.parallel_max_threads || 1
      task.chunks = init.chunks.map((chunk) => ({
        ...chunk,
        file_size: task.file_size,
        uploaded: 0,
        status: 'pending',
        request: null,
      }))
      refresh()

      if (task.chunks.length > 0) {
        const completed = await uploadPendingChunks(task)
        if (!completed) return
      }
      if (task.status === 'paused' || task.status === 'cancelled') return

      task.status = 'completing'
      refresh()
      try {
        await api.uploadComplete(task.upload_id)
      } catch (err) {
        if (isMissingChunksError(err)) {
          if (!(await healMissingChunks(task, err))) return
        } else if (!(await recoverCompletedUpload(task, err))) return
      }
      task.status = 'completed'
      task.chunks.forEach((chunk) => {
        chunk.uploaded = chunk.size
        chunk.status = 'completed'
      })
      refresh()
      await onLanded(task)
    } catch (err) {
      if (err?.name === 'AbortError' || task.status === 'paused' || task.status === 'cancelled') return
      task.status = 'failed'
      task.error = err.message || String(err)
      refresh()
    }
  }

  async function uploadPendingChunks(task) {
    task.status = 'uploading'
    refresh()
    const pending = task.chunks.filter((chunk) => chunk.status !== 'completed')
    try {
      // The plan is size-driven (one chunk per parallel_size bytes), so a big
      // file can hold dozens of chunks; upload/init's parallel_max_threads is
      // the concurrency ceiling to respect.
      await mapWithConcurrency(pending, (chunk) => uploadChunk(task, chunk), task.parallel_max_threads || 1)
      return true
    } catch (err) {
      if (err?.name === 'AbortError' || task.status === 'paused' || task.status === 'cancelled') {
        return false
      }
      task.status = 'failed'
      task.error = err.message || String(err)
      refresh()
      return false
    }
  }

  async function uploadChunk(task, chunk) {
    const api = getApi()
    if (task.status === 'paused' || task.status === 'cancelled') return
    chunk.status = 'uploading'
    chunk.uploaded = 0
    const body = task.file.slice(chunk.offset, chunk.offset + chunk.size)
    const attempt = () => api.uploadChunk(task.upload_id, chunk, body, (uploaded) => {
      chunk.uploaded = uploaded
      refresh()
    })
    chunk.request = attempt()
    refresh()
    try {
      await chunkRequestPromise(chunk.request)
    } catch (err) {
      // One retry for transient failures (network errors, 5xx, timeouts):
      // over a tunnel the response can be lost while the child already
      // wrote the chunk, and a duplicate PUT is idempotent server-side.
      if (!isTransientUploadError(err) || task.status === 'paused' || task.status === 'cancelled') {
        throw err
      }
      await sleep(UPLOAD_CHUNK_RETRY_DELAY_MS)
      if (task.status === 'paused' || task.status === 'cancelled') return
      chunk.status = 'uploading'
      chunk.uploaded = 0
      refresh()
      chunk.request = attempt()
      await chunkRequestPromise(chunk.request)
    }
    chunk.uploaded = chunk.size
    chunk.status = 'completed'
    chunk.request = null
    refresh()
  }

  /**
   * Self-heal a complete that failed with "some chunks are missing".
   *
   * A flaky link (mobile networks retransmit chunk PUTs; a remote child
   * running an older backend may let a retransmitted PUT reset an
   * already-uploaded chunk's state) can leave the server missing chunks the
   * client already uploaded. The file data is still local, so re-PUT exactly
   * the reported missing chunks (all of them when the backend does not
   * report which) and retry complete once.
   *
   * @returns {Promise<boolean>} true when complete succeeded after healing;
   *   false when the task is paused/cancelled or the re-upload failed (the
   *   task is already marked failed by uploadPendingChunks).
   */
  async function healMissingChunks(task, err) {
    const api = getApi()
    const ids = missingChunkIds(err)
    const missingChunks = ids
      ? task.chunks.filter((chunk) => ids.includes(chunk.parallel_id))
      : task.chunks
    for (const chunk of missingChunks) {
      chunk.status = 'pending'
      chunk.uploaded = 0
    }
    refresh()
    const completed = await uploadPendingChunks(task)
    if (!completed) return false
    if (task.status === 'paused' || task.status === 'cancelled') return false
    task.status = 'completing'
    refresh()
    await api.uploadComplete(task.upload_id)
    return true
  }

  /**
   * Recover from a complete failure that is NOT a missing-chunks verdict
   * (5xx / timeout / network error / even a 404).  Over a tunnel the child
   * may already have finished the merge -- file renamed into place and the
   * upload state popped -- while the response was lost or delayed behind the
   * connection.  Retrying the complete is safe: if the upload is still
   * pending it completes it; if the state is gone (404) the file itself is
   * the source of truth, so verify it landed and treat that as success.
   *
   * @returns {Promise<boolean>} true when the upload is confirmed done
   */
  async function recoverCompletedUpload(task, _firstErr) {
    const api = getApi()
    await sleep(UPLOAD_COMPLETE_RETRY_DELAY_MS)
    if (task.status === 'paused' || task.status === 'cancelled') return false
    let retryErr = null
    try {
      await api.uploadComplete(task.upload_id)
      return true
    } catch (err) {
      retryErr = err
    }
    if (retryErr?.status !== 404) throw retryErr
    return await uploadLanded(task)
  }

  /** Did the file actually appear in its target directory (name + size)? */
  async function uploadLanded(task) {
    const api = getApi()
    try {
      const base = String(task.target_path || task.file_name).replace(/\\/g, '/').split('/').pop()
      const data = await api.list(task.target_dir_path, 1, 500, true, { nameFilter: base })
      return fileLanded(data?.files, base, task.file_size)
    } catch {
      return false
    }
  }

  function pause(task) {
    task.status = 'paused'
    for (const chunk of task.chunks) {
      if (chunk.status === 'uploading') {
        chunk.request?.abort?.()
        chunk.status = 'paused'
      }
    }
    refresh()
  }

  async function resume(task) {
    const api = getApi()
    if (!task.upload_id) {
      task.status = 'queued'
      refresh()
      if (!queueRunning) runQueue()
      return
    }
    for (const chunk of task.chunks) {
      if (chunk.status !== 'completed') {
        chunk.status = 'pending'
        chunk.uploaded = 0
      }
    }
    const completed = await uploadPendingChunks(task)
    if (!completed) return
    task.status = 'completing'
    refresh()
    try {
      try {
        await api.uploadComplete(task.upload_id)
      } catch (err) {
        // A task that already failed with "some chunks are missing" (e.g.
        // before the client-side healing existed) heals on retry the same
        // way; other failures get the lost-response recovery (the child may
        // have finished the merge while the response never arrived).
        if (isMissingChunksError(err)) {
          if (!(await healMissingChunks(task, err))) return
        } else if (!(await recoverCompletedUpload(task, err))) return
      }
      task.status = 'completed'
      refresh()
      await onLanded(task)
    } catch (err) {
      task.status = 'failed'
      task.error = err.message || String(err)
      refresh()
    }
  }

  async function cancel(task) {
    const api = getApi()
    task.status = 'cancelled'
    for (const chunk of task.chunks) {
      chunk.request?.abort?.()
    }
    refresh()
    if (task.upload_id) {
      try {
        await api.uploadCancel(task.upload_id)
      } catch (err) {
        console.warn('Failed to cancel upload:', err)
      }
    }
    state.tasks = state.tasks.filter((item) => item.client_id !== task.client_id)
  }

  function retry(task) {
    task.status = task.upload_id ? 'paused' : 'queued'
    task.error = ''
    if (!task.upload_id) {
      refresh()
      if (!queueRunning) runQueue()
      return
    }
    resume(task)
  }

  return {
    state,
    makeEntries,
    enqueue,
    runQueue,
    pause,
    resume,
    cancel,
    retry,
    progressOf: uploadProgressOf,
    // 观察点：测试与外层守卫用它确认「同一时刻只有一个队列在跑」。
    isQueueRunning: () => queueRunning,
    // 任务是否还落在允许写入的区域（外层切换目录后判定陈旧结果用）。
    isTaskAreaAllowed: taskArea,
  }
}
