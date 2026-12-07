// 审计 D1（管理页按钮/错误条样式）的状态守护测试。
//
// 为什么要测这个：R1 把 D2（`.page-content` 滚动条五条规则）上收到 app.css 时，
// 顺手在 app.css 里留了一句「按钮类没有一起上收，因为 EnvPage/AuthSettingsPage 取值不同」。
// 那句话当时是**定性**的。这里把它变成**可核对**的：逐个 selector 把 6 个管理页 + ChatPage
// 的规则体规范化后分组，钉住「哪些页面之间逐字节相同、哪些是真的不同」。
//
// 结论（也是不上收的理由）：
//   - 这四个类名在「定义者集合 == 使用者集合」上闭环（没有一个页面只用不定义），
//     所以上收不会漏到别的组件；
//   - 但每个页面写的都是**局部子集**（AuthSettingsPage 的 `.btn-sm` 只有 padding/font-size、
//     `.btn-secondary` 只有 background），按钮上又常同时挂两个类（`btn-sm btn-danger`）。
//     上收成全局单层规则后，页面作用域规则（0,2,0）与全局规则（0,1,0）的特异度关系改变，
//     「页面没写的那一条声明」会从「无」变成「全局值」，border/字体大小都可能变；
//   - 所以「同值就复用」在这四个类上不是一次纯文本搬移，需要一次逐页视觉核对才能做。
//     本测试钉住分组，改动这四组任意一处都会红，作为下批做视觉核对时的基线。
import { describe, it, expect } from 'vitest'
import { readFileSync } from 'node:fs'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'

const SRC = join(fileURLToPath(import.meta.url), '..') // web/src

const PAGES = [
  'components/agents/AgentsPage.svelte',
  'components/prompts/PromptsPage.svelte',
  'components/models/ModelsPage.svelte',
  'components/tools/ToolsPage.svelte',
  'components/env/EnvPage.svelte',
  'components/setup/AuthSettingsPage.svelte',
  'components/chat/ChatPage.svelte',
]

// 一个 selector 在各页面 `<style>` 里的规范化规则体（去空白后）。
function bodiesFor(selector) {
  const out = new Map()
  for (const rel of PAGES) {
    const text = readFileSync(join(SRC, rel), 'utf8')
    const style = /<style[^>]*>([\s\S]*?)<\/style>/.exec(text)
    if (!style) continue
    const re = new RegExp(`(^|\\n)\\s*(${selector.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')}[^{}\\n]*)\\{([^}]*)\\}`, 'g')
    for (const m of style[1].matchAll(re)) {
      const sel = m[2].trim()
      if (sel !== selector) continue
      out.set(rel.split('/').pop(), m[3].trim().replace(/\s+/g, ' '))
      break
    }
  }
  return out
}

function groups(selector) {
  const map = new Map()
  for (const [page, body] of bodiesFor(selector)) {
    if (!map.has(body)) map.set(body, [])
    map.get(body).push(page)
  }
  return [...map.entries()].map(([body, pages]) => ({ body, pages: pages.sort() })).sort((a, b) => a.body.length - b.body.length)
}

describe('D1：四个按钮/错误条类只在管理页内部闭环（上收不漏到别的组件）', () => {
  for (const cls of ['.btn-sm', '.btn-secondary', '.btn-danger', '.error-msg']) {
    it(`${cls} 的定义者与使用者集合相同`, () => {
      const defined = new Set()
      const used = new Set()
      for (const rel of [...PAGES]) {
        const text = readFileSync(join(SRC, rel), 'utf8')
        const style = /<style[^>]*>([\s\S]*?)<\/style>/.exec(text)
        const markup = style ? text.slice(0, style.index) : text
        const bare = cls.slice(1)
        if (new RegExp(`(^|\\n)\\s*\\${cls}(?::hover)?[^{}\\n]*\\{`).test(style ? style[1] : '')) defined.add(rel)
        if (new RegExp(`class="[^"]*\\b${bare}\\b`).test(markup)) used.add(rel)
      }
      expect([...used].sort(), `${cls} 的使用者`).toEqual([...defined].sort())
      expect(defined.size, `${cls} 至少仍被 5 个页面定义（去重前基线）`).toBeGreaterThanOrEqual(5)
    })
  }
})

