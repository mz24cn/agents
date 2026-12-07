// @vitest-environment jsdom
/**
 * ModelsPage 列表「标签含 disabled ⇒ 整行置灰」的挂载测试。
 *
 * 钉住三条：
 *   1. 只有标签里有 disabled 的行拿到置灰类；标签是自由文本，所以 trim + 忽略大小写
 *      也认（"Disabled " 照样置灰），其余行不受牵连；
 *   2. 置灰只是示意：置灰行里的编辑 / 复制 / 删除三个按钮照常渲染、照常触发回调
 *      —— 否则用户没法把 disabled 摘掉，也没法删掉这个坏端点；
 *   3. 置灰规则用 `td:not(.actions-cell)` 把操作单元格排除在外，而操作单元格确实带着
 *      .actions-cell 类。jsdom 不注入组件 CSS、也比不了 :not() 级联，所以规则本身
 *      用编译后的 CSS 断言，类名用渲染结果断言（两边都在，样式才真的生效）。
 */
import { describe, it, expect, vi, afterEach } from 'vitest'
import { mount, unmount, flushSync } from 'svelte'
import { readFileSync } from 'node:fs'
import { compile } from 'svelte/compiler'
import { fileURLToPath } from 'node:url'
import { dirname, join } from 'node:path'
import ModelsPage from './ModelsPage.svelte'
import { catalog } from '../../lib/catalog-state.svelte.js'

const SRC = join(dirname(fileURLToPath(import.meta.url)), 'ModelsPage.svelte')

const model = (id, labels) => ({
  model_id: id,
  model_name: `${id}-name`,
  api_base: 'http://localhost:11434',
  api_protocol: 'ollama',
  labels,
})

let instance = null
let host = null

function render(props = {}) {
  host = document.createElement('div')
  document.body.appendChild(host)
  instance = mount(ModelsPage, { target: host, props })
  flushSync()
}

afterEach(() => {
  instance && unmount(instance)
  instance = null
  host?.remove()
  host = null
  document.body.innerHTML = ''
  catalog.models.items = []
  catalog.models.loaded = false
  catalog.models.error = ''
})

function rows() {
  return [...host.querySelectorAll('tbody tr')].map((tr) => ({
    tr,
    id: tr.querySelector('td')?.textContent ?? '',
    cells: [...tr.querySelectorAll('td')],
  }))
}

/** 编译后的 scoped CSS（去掉作用域哈希），用于断言规则真的存在。 */
async function compiledRules() {
  const { css, warnings } = compile(readFileSync(SRC, 'utf8'), { filename: SRC })
  // 先摘掉 Svelte 注入的 `:where(.svelte-xxx)`，再摘掉挂在类上的哈希，剩下人写的选择器
  const code = css.code
    .replace(/@layer[^{]*\{/g, '')
    // CSS 注释整块摘掉（多行注释会串进下一条规则的选择器里）
    .replace(/\/\*[\s\S]*?\*\//g, '')
    // 先摘 Svelte 注入的 `:where(.svelte-xxx)`，再摘挂在类上的哈希，剩下就是人写的选择器
    .replace(/:where\(\.svelte-[a-z0-9]+\)/g, '')
    .replace(/\.svelte-[a-z0-9]+/g, '')
  const rules = {}
  for (const m of code.matchAll(/([^{}]+)\{([^{}]*)\}/g)) {
    const sel = m[1].split('\n').map((s) => s.trim()).filter(Boolean).join(' ')
    if (sel) rules[sel.replace(/\s+/g, ' ')] = m[2].replace(/\s+/g, '')
  }
  return { rules, warnings: warnings.map((w) => w.code) }
}

describe('标签含 disabled 的行置灰', () => {
  it('只有带 disabled 标签的那一行带置灰类（trim + 忽略大小写也认）', async () => {
    catalog.models.items = [
      model('good', ['vlm']),
      model('off', ['disabled']),
      model('typo', [' summary', 'Disabled ']),
      model('no-labels', []),
    ]
    catalog.models.loaded = true
    render()
    flushSync()

    const byId = new Map(rows().map((r) => [r.id, r]))
    // 行序是本页自己的事（按 model_id 排），这里只关心"每行都渲染出来了"
    expect([...byId.keys()].sort()).toEqual(['good', 'no-labels', 'off', 'typo'])
    for (const id of ['off', 'typo']) {
      expect(byId.get(id).tr.className, `${id} 应置灰`).toContain('disabled-row')
    }
    for (const id of ['good', 'no-labels']) {
      expect(byId.get(id).tr.className, `${id} 不该置灰`).not.toContain('disabled-row')
    }
    // 置灰行仍然把标签渲染出来（"为什么灰"要看得见）
    expect(byId.get('off').tr.querySelector('.labels-cell').textContent).toContain('disabled')
  })

  it('置灰行的操作按钮不受影响：三个按钮都在，点击照常回调', async () => {
    catalog.models.items = [model('off', ['vlm', 'disabled'])]
    catalog.models.loaded = true
    const onEdit = vi.fn()
    const onCopy = vi.fn()
    render({ onEdit, onCopy })
    flushSync()

    const [row] = rows()
    expect(row.tr.className).toContain('disabled-row')
    const buttons = [...row.tr.querySelectorAll('button')]
    // 类名里还带着 scoped CSS 的哈希，所以按 classList 比对（颜色类一个都没少）
    expect(buttons.map((b) => [...b.classList].filter((c) => c.startsWith('btn')).join(' '))).toEqual([
      'btn btn-sm', 'btn btn-sm btn-secondary', 'btn btn-sm btn-danger',
    ])
    buttons.forEach((b) => expect(b.disabled).toBe(false))

    buttons[0].click()
    buttons[1].click()
    flushSync()
    expect(onEdit).toHaveBeenCalledTimes(1)
    expect(onEdit.mock.calls[0][0].model_id).toBe('off')
    expect(onCopy).toHaveBeenCalledTimes(1)

    // 删除也照样能走到确认框（确认框标题里带着这个 model_id）
    buttons[2].click()
    flushSync()
    expect(host.querySelector('[role="dialog"] .dialog-title')?.textContent).toContain('off')
  })

  it('操作单元格带 .actions-cell，且置灰规则把它排除在 opacity 之外', async () => {
    catalog.models.items = [model('off', ['disabled']), model('good', [])]
    catalog.models.loaded = true
    render()
    flushSync()

    for (const row of rows()) {
      expect(row.cells.at(-1).className, '操作单元格要能被 :not(.actions-cell) 认出来').toContain('actions-cell')
    }

    const { rules, warnings } = await compiledRules()
    expect(rules['.disabled-row td:not(.actions-cell)'], '置灰只作用于内容单元格').toBe('opacity:0.45;')
    expect(rules['.disabled-row .label-tag'], '标签胶囊也抹灰（绿色描边会反着暗示"模型是好的"）')
      .toContain('color:var(--text-secondary);')
    // 没有因为 scoped CSS 选不中而被 Svelte 丢掉
    expect(warnings, '样式不应被判为未使用').not.toContain('css_unused')
  })
})
