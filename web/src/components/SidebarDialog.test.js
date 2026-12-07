// @vitest-environment jsdom
/**
 * SidebarDialog（侧栏节点对话框外壳：标签重命名 / 新建·编辑子终端共用）的 DOM / 事件 /
 * 编译 CSS 测试。字段（一两个输入框、占位符、Enter/Escape 绑哪个提交函数）由调用方用
 * snippet 传入，所以「字段行为」在 Sidebar 的菜单测试里覆盖（Sidebar.labelMenu.test.js），
 * 这里只钉住外壳：
 *   - 遮罩 role=presentation、面板 role=dialog + aria-modal + tabindex=-1（可被程序聚焦）；
 *   - 顺序：标题 → 字段(snippet) → 错误行 → 按钮，错误行只在有错误时出现；
 *   - 点遮罩 = 关闭；点面板本身不关闭（防冒泡守卫）；确定走 onSubmit；
 *   - busy / confirmDisabled 时按钮 disabled（busy 时两个都禁，原语义）；
 *   - 搬到本文件的 scoped 规则声明与拆分前逐字一致，且渲染元素带同一个作用域哈希类；
 *   - 留在 Sidebar 的字段/说明规则没有跟着搬走（搬走就会丢样式）。
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { mount, unmount, flushSync } from 'svelte'
import { readFileSync } from 'node:fs'
import { compile } from 'svelte/compiler'
import SidebarDialog from './SidebarDialog.svelte'

const SRC = 'src/components/SidebarDialog.svelte'

/** 拆分前在 Sidebar.svelte 的 <style> 里、这次跟着 markup 搬到本文件的那几条规则 */
const MOVED_TO_DIALOG = {
  '.terminal-layer-backdrop': 'position:fixed;inset:0;z-index:1300;background:rgba(0, 0, 0, 0.4);display:flex;align-items:center;justify-content:center;',
  '.terminal-layer-dialog': 'width:min(460px, calc(100vw - 40px));background:var(--bg);border:1px solid var(--border);border-radius:10px;padding:16px;display:flex;flex-direction:column;gap:12px;box-shadow:0 12px 40px rgba(0, 0, 0, 0.35);',
  '.terminal-layer-title': 'font-weight:600;color:var(--text);font-size:0.95rem;',
  '.terminal-layer-error': 'color:#c0392b;font-size:0.8rem;',
  '.terminal-layer-actions': 'display:flex;justify-content:flex-end;gap:8px;',
  '.terminal-layer-btn': 'padding:7px 14px;border:1px solid var(--border);border-radius:6px;background:transparent;color:var(--text-secondary);font-size:0.82rem;cursor:pointer;',
  '.terminal-layer-btn.primary': 'background:var(--primary);border-color:var(--primary);color:#fff;',
  '.terminal-layer-btn:disabled': 'opacity:0.6;cursor:default;',
}
/** 字段与说明的 markup 是在调用方写的 snippet，规则必须留在 Sidebar */
const STAYS_IN_SIDEBAR = {
  '.terminal-layer-field': 'display:flex;flex-direction:column;gap:4px;font-size:0.8rem;color:var(--text-secondary);',
  '.terminal-layer-hint': 'color:var(--text-secondary);font-size:0.75rem;line-height:1.45;',
}

