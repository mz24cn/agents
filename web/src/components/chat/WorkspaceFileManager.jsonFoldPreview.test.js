// 文件预览里「长 JSON 值可折叠」与「行号对齐」这对组合的防断线测试。
//
// 背景：折叠markup 由 lib/highlight.js 生成（<details class="hl-json-expand">），而预览是
// 「一行源码 = 一个 .code-line 网格行」。两段都缺了就会出问题：
//   - 少了 highlightJson 的匹配器 → 预览里折叠消失（曾经就被 highlightByLines 的通用
//     规则路径顺带丢掉过，着色照旧所以没人察觉）；
//   - 少了 .code-line-body .hl-json-expand 那两条 scoped 样式 → 收起的 details 会撑出
//     一条空白行，或展开时把后面的行号顶歪。
// jsdom 不会注入 Svelte scoped 样式，所以这里守源文件（与
// MessageBubble.mobileFullscreen.test.js、MessageList.historyFold.test.js 同一手法）。
import { describe, it, expect } from 'vitest'
import { readFileSync } from 'node:fs'
import { join } from 'node:path'
import { highlightByLines } from '../../lib/highlight.js'

const fmSrc = readFileSync(join(__dirname, 'WorkspaceFileManager.svelte'), 'utf8')
const appCss = readFileSync(join(__dirname, '..', '..', 'app.css'), 'utf8')

describe('WorkspaceFileManager JSON preview folding wiring', () => {
  it('feeds the code preview through the line-splitting highlighter (the JSON matcher path)', () => {
    expect(fmSrc).toContain('renderCodeWithLines(highlightByLines(content, lang))')
    // 旧的逐行 highlight() 会把跨行 token 拆散，也拿不到 JSON 折叠；不该回来
    expect(fmSrc).not.toMatch(/lines\.map\(\s*l\s*=>\s*highlight\(/)
  })

  it('keeps the row-alignment contract for closed and open folds', () => {
    expect(fmSrc).toContain(
      '.text-preview :global(.code-line-body .hl-json-expand:not([open]) > .hl-json-expand-full)'
    )
    expect(fmSrc).toMatch(
      /\.text-preview :global\(\.code-line-body \.hl-json-expand:not\(\[open\]\) > \.hl-json-expand-full\)\s*\{\s*display: none !important;/
    )
    expect(fmSrc).toMatch(
      /\.text-preview :global\(\.code-line-body \.hl-json-expand\[open\] > \.hl-json-expand-full\)\s*\{\s*white-space: pre-wrap;/
    )
    // 行号与代码同一网格行：折叠展开只能撑高本行
    expect(fmSrc).toContain('<div class="code-line"><span class="line-number">')
  })

  it('keeps the global fold styles that make the box behave inline', () => {
    expect(appCss).toMatch(/\.hl-json-expand \{\s*display: inline;/)
    expect(appCss).toMatch(/\.hl-json-expand:not\(\[open\]\) > \.hl-json-expand-full \{\s*display: none !important;/)
  })

  it('still expands a collapsed value when preview search lands inside it', () => {
    expect(fmSrc).toContain("closest('.hl-json-expand-full')")
    expect(fmSrc).toContain("closest('details.hl-json-expand')")
  })

  it('actually produces folds for the previewed file, one per source line', () => {
    const content = JSON.stringify({ text: 'x'.repeat(101), list: ['y'.repeat(101)] }, null, 2)
    const lines = highlightByLines(content, 'json')
    expect(lines).toHaveLength(content.split('\n').length)
    expect((lines[1].match(/<details/g) || [])).toHaveLength(1)
    expect(lines[1]).not.toContain('\n')
    // 折叠不能把下一行的缩进吞掉，否则行号与源码错位
    expect(lines[2].startsWith('  ')).toBe(true)
    expect(lines[content.split('\n').length - 1]).toBe('}')
  })
})
