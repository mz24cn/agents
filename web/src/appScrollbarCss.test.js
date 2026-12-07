/**
 * 审计 D2 的去重守卫：`.page-content` 的滚动条样式只允许存在于 app.css 一处。
 *
 * 为什么用源码守卫而不是挂载测试：这条约束的本质是「不要又在某个页面的 <style> 里
 * 复制第五遍」，jsdom 不实现 ::-webkit-scrollbar，挂载测试看不到它。仓库里同类守卫
 * （preview-progress / historyFold / jsonFoldPreview）也是同一手法。
 */
import { describe, it, expect } from 'vitest'
import { readFileSync } from 'node:fs'
import { fileURLToPath } from 'node:url'
import { dirname, join } from 'node:path'

const ROOT = join(dirname(fileURLToPath(import.meta.url)), '..')   // web/
const SRC = join(ROOT, 'src')
const APP_CSS = join(SRC, 'app.css')

// 这 5 条是 6 个管理页里曾经逐字节重复的部分（取值完全一致才允许上收）
const SHARED = [
  '.page-content::-webkit-scrollbar',
  '.page-content::-webkit-scrollbar-track',
  '.page-content::-webkit-scrollbar-thumb',
  '.page-content:hover::-webkit-scrollbar-thumb',
  '.page-content:hover::-webkit-scrollbar-thumb:hover',
]

const PAGES = [
  'components/agents/AgentsPage.svelte',
  'components/env/EnvPage.svelte',
  'components/models/ModelsPage.svelte',
  'components/prompts/PromptsPage.svelte',
  'components/setup/AuthSettingsPage.svelte',
  'components/tools/ToolsPage.svelte',
]

function styleBlock(path) {
  const src = readFileSync(join(SRC, path), 'utf-8')
  const start = src.indexOf('<style>')
  if (start === -1) return ''
  return src.slice(start, src.indexOf('</style>', start))
}

function ruleCount(text, selector) {
  // 只数「选择器开头就是它」的规则，避免 :hover / ::-webkit-scrollbar-thumb 之类的包含关系误判
  const escaped = selector.replace(/[.*+?^${}()|[\]\\:]/g, '\\$&')
  const re = new RegExp(`(^|[}\\s])${escaped}\\s*[,{]`, 'gm')
  return (text.match(re) || []).length
}

describe('管理页滚动条样式（审计 D2）', () => {
  it('app.css 里这 5 条各存在一次', () => {
    const css = readFileSync(APP_CSS, 'utf-8')
    for (const sel of SHARED) {
      expect(ruleCount(css, sel), `app.css 应有 1 条 ${sel}`).toBe(1)
    }
  })

  it('6 个管理页不再各自复制这 5 条', () => {
    for (const page of PAGES) {
      const style = styleBlock(page)
      for (const sel of SHARED) {
        expect(ruleCount(style, sel), `${page} 不该再定义 ${sel}`).toBe(0)
      }
    }
  })

  it('每页仍然自己拥有 .page-content 基础规则（各页 padding 不同，故意不合并）', () => {
    for (const page of PAGES) {
      const style = styleBlock(page)
      const hasBase = /(^|\})\s*\.page-content\s*\{/.test(style)
      expect(hasBase, `${page} 应保留自己的 .page-content 基础样式`).toBe(true)
    }
  })
})