async function compiledRules(file) {
  const { css } = await compile(readFileSync(file, 'utf8'), { filename: file })
  const code = css.code.replace(/@layer[^{]*\{/g, '').replace(/\.svelte-[a-z0-9]+/g, '')
  const rules = {}
  const re = /([^{}]+)\{([^{}]*)\}/g
  let m
  while ((m = re.exec(code))) {
    const sel = m[1].split('\n').map((s) => s.trim()).filter((s) => s && !s.startsWith('/*')).join(' ').replace(/\s+/g, ' ')
    if (!sel) continue
    rules[sel] = m[2].replace(/\s+/g, ' ').trim()
  }
  return { rules, raw: css.code }
}
const norm = (text) => text.replace(/\s+/g, '').replace(/;$/, '')

let component = null
let host = null
function render(props) {
  host = document.createElement('div')
  document.body.appendChild(host)
  component = mount(SidebarDialog, { target: host, props })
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

const btns = () => [...host.querySelectorAll('.terminal-layer-actions button')]

describe('SidebarDialog 结构与文案', () => {
  it('遮罩 + 真 dialog：role/aria-modal/tabindex 齐备，标题取 props', () => {
    render({ title: '重命名标签 —— alpha', onClose: vi.fn(), onSubmit: vi.fn() })
    const backdrop = host.querySelector('[role="presentation"]')
    const panel = host.querySelector('[role="dialog"]')
    expect(backdrop).toBeTruthy()
    expect(panel.getAttribute('aria-modal')).toBe('true')
    expect(panel.getAttribute('tabindex')).toBe('-1')
    expect(panel.className).toContain('terminal-layer-dialog')
    expect(host.querySelector('.terminal-layer-title').textContent).toBe('重命名标签 —— alpha')
  })

  it('按钮用 i18n 的「取消 / 确定」，确定带 primary 变体', () => {
    render({ title: 'T', onClose: vi.fn(), onSubmit: vi.fn() })
    const [cancel, confirm] = btns()
    expect(btns().length).toBe(2)
    expect(cancel.className).toContain('terminal-layer-btn')
    expect(confirm.className).toContain('primary')
    expect(cancel.textContent.trim()).toBeTruthy()
    expect(confirm.textContent.trim()).toBeTruthy()
  })

  it('错误行只在有错误时出现（空串不渲染空 div）', () => {
    render({ title: 'T', error: '', onClose: vi.fn(), onSubmit: vi.fn() })
    expect(host.querySelector('.terminal-layer-error')).toBeNull()
    cleanup()
    render({ title: 'T', error: '名称已存在', onClose: vi.fn(), onSubmit: vi.fn() })
    expect(host.querySelector('.terminal-layer-error').textContent).toBe('名称已存在')
  })

  it('顺序：标题 → (字段由调用方注入) → 错误 → 按钮', () => {
    render({ title: 'T', error: 'boom', onClose: vi.fn(), onSubmit: vi.fn() })
    const panel = host.querySelector('[role="dialog"]')
    const kids = [...panel.children].map((el) => el.className.split(' ')[0])
    expect(kids).toEqual(['terminal-layer-title', 'terminal-layer-error', 'terminal-layer-actions'])
  })
})

describe('SidebarDialog 事件', () => {
  it('点遮罩关闭；点面板本身不关闭（防冒泡守卫）', () => {
    const onClose = vi.fn()
    render({ title: 'T', onClose, onSubmit: vi.fn() })
    host.querySelector('.terminal-layer-dialog').click()
    flushSync()
    expect(onClose).not.toHaveBeenCalled()
    host.querySelector('.terminal-layer-backdrop').click()
    flushSync()
    expect(onClose).toHaveBeenCalledTimes(1)
  })

  it('取消按钮关闭，确定按钮提交', () => {
    const onClose = vi.fn()
    const onSubmit = vi.fn()
    render({ title: 'T', onClose, onSubmit })
    const [cancel, confirm] = btns()
    cancel.click()
    confirm.click()
    flushSync()
    expect(onClose).toHaveBeenCalledTimes(1)
    expect(onSubmit).toHaveBeenCalledTimes(1)
  })

  it('busy 时两个按钮都禁用（提交中不能重复点）', () => {
    const onClose = vi.fn()
    const onSubmit = vi.fn()
    render({ title: 'T', busy: true, onClose, onSubmit })
    const [cancel, confirm] = btns()
    expect(cancel.disabled).toBe(true)
    expect(confirm.disabled).toBe(true)
    confirm.click()
    cancel.click()
    flushSync()
    expect(onSubmit).not.toHaveBeenCalled()
    expect(onClose).not.toHaveBeenCalled()
  })

  it('confirmDisabled 只禁确定（例如名称没改），取消仍可用', () => {
    const onClose = vi.fn()
    const onSubmit = vi.fn()
    render({ title: 'T', confirmDisabled: true, onClose, onSubmit })
    const [cancel, confirm] = btns()
    expect(confirm.disabled).toBe(true)
    expect(cancel.disabled).toBe(false)
    cancel.click()
    flushSync()
    expect(onClose).toHaveBeenCalledTimes(1)
  })
})

describe('SidebarDialog 的 scoped CSS 迁移', () => {
  it('跟着 markup 搬过来的规则：编译后声明与拆分前逐字一致', async () => {
    const { rules } = await compiledRules(SRC)
    for (const [sel, expected] of Object.entries(MOVED_TO_DIALOG)) {
      expect(rules[sel], `缺少规则 ${sel}`).toBeTruthy()
      expect(norm(rules[sel])).toBe(norm(expected))
    }
  })

  it('渲染元素带上了规则用的作用域哈希类', async () => {
    const { raw } = await compiledRules(SRC)
    const hash = [...raw.matchAll(/\.svelte-([a-z0-9]+)/g)][0][1]
    render({ title: 'T', error: 'x', onClose: vi.fn(), onSubmit: vi.fn() })
    for (const sel of ['.terminal-layer-backdrop', '.terminal-layer-dialog', '.terminal-layer-title', '.terminal-layer-actions']) {
      expect(host.querySelector(sel).className.split(' ')).toContain(`svelte-${hash}`)
    }
  })

  it('字段/说明的规则仍在 Sidebar（snippet 的 markup 写在调用方，样式按定义处生效）', async () => {
    const sidebarRules = (await compiledRules('src/components/Sidebar.svelte')).rules
    for (const [sel, expected] of Object.entries(STAYS_IN_SIDEBAR)) {
      expect(sidebarRules[sel], `Sidebar 里应保留 ${sel}`).toBeTruthy()
      expect(norm(sidebarRules[sel])).toBe(norm(expected))
      // 而且没被搬到对话框组件里（搬过去就命中不了 snippet 的元素）
      const own = (await compiledRules(SRC)).rules
      expect(own[sel]).toBeUndefined()
    }
  })
})
