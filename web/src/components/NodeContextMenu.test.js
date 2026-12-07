// @vitest-environment jsdom
/**
 * NodeContextMenu（侧栏三个节点右键菜单共用的外壳）的 DOM / 事件 / 编译 CSS 测试。
 *
 * 拆分前这三段 markup 与那几条 scoped 规则都在 Sidebar.svelte 里；抽组件容易在两个地方
 * 出错：① DOM 结构或 role 变了（键盘/读屏行为坏掉）；② scoped 样式没跟着搬，菜单变成
 * 「裸列表」——后者在没有浏览器的环境里最容易静默发生，所以这里同时断言：
 *   - 结构：div[role=menu][tabindex=-1] + 每项 button[role=menuitem] + .menu-emoji 图标；
 *   - 定位：style 里的 left/top 原样落到内联样式（fixed 渲染在 sidebar 外，靠的就是它）；
 *   - 事件：点条目只触发该条目的 handler；点容器不冒泡到 window（window 上的 closeMenu 守卫）；
 *   - danger 变体只打在标了 danger 的项上；
 *   - 编译后的 scoped CSS 里，四条规则的声明与拆分前逐字一致，且渲染出的元素带着
 *     同一条规则用的那个作用域哈希类（证明样式真的还能命中）。
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { mount, unmount, flushSync } from 'svelte'
import { readFileSync } from 'node:fs'
import { compile } from 'svelte/compiler'
import NodeContextMenu from './NodeContextMenu.svelte'

const SRC = 'src/components/NodeContextMenu.svelte'

/** 拆分前（Sidebar.svelte 的 <style> 里）这几条规则的声明，逐字照抄，用来做前后比对 */
const PRE_SPLIT_DECLARATIONS = {
  '.menu-emoji': 'display:inline-flex;align-items:center;justify-content:center;width:14px;color:#fff;',
  '.terminal-node-menu': 'position:fixed;z-index:1200;min-width:160px;background:var(--bg);border:1px solid var(--border);border-radius:8px;box-shadow:0 6px 24px rgba(0, 0, 0, 0.25);padding:4px;display:flex;flex-direction:column;gap:2px;',
  '.terminal-node-menu-item': 'display:flex;align-items:center;gap:8px;padding:7px 10px;border:none;background:transparent;color:var(--text-secondary);border-radius:6px;font-size:0.82rem;text-align:left;cursor:pointer;',
  '.terminal-node-menu-item:hover': 'background:var(--border);color:var(--text);',
  '.terminal-node-menu-item.danger': 'color:#c0392b;',
  '.terminal-node-menu-item.danger:hover': 'background:rgba(192, 57, 43, 0.12);',
}

