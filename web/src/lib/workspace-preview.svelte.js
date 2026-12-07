/**
 * WorkspaceFileManager 的「预览」子系统（审计 §8 的切分线 / R2 §15.6-1 的前半）。
 *
 * 这个模块只负责预览子系统真正独占的东西：
 *   1. 预览正文 / 二进制（objectURL）与它们的取数过程；
 *   2. 一次取数的 **取消语义分档**：
 *      - `cancelStale()`  = 切目录 / 换文件时「这份结果我不要了」：只让 token 前进，
 *        已在路上的分块按陈旧结果丢弃（连接让它自然跑完，成本低于掐断）；
 *      - `destroy()`      = 面板卸载时的 **真 abort**：不再收字节，并丢弃之后的所有写入；
 *      两者语义不同（R1/R2 FE-08 的结论），所以 API 也分开，不合成一个「cancel(bool)」。
 *   3. 预览进度条的露出/收尾/淡出计时器（显示策略在 lib/preview-progress.js，
 *      这里只持有句柄，卸载时一律 clear —— 这是 FE-08 缺的那块）。
 *
 * 明确 **不放** 在这里的东西（仍归组件）：预览内搜索高亮（要碰 DOM）、图像缩放几何、
 * 预览标题栏的可见性、`viewMode` 切换本身。组件保留同样的 props/events，
 * 外部行为与拆分前一致。
 */

import {
  PREVIEW_PROGRESS_DONE_MS,
  normalizeByteSize,
  previewProgressCompletedReceived,
  previewProgressRevealDelayMs,
  previewProgressTotalBytes,
} from './preview-progress.js'

