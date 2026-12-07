// 预览进度条的接线防断线测试（守源文件，手法同 MessageBubble.mobileFullscreen.test.js：
// jsdom 不会替我们跑真实的 fetch/定时器；真实行为在 src/lib/workspace-preview.test.js）。
//
// 2026-01 预览子系统拆到 lib/workspace-preview.svelte.js 之后，取数与进度状态在模块里，
// 组件只留渲染接线 —— 所以前四条守模块，最后一条守组件模板。
//
// 要守住的行为：
//   - 大文件（体积达到阈值）一打开就显示进度条，不等 500ms；
//   - 小文件仍由定时器延迟露面 → 秒开的不出现进度条（反闪烁）；
//   - 露过面的条子收尾时补满 + 淡出（done 阶段），不「闪一下就没了」；失败/取消则直接收走；
//   - 没有 Content-Length 时用列目录的 size 当百分比分母；
//   - 每个延迟回调都重校验 token（陈旧下载不得把条子复活），且卸载后一律不写状态。
import { describe, it, expect } from 'vitest'
import { readFileSync } from 'node:fs'
import { join } from 'node:path'

const previewSrc = readFileSync(join(__dirname, '../../lib/workspace-preview.svelte.js'), 'utf8')
const fmSrc = readFileSync(join(__dirname, 'WorkspaceFileManager.svelte'), 'utf8')

describe('workspace preview progress wiring', () => {
  it('uses the shared reveal policy', () => {
    expect(previewSrc).toContain('previewProgressRevealDelayMs(file.size)')
    expect(previewSrc).toContain('state.download.visible = revealDelayMs <= 0')
    // 小文件那条分支仍然要起延迟定时器
    expect(previewSrc).toContain('}, revealDelayMs)')
  })

  it('seeds the percentage denominator from the listed size', () => {
    expect(previewSrc).toContain('state.download.total = normalizeByteSize(file.size)')
    expect(previewSrc).toContain('previewProgressTotalBytes(total, file.size)')
  })

  it('runs a done phase (fill + fade) for a bar that was actually shown', () => {
    expect(previewSrc).toContain('previewProgressCompletedReceived(state.download.received, state.download.total)')
    expect(previewSrc).toContain('state.download.done = true')
    expect(previewSrc).toMatch(/setTimeout\(\(\) => \{[\s\S]*?\}, PREVIEW_PROGRESS_DONE_MS\)/)
    expect(previewSrc).toContain('if (state.download.visible && !failed)')
    // 组件把 done 透传给条子，并在预览顶部渲染
    expect(fmSrc).toContain('done={previewDownload.done}')
  })

  it('cancels timers and the done phase when the download is cancelled', () => {
    const cancelBody = previewSrc.slice(
      previewSrc.indexOf('function cancelStale()'),
      previewSrc.indexOf('async function download(')
    )
    expect(cancelBody).toContain('clearTimers()')
    const timerBody = previewSrc.slice(
      previewSrc.indexOf('function clearTimers()'),
      previewSrc.indexOf('function clearObjectUrl()')
    )
    expect(timerBody).toContain('clearTimeout(hideTimer)')
    expect(timerBody).toContain('clearTimeout(revealTimer)')
    expect(cancelBody).toContain('state.download.done = false')
    expect(cancelBody).toContain('state.download.token += 1')
    // 卸载走的是同一条收回路径（destroy = cancelStale + clearObjectUrl），组件必须调用它
    expect(fmSrc).toContain('preview.destroy()')
  })

  it('re-checks the token in every delayed callback and after unmount', () => {
    // reveal / done-hide 两个延迟回调都过 isCurrent
    expect(previewSrc).toMatch(/if \(state\.download\.loading && isCurrent\(token\)\) state\.download\.visible = true/)
    expect(previewSrc).toMatch(/hideTimer = setTimeout\(\(\) => \{[\s\S]*?if \(!isCurrent\(token\)\) return/)
    // isCurrent = token 未变 且 未卸载：卸载后在途回调不得写 $state
    expect(previewSrc).toContain('const isCurrent = (token) => !destroyed && state.download.token === token')
  })
})
