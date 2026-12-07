/**
 * 审计 FE-01：长按“按压高亮”的状态必须是响应式的。
 *
 * WorkspaceFileManager 的既有测试都是守源码手法（见 previewProgress / jsonFoldPreview：
 * jsdom 不会替我们跑真实的触摸与 500ms 定时器）。这里锁住响应式契约本身：
 *   - 模板要读的长按状态必须用 $state 声明（普通 let 在 Svelte 5 下模板不跟随更新，
 *     这正是 FE-01：长按时目标项不高亮，编译期只有 non_reactive_update 告警）；
 *   - 高亮样式（.long-pressing）仍然挂在模板上，不是被顺手删掉的死样式。
 * 真实长按交互没有在浏览器里验证过，报告里也按“未做浏览器验证”记录。
 */
import { describe, it, expect } from 'vitest'
import { readFileSync } from 'node:fs'
import { join } from 'node:path'

const fmSrc = readFileSync(join(__dirname, 'WorkspaceFileManager.svelte'), 'utf8')

describe('WorkspaceFileManager 长按状态响应式（FE-01）', () => {
  it('模板要读的长按状态用 $state 声明', () => {
    expect(fmSrc).toMatch(/let longPressInfo = \$state\(null\)/)
    expect(fmSrc).toMatch(/let longPressActive = \$state\(false\)/)
  })

  it('模板确实按这两个状态打 class:long-pressing，样式也还在', () => {
    expect(fmSrc).toContain('class:long-pressing={longPressActive && longPressInfo?.file === file}')
    expect(fmSrc).toMatch(/\.file-item\.long-pressing,/)
  })

  it('只在脚本内部用的定时器/吞 click 标志保持普通 let（不做多余的响应式）', () => {
    expect(fmSrc).toMatch(/let longPressTimer = null/)
    expect(fmSrc).toMatch(/let longPressFired = false/)
    expect(fmSrc).not.toMatch(/let longPressTimer = \$state/)
    expect(fmSrc).not.toMatch(/let longPressFired = \$state/)
  })
})
