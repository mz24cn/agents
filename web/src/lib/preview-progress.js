/**
 * 预览下载进度条的显示策略（渲染端是 components/chat/DownloadProgress.svelte）。
 *
 * 两条规则互补，缺一条就会出问题：
 *   - 体积已知且达到阈值 → 打开时立刻显示。本地 sendfile 把文件搬到浏览器通常远快于
 *     随后的同步高亮渲染，如果坚持「500ms 还没下完才显示」，大文件的进度条几乎永远不会
 *     露面（下载早就结束，慢的是下载之后的解析/渲染，那段本来就没有进度条）。
 *   - 体积未知或不足阈值 → 保留 500ms 反闪烁延迟，秒开的小文件根本不出现进度条。
 *
 * 已经露面的进度条收尾时先推到 100%、停留 PREVIEW_PROGRESS_DONE_MS 再随淡出走掉，
 * 避免出现「闪一下就消失」的观感。该毫秒数与 DownloadProgress.svelte 里
 * download-progress-done 动画时长是一对，改要一起改（有测试守着）。
 */

/** 达到这个体积（字节）就立即显示进度条，不再等反闪烁延迟。 */
export const PREVIEW_PROGRESS_IMMEDIATE_BYTES = 256 * 1024

/** 小文件/体积未知时的反闪烁延迟：下载超过这么久才露面。 */
export const PREVIEW_PROGRESS_REVEAL_DELAY_MS = 500

/** 收尾阶段（满格 + 淡出）的时长，与组件里的淡出动画时长一致。 */
export const PREVIEW_PROGRESS_DONE_MS = 650

/** 把列目录的 size / Content-Length 这类值收敛成正整数字节数，无效返回 0。 */
export function normalizeByteSize(value) {
  const num = typeof value === 'number' ? value : Number(value)
  return Number.isFinite(num) && num > 0 ? Math.floor(num) : 0
}

/**
 * 进度条该等多久再露面。返回 0 表示立即显示（调用方不必起定时器）。
 * @param {number|string} sizeBytes 列目录时已知的文件体积
 */
export function previewProgressRevealDelayMs(sizeBytes) {
  return normalizeByteSize(sizeBytes) >= PREVIEW_PROGRESS_IMMEDIATE_BYTES
    ? 0
    : PREVIEW_PROGRESS_REVEAL_DELAY_MS
}

/**
 * 百分比的分母。优先服务端 Content-Length（最准），退化到列目录时已知的体积 ——
 * 没有 Content-Length 的通道（例如远端环境隧道）也能给出确定进度。
 * @param {number|string} contentLengthBytes
 * @param {number|string} knownSizeBytes
 */
export function previewProgressTotalBytes(contentLengthBytes, knownSizeBytes) {
  return normalizeByteSize(contentLengthBytes) || normalizeByteSize(knownSizeBytes)
}

/**
 * 收尾时把已接收字节补满，让进度条先显示到 100% 再消失。
 * total 未知（0）时保持原值，由组件走 indeterminate 动画。
 * @param {number} receivedBytes
 * @param {number} totalBytes
 */
export function previewProgressCompletedReceived(receivedBytes, totalBytes) {
  const total = normalizeByteSize(totalBytes)
  const received = Math.max(0, normalizeByteSize(receivedBytes))
  // 有分母就补满（服务端多发一点也不让条子溢出），没分母保持原值走 indeterminate 动画
  return total > 0 ? total : received
}