describe('D1：取值分组（哪些是真同值、哪些是真差异）', () => {
  it('.btn-danger / .btn-danger:hover / .btn-sm:hover：5 个管理页逐字节相同，AuthSettingsPage 不同', () => {
    for (const sel of ['.btn-danger', '.btn-danger:hover', '.btn-sm:hover']) {
      const g = groups(sel)
      const shared = g.find(x => x.pages.length >= 5)
      expect(shared, `${sel} 应有一条被 5 页共用的规则`).toBeTruthy()
      expect(shared.pages).toEqual([
        'AgentsPage.svelte', 'EnvPage.svelte', 'ModelsPage.svelte', 'PromptsPage.svelte', 'ToolsPage.svelte',
      ])
    }
    // AuthSettingsPage 的 .btn-danger 用的是 border-color 而不是 border:none —— 真差异，不能并
    expect(groups('.btn-danger').some(x => x.pages.includes('AuthSettingsPage.svelte') && x.body.includes('border-color'))).toBe(true)
  })

  it('.btn-secondary：Agents/Prompts/Models 同值；Env 多 border-radius；ChatPage 是另一套配色', () => {
    const g = groups('.btn-secondary')
    const trio = g.find(x => x.pages.join() === ['AgentsPage.svelte', 'ModelsPage.svelte', 'PromptsPage.svelte'].join())
    expect(trio, 'Agents/Prompts/Models 三者应逐字节相同').toBeTruthy()
    const env = g.find(x => x.pages.includes('EnvPage.svelte'))
    expect(env.body).toContain('border-radius')
    const chat = g.find(x => x.pages.includes('ChatPage.svelte'))
    expect(chat.body).toBe('background: var(--bg); color: var(--text); border: 1px solid var(--border);')
  })

  it('.error-msg：Agents/Prompts/Models/Tools 同值；Env 的 margin 不同；AuthSettings 只写了一部分', () => {
    const g = groups('.error-msg')
    const quad = g.find(x => x.pages.length === 4)
    expect(quad.pages).toEqual(['AgentsPage.svelte', 'ModelsPage.svelte', 'PromptsPage.svelte', 'ToolsPage.svelte'])
    const env = g.find(x => x.pages.includes('EnvPage.svelte'))
    expect(env.body).not.toBe(quad.body)
    const auth = g.find(x => x.pages.includes('AuthSettingsPage.svelte'))
    expect(auth.body).toBe('background: var(--danger); color: #fff;') // 局部子集：上收会补出它没写的声明
  })

  it('.btn-sm 分成两档（padding/字号不同），AuthSettings 只写 padding/字号', () => {
    const g = groups('.btn-sm')
    expect(g.length, '.btn-sm 至少三种取值').toBeGreaterThanOrEqual(3)
    const bodies = g.map(x => x.body)
    expect(bodies.filter(b => b.startsWith('padding: 4px 12px')).length).toBe(2) // Agents/Prompts 与 Models/Tools/Env 是两档
    const auth = g.find(x => x.pages.includes('AuthSettingsPage.svelte'))
    expect(auth.body).toMatch(/^padding: 4px 10px; font-size: 0.8rem;$/)
  })
})

describe('D2：上收到的那一份仍在（对照），且注释仍写明按钮类没上收的理由', () => {
  const appCss = readFileSync(join(SRC, 'app.css'), 'utf8')
  it('.page-content 滚动条五条规则在 app.css', () => {
    for (const sel of [
      '.page-content::-webkit-scrollbar {',
      '.page-content::-webkit-scrollbar-track {',
      '.page-content::-webkit-scrollbar-thumb {',
      '.page-content:hover::-webkit-scrollbar-thumb',
    ]) {
      expect(appCss, `app.css 应含 ${sel}`).toContain(sel)
    }
  })
  it('app.css 的「按钮类没有一起上收」说明仍在，且写的是取值不同这一理由', () => {
    expect(appCss).toMatch(/按钮类[\s\S]{0,120}没有一起上收/)
    expect(appCss).toMatch(/取值不同/)
  })
})