/** 一次预览请求的取数结果：null = 这份结果已被丢弃（陈旧 / 已 abort / 已卸载）。 */
export function createWorkspacePreview({
  getApi,
  fetchImpl,
  onError,
  createUrl = (blob) => URL.createObjectURL(blob),
  revokeUrl = (url) => URL.revokeObjectURL(url),
} = {}) {
  if (typeof getApi !== 'function' || typeof fetchImpl !== 'function') {
    // 取数通道由调用方注入（组件传 apiFetch），这样这个模块在测试里可以完全脱离
    // api.js 的会话/登录状态跑起来。
    throw new TypeError('createWorkspacePreview: getApi and fetchImpl are required')
  }
  const state = $state({
    file: null,
    content: '',
    // 进入预览前的视图（list/grid/...）；关闭预览时由组件恢复到 viewMode
    returnView: 'list',
    // 进入预览时的列表快照（目录列表或搜索结果），供 ◀/▶ 翻页
    navList: [],
    // 进度条状态：done = 数据已拿完、条子满格淡出中；token = 陈旧判定令牌
    download: { loading: false, visible: false, done: false, received: 0, total: 0, token: 0 },
    objectUrl: '',
  })

  let abortController = null
  let hideTimer = null
  let revealTimer = null
  let destroyed = false

  // 只有「没卸载且 token 还是本次」才允许写状态；卸载后在途回调再回来也不能写。
  const isCurrent = (token) => !destroyed && state.download.token === token

  function clearTimers() {
    if (hideTimer !== null) { clearTimeout(hideTimer); hideTimer = null }
    if (revealTimer !== null) { clearTimeout(revealTimer); revealTimer = null }
  }

  function clearObjectUrl() {
    if (!state.objectUrl) return
    // Blob 引用不会随 DOM 节点消失而释放（FE-08），必须显式 revoke。
    revokeUrl(state.objectUrl)
    state.objectUrl = ''
  }

  /** 陈旧结果丢弃：token 前进 + 收回进度条，不动连接（切目录/换文件走这里）。 */
  function cancelStale() {
    clearTimers()
    abortController?.abort()
    abortController = null
    state.download.token += 1
    state.download.loading = false
    state.download.visible = false
    state.download.done = false
    state.download.received = 0
    state.download.total = 0
  }

  /**
   * 取一份预览内容。返回 null 表示这份结果被丢弃（调用方不得写回）。
   *
   * @param file       列表项（含 path/size）
   * @param responseType 'text' | 'blob'
   */
  async function download(file, responseType = 'text') {
    cancelStale()
    clearObjectUrl()

    const token = state.download.token + 1
    const controller = new AbortController()
    abortController = controller
    state.download.token = token
    state.download.loading = true
    state.download.visible = false
    state.download.done = false
    state.download.received = 0
    // 列目录时就拿到的体积先当分母：隧道里没有 Content-Length 也能给出确定百分比
    state.download.total = normalizeByteSize(file.size)

    // 体积够大的文件一打开就该有进度条；小文件保留反闪烁延迟，秒开的干脆不出现。
    const revealDelayMs = previewProgressRevealDelayMs(file.size)
    state.download.visible = revealDelayMs <= 0
    if (revealDelayMs > 0) {
      revealTimer = setTimeout(() => {
        if (state.download.loading && isCurrent(token)) state.download.visible = true
      }, revealDelayMs)
    }

    let failed = false
    try {
      // 走 apiFetch 而不是裸 fetch：预览是 /v1/ 下的普通读取，会话过期时应触发登录并重试
      // 一次（FE-07）。signal 一路带到重试那一次，卸载后 abort 掉的请求不会因为重试而复活；
      // 远程模式下 api 给出的是母端 /v1/env-proxy 桥地址，401 只代表母端会话过期，重试语义同样成立。
      const response = await fetchImpl(getApi().content(file.path, false), { signal: controller.signal })
      if (!response.ok) throw new Error('Failed to load file content')

      const total = Number.parseInt(response.headers.get('Content-Length') || '0', 10) || 0
      state.download.total = previewProgressTotalBytes(total, file.size)

      if (!response.body?.getReader) {
        const result = responseType === 'blob' ? await response.blob() : await response.text()
        if (!isCurrent(token)) return null
        state.download.received = responseType === 'blob'
          ? result.size
          : new TextEncoder().encode(result).byteLength
        return result
      }

      const reader = response.body.getReader()
      const chunks = []
      const decoder = responseType === 'text' ? new TextDecoder() : null
      let text = ''
      try {
        while (true) {
          const { done, value } = await reader.read()
          if (done) break
          if (!isCurrent(token)) {
            // 已经不要这份数据了：释放 reader，别继续占着连接与内存
            await reader.cancel()
            return null
          }
          state.download.received += value?.byteLength || 0
          if (decoder) text += decoder.decode(value, { stream: true })
          else chunks.push(value)
        }
      } finally {
        // 无论正常结束、被丢弃还是 read() 抛错，reader 都必须释放（审计 D4 的前置条件）。
        reader.releaseLock?.()
      }

      if (!isCurrent(token)) return null
      if (decoder) return text + decoder.decode()
      return new Blob(chunks, { type: response.headers.get('Content-Type') || 'application/octet-stream' })
    } catch (err) {
      failed = true
      // AbortError 是「我们自己取消」，不是错误；其余只在 token 仍是本次时上抛，
      // 否则就是切目录/换文件之后落地的旧请求，不该覆盖当前预览的错误位。
      if (err?.name !== 'AbortError' && isCurrent(token)) throw err
      return null
    } finally {
      if (revealTimer !== null) { clearTimeout(revealTimer); revealTimer = null }
      if (isCurrent(token)) {
        abortController = null
        state.download.loading = false
        if (state.download.visible && !failed) {
          // 已经露过面的进度条不能「下载完闪一下就没了」：先补满到 100%，再停
          // PREVIEW_PROGRESS_DONE_MS 随组件的淡出走掉。
          state.download.received = previewProgressCompletedReceived(state.download.received, state.download.total)
          state.download.done = true
          hideTimer = setTimeout(() => {
            hideTimer = null
            if (!isCurrent(token)) return
            state.download.visible = false
            state.download.done = false
          }, PREVIEW_PROGRESS_DONE_MS)
        } else {
          state.download.visible = false
        }
      }
    }
  }

  /**
   * 打开一个预览。`kind` 决定取什么（text / blob / 直接按文本），`navList` 是调用方
   * 当场算好的翻页快照，`viewMode` 是进入预览前的视图（只在非预览态时快照，
   * 预览内翻页不覆盖 —— 否则关闭预览后列表区会永久隐藏）。
   */
  async function open({ file, kind = 'text', navList = [], viewMode = null }) {
    if (viewMode !== null && viewMode !== 'preview') state.returnView = viewMode
    state.navList = navList
    state.file = file
    state.content = ''

    if (kind === 'none') {
      // PDF/DOCX 由 DocumentPreview 自己取数：这里不下载，但上一份预览的进度条与
      // objectURL（视频那种 Blob 引用）必须一并收回，否则会挂在预览顶部不放。
      cancelStale()
      clearObjectUrl()
      return null
    }
    try {
      if (kind === 'blob') {
        const blob = await download(file, 'blob')
        if (blob !== null && !destroyed) state.objectUrl = createUrl(blob)
        return blob
      }
      const content = await download(file, 'text')
      if (content !== null && !destroyed) state.content = content
      return content
    } catch (err) {
      onError?.(err?.message || String(err))
      return null
    }
  }

  /** 关闭预览：收回进度条与 objectURL，返回应恢复的视图（组件负责写回 viewMode）。 */
  function close() {
    cancelStale()
    clearObjectUrl()
    const returnView = state.returnView
    state.file = null
    state.content = ''
    state.navList = []
    return returnView
  }

  /** 卸载（面板随 ChatPage 切会话 / 切 workspace 被重建时）：真 abort + 全部计时器。 */
  function destroy() {
    destroyed = true
    cancelStale()
    clearObjectUrl()
  }

  return {
    state,
    open,
    close,
    download,
    cancelStale,
    clearObjectUrl,
    destroy,
    // 测试/诊断用：当前是否还有在途预览
    isPending: () => abortController !== null,
    isDestroyed: () => destroyed,
  }
}
