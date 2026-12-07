/**
 * 预览下载进度条的显示策略（lib/preview-progress.js）。
 *
 * 要守住的三件事：
 *   - 体积够大的文件一打开就显示进度条（本地 sendfile 通常几十毫秒就下完，等 500ms
 *     「还没下完才显示」等于大文件永远看不到条子，因为慢的是下载之后的同步渲染）；
 *   - 小文件/体积未知仍走反闪烁延迟，秒开的不会出现「闪一下」；
 *   - 没有 Content-Length 的通道（远端环境隧道）用列目录已知的体积给出确定百分比。
 */
import { describe, it, expect } from 'vitest'
import { readFileSync } from 'node:fs'
import { join } from 'node:path'
import {
  PREVIEW_PROGRESS_IMMEDIATE_BYTES,
  PREVIEW_PROGRESS_REVEAL_DELAY_MS,
  PREVIEW_PROGRESS_DONE_MS,
  normalizeByteSize,
  previewProgressRevealDelayMs,
  previewProgressTotalBytes,
  previewProgressCompletedReceived,
} from './preview-progress.js'

describe('normalizeByteSize', () => {
  it('keeps positive finite sizes and floors them', () => {
    expect(normalizeByteSize(1024)).toBe(1024)
    expect(normalizeByteSize('2048')).toBe(2048)
    expect(normalizeByteSize(10.9)).toBe(10)
  })

  it('turns junk / missing sizes into 0', () => {
    for (const value of [undefined, null, NaN, Infinity, -1, 0, '', 'abc', {}]) {
      expect(normalizeByteSize(value)).toBe(0)
    }
  })
})

describe('previewProgressRevealDelayMs', () => {
  it('shows the bar right away for large files', () => {
    expect(previewProgressRevealDelayMs(PREVIEW_PROGRESS_IMMEDIATE_BYTES)).toBe(0)
    expect(previewProgressRevealDelayMs(PREVIEW_PROGRESS_IMMEDIATE_BYTES + 1)).toBe(0)
    expect(previewProgressRevealDelayMs('20971520')).toBe(0)
  })

  it('keeps the anti-flicker delay for small files and unknown sizes', () => {
    expect(previewProgressRevealDelayMs(PREVIEW_PROGRESS_IMMEDIATE_BYTES - 1)).toBe(PREVIEW_PROGRESS_REVEAL_DELAY_MS)
    expect(previewProgressRevealDelayMs(12)).toBe(PREVIEW_PROGRESS_REVEAL_DELAY_MS)
    expect(previewProgressRevealDelayMs(undefined)).toBe(PREVIEW_PROGRESS_REVEAL_DELAY_MS)
    expect(previewProgressRevealDelayMs(0)).toBe(PREVIEW_PROGRESS_REVEAL_DELAY_MS)
  })

  it('the threshold is a few hundred KB, not megabytes', () => {
    // 阈值太高会让「比较大一些的文件」仍然看不到进度条；太低又会让小文件闪条子
    expect(PREVIEW_PROGRESS_IMMEDIATE_BYTES).toBeGreaterThanOrEqual(64 * 1024)
    expect(PREVIEW_PROGRESS_IMMEDIATE_BYTES).toBeLessThanOrEqual(2 * 1024 * 1024)
  })
})

describe('previewProgressTotalBytes', () => {
  it('prefers Content-Length over the listed size', () => {
    expect(previewProgressTotalBytes(4096, 9999)).toBe(4096)
  })

  it('falls back to the listed size when the response has no Content-Length', () => {
    // 远端环境隧道就是这种情况：没有分母就只能跑 indeterminate 动画
    expect(previewProgressTotalBytes(0, 4096)).toBe(4096)
    expect(previewProgressTotalBytes('', 4096)).toBe(4096)
  })

  it('stays 0 when nothing is known', () => {
    expect(previewProgressTotalBytes(0, 0)).toBe(0)
    expect(previewProgressTotalBytes(undefined, undefined)).toBe(0)
  })
})

describe('previewProgressCompletedReceived', () => {
  it('fills a known-total bar to 100% instead of stopping mid-way', () => {
    expect(previewProgressCompletedReceived(900, 1024)).toBe(1024)
    // 服务端多发一点也不能让进度条溢出
    expect(previewProgressCompletedReceived(1200, 1024)).toBe(1024)
  })

  it('leaves an unknown-total bar alone (indeterminate)', () => {
    expect(previewProgressCompletedReceived(700, 0)).toBe(700)
    expect(previewProgressCompletedReceived(0, 0)).toBe(0)
  })

  it('never returns a negative count', () => {
    expect(previewProgressCompletedReceived(-5, 0)).toBe(0)
  })
})

describe('fade duration is paired with the component animation', () => {
  it('DownloadProgress fades out for exactly PREVIEW_PROGRESS_DONE_MS', () => {
    // 调用方在 DONE_MS 后卸载条子；组件里的动画时长改了就会「先消失后卸载」或反之
    const css = readFileSync(join(__dirname, '..', 'components', 'chat', 'DownloadProgress.svelte'), 'utf8')
    expect(css).toContain(`animation: download-progress-done ${PREVIEW_PROGRESS_DONE_MS}ms`)
    expect(css).toContain('@keyframes download-progress-done')
    expect(css).toMatch(/\.download-progress\.done\b/)
  })
})