/** 编译 scoped CSS，去掉 @layer 包裹与空白，返回「选择器 → 声明」和组件的作用域哈希 */
async function compiledRules(file) {
  const { css } = await compile(readFileSync(file, 'utf8'), { filename: file })
  const hashes = new Set([...css.code.matchAll(/svelte-([a-z0-9]+)/g)].map((m) => m[1]))
  const code = css.code.replace(/@layer[^{]*\{/g, '').replace(/\.svelte-[a-z0-9]+/g, '')
  const rules = {}
  const re = /([^{}]+)\{([^{}]*)\}/g
  let m
  while ((m = re.exec(code))) {
    const sel = m[1].split('\n').map((s) => s.trim()).filter((s) => s && !s.startsWith('/*')).join(' ').replace(/\s+/g, ' ')
    if (!sel) continue
    rules[sel] = m[2].replace(/\s+/g, ' ').replace(/ \B;/g, ';').trim()
  }
  return { rules, hashes: [...hashes], raw: css.code }
}

const norm = (text) => text.replace(/\s+/g, '').replace(/;$/, '')

let component = null
let host = null

function render(props) {
  host = document.createElement('div')
  document.body.appendChild(host)
  component = mount(NodeContextMenu, { target: host, props })
  flushSync()
}

function cleanup() {
  if (component) unmount(component)
  component = null
  host?.remove()
  host = null
  document.body.innerHTML = ''
}

beforeEach(() => cleanup())
afterEach(() => cleanup())

const items = (handlers) => [
  { key: 'new', emoji: '🖥️', label: '新建子终端', onrun: handlers.new },
  { key: 'edit', emoji: '✏️', label: '编辑', onrun: handlers.edit },
  { key: 'delete', emoji: '🗑️', label: '删除', danger: true, onrun: handlers.remove },
]

describe('NodeContextMenu 结构与定位', () => {
  it('菜单外壳：role=menu、tabindex=-1、内联 left/top 原样落到 style', () => {
    const handlers = { new: vi.fn(), edit: vi.fn(), remove: vi.fn() }
    render({ x: 137, y: 421, items: items(handlers) })
    const menu = host.querySelector('div[role="menu"]')
    expect(menu).toBeTruthy()
    expect(menu.getAttribute('tabindex')).toBe('-1')
    expect(menu.className).toContain('terminal-node-menu')
    expect(menu.style.left).toBe('137px')   // fixed 渲染在 sidebar 外，靠的就是这两个内联值
    expect(menu.style.top).toBe('421px')
    expect(host.querySelectorAll('button[role="menuitem"]').length).toBe(3)
  })

  it('条目：图标在 .menu-emoji 里，文案紧随其后，danger 只标在标了 danger 的项上', () => {
    const handlers = { new: vi.fn(), edit: vi.fn(), remove: vi.fn() }
    render({ x: 0, y: 0, items: items(handlers) })
    const buttons = [...host.querySelectorAll('button[role="menuitem"]')]
    expect(buttons.map((b) => b.textContent.trim())).toEqual(['🖥️新建子终端', '✏️编辑', '🗑️删除'])
    expect(buttons.map((b) => b.querySelector('.menu-emoji')?.textContent)).toEqual(['🖥️', '✏️', '🗑️'])
    expect(buttons.map((b) => b.className.includes('danger'))).toEqual([false, false, true])
    expect(buttons.every((b) => b.className.includes('terminal-node-menu-item'))).toBe(true)
  })

  it('items 为空时外壳仍然存在（与拆分前 {#if xxxMenu} 只控制外壳是否出现一致）', () => {
    render({ x: 5, y: 6, items: [] })
    expect(host.querySelectorAll('[role="menu"]').length).toBe(1)
    expect(host.querySelectorAll('button[role="menuitem"]').length).toBe(0)
  })
})

describe('NodeContextMenu 事件', () => {
  it('点某一条目只触发该条目的 handler，各一次', () => {
    const handlers = { new: vi.fn(), edit: vi.fn(), remove: vi.fn() }
    render({ x: 0, y: 0, items: items(handlers) })
    const [a, , c] = [...host.querySelectorAll('button[role="menuitem"]')]
    c.click()
    a.click()
    flushSync()
    expect(handlers.remove).toHaveBeenCalledTimes(1)
    expect(handlers.new).toHaveBeenCalledTimes(1)
    expect(handlers.edit).not.toHaveBeenCalled()
  })

  it('点容器本身不冒泡到 window（window 上的 closeMenu 不能被误触发）', () => {
    const handlers = { new: vi.fn(), edit: vi.fn(), remove: vi.fn() }
    const onWindowClick = vi.fn()
    window.addEventListener('click', onWindowClick)
    render({ x: 0, y: 0, items: items(handlers) })
    host.querySelector('div[role="menu"]').click()
    flushSync()
    window.removeEventListener('click', onWindowClick)
    expect(onWindowClick).not.toHaveBeenCalled()
  })

  it('点条目同样不外泄到 window，且 handler 收到点击事件对象', () => {
    const seen = []
    const onWindowClick = vi.fn()
    window.addEventListener('click', onWindowClick)
    render({
      x: 0,
      y: 0,
      items: [{ key: 'k', emoji: '✨', label: 'L', onrun: (e) => seen.push(e.type) }],
    })
    host.querySelector('button[role="menuitem"]').click()
    flushSync()
    window.removeEventListener('click', onWindowClick)
    expect(seen).toEqual(['click'])
    expect(onWindowClick).not.toHaveBeenCalled()
  })

  it('条目完全由 items 决定：换一份清单，条目数、文案、handler 都跟着换', () => {
    const handlers = { new: vi.fn(), edit: vi.fn(), remove: vi.fn() }
    render({ x: 0, y: 0, items: items(handlers) })
    expect(host.querySelectorAll('button[role="menuitem"]').length).toBe(3)
    cleanup()
    const second = vi.fn()
    render({ x: 0, y: 0, items: [{ key: 'k', emoji: '✨', label: '新条目', onrun: second }] })
    const buttons = [...host.querySelectorAll('button[role="menuitem"]')]
    expect(buttons.length).toBe(1)
    expect(buttons[0].textContent.trim()).toBe('✨新条目')
    buttons[0].click()
    flushSync()
    expect(second).toHaveBeenCalledTimes(1)
    expect(handlers.new).not.toHaveBeenCalled()
    expect(handlers.remove).not.toHaveBeenCalled()
  })
})

describe('NodeContextMenu 的 scoped CSS 迁移', () => {
  it('编译后的声明与拆分前逐字一致（只换了宿主文件，样式值没动）', async () => {
    const { rules } = await compiledRules(SRC)
    for (const [sel, expected] of Object.entries(PRE_SPLIT_DECLARATIONS)) {
      expect(rules[sel], `缺少规则 ${sel}`).toBeTruthy()
      expect(norm(rules[sel])).toBe(norm(expected))
    }
  })

  it('渲染出的元素带上了规则所用的作用域哈希类（样式确实还能命中）', async () => {
    const { raw } = await compiledRules(SRC)
    const hash = [...raw.matchAll(/\.svelte-([a-z0-9]+)/g)][0][1]
    const handlers = { new: vi.fn(), edit: vi.fn(), remove: vi.fn() }
    render({ x: 1, y: 2, items: items(handlers) })
    const menu = host.querySelector('.terminal-node-menu')
    const item = host.querySelector('.terminal-node-menu-item')
    const emoji = host.querySelector('.menu-emoji')
    for (const el of [menu, item, emoji]) {
      expect(el.className.split(' ')).toContain(`svelte-${hash}`)
    }
  })

  it('Sidebar 里不再残留这些规则（样式不会双份）', () => {
    const sidebar = readFileSync('src/components/Sidebar.svelte', 'utf8')
    const style = sidebar.slice(sidebar.lastIndexOf('<style>'))
    for (const sel of ['.terminal-node-menu', '.terminal-node-menu-item']) {
      expect(style).not.toContain(`${sel} {`)
      expect(style).not.toContain(`${sel}:hover`)
    }
  })
})
