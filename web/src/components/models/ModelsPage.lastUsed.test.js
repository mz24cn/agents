// @vitest-environment jsdom
/**
 * ModelsPage「上次使用」列的挂载测试 —— 顺带守住「ChatPage 模型下拉框不带实时推理状态」这条撤销。
 *
 * 后端只为每个端点记两个内存打点：被选中跑请求的时间（`last_used_at`）、上次出现
 * 「重发也改变不了」的失败的时间（`last_failure_at`），外加一个「是否还在故障冷却里」
 * （`cooling`）。列显示较新的一次，故钉这些：
 *   1. 有打点就显示相对时间（分钟/小时/天三个量级都有数字，「刚刚」没有）；
 *   2. 只有「较新那次是故障」且「仍在冷却里」才标故障色 —— 那才是标签请求会让位给同组
 *      其它模型的时段；故障已恢复（使用更晚）或冷却已过都不标；
 *   3. 两个打点都没有 ⇒ 单元格空着（不显示「从未」这类猜测文案）；
 *   4. 样式两端都在：编译后的 .last-used-cell / .fault 规则存在且指向 --model-fault，
 *      app.css 明暗两套主题都定义了该变量；
 *   5. 撤销干净：i18n 里没有下拉框的 busy/fault 文案，ModelSelector 源码里既不读打点也不
 *      为状态轮询 /v1/models。
 */
import { describe, it, expect, afterEach } from 'vitest'
import { mount, unmount, flushSync } from 'svelte'
import { readFileSync } from 'node:fs'
import { compile } from 'svelte/compiler'
import { fileURLToPath } from 'node:url'
import { dirname, join } from 'node:path'
import ModelsPage from './ModelsPage.svelte'
import { catalog } from '../../lib/catalog-state.svelte.js'

const SRC_DIR = dirname(fileURLToPath(import.meta.url))
const MODELS_PAGE = join(SRC_DIR, 'ModelsPage.svelte')
const WEB_SRC = join(SRC_DIR, '..', '..')          // web/src

const MINUTE = 60
const HOUR = 3600
const nowSec = () => Date.now() / 1000

const model = (id, extra = {}) => ({
  model_id: id,
  model_name: `${id}-name`,
  api_base: 'http://localhost:11434',
  api_protocol: 'openai',
  labels: ['pool'],
  ...extra,
})

let instance = null
let host = null

function render(items) {
  catalog.models.items = items
  catalog.models.loaded = true
  host = document.createElement('div')
  document.body.appendChild(host)
  instance = mount(ModelsPage, { target: host, props: {} })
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

function rowById(id) {
  const tr = [...host.querySelectorAll('tbody tr')]
    .find((r) => r.querySelector('td')?.textContent === id)
  expect(tr, `没有 ${id} 这一行`).toBeTruthy()
  // 列序：id / 名称 / base / 协议 / 标签 / 上次使用 / 操作 —— 上次使用是倒数第二格
  return [...tr.querySelectorAll('td')].at(-2)
}

/** 去掉 Svelte 的 scoped 哈希，只留人写的类名。 */
const plainClasses = (el) => [...el.classList].filter((c) => !c.startsWith('svelte-'))

/** 编译后的 scoped CSS（摘掉作用域哈希），用于断言规则真的存在。 */
function compiledRules() {
  const { css, warnings } = compile(readFileSync(MODELS_PAGE, 'utf8'), { filename: MODELS_PAGE })
  const code = css.code
    .replace(/@layer[^{]*\{/g, '')
    .replace(/\/\*[\s\S]*?\*\//g, '')
    .replace(/:where\(\.svelte-[a-z0-9]+\)/g, '')
    .replace(/\.svelte-[a-z0-9]+/g, '')
  const rules = {}
  for (const m of code.matchAll(/([^{}]+)\{([^{}]*)\}/g)) {
    const sel = m[1].split('\n').map((s) => s.trim()).filter(Boolean).join(' ')
    if (sel) rules[sel.replace(/\s+/g, ' ')] = m[2].replace(/\s+/g, '')
  }
  return { rules, warnings: warnings.map((w) => w.code) }
}

describe('「上次使用」列', () => {
  it('列头存在，且表头与单元格一一对应（7 列）', () => {
    render([model('node-a')])
    expect(host.querySelectorAll('colgroup col')).toHaveLength(7)
    const headers = [...host.querySelectorAll('thead th')].map((th) => th.textContent)
    expect(headers).toHaveLength(7)
    // 表头带解释（打点只反映本服务、重启清零，不说清楚就会被误读成端点的全局状态）
    const lastHeader = [...host.querySelectorAll('thead th')].at(-2)
    expect(lastHeader.getAttribute('title')).toBeTruthy()
  })

  it('较新的打点换成相对时间：分钟量级带数字，一分钟以内不带数字', () => {
    render([
      model('two-min', { last_used_at: nowSec() - 2 * MINUTE }),
      model('just-now', { last_used_at: nowSec() - 5 }),
      model('three-hours', { last_used_at: nowSec() - 3 * HOUR }),
      model('nine-days', { last_used_at: nowSec() - 9 * 24 * HOUR }),
    ])
    expect(rowById('two-min').textContent).toContain('2')
    expect(rowById('three-hours').textContent).toContain('3')
    expect(rowById('nine-days').textContent).toContain('9')
    expect(rowById('just-now').textContent).toBeTruthy()
    expect(rowById('just-now').textContent).not.toMatch(/\d/)
    // 次要色而非状态色：它是历史，不是「当前状态」
    expect(plainClasses(rowById('two-min')).join(' ')).toContain('last-used-cell')
    expect(rowById('two-min').querySelector('.fault, [class*="fault"]')).toBeNull()
  })

  it('故障是较新的一次、且仍在冷却里 ⇒ 标故障类', () => {
    render([
      model('benched', {
        last_used_at: nowSec() - 40 * MINUTE,
        last_failure_at: nowSec() - 10 * MINUTE,
        cooling: true,
      }),
    ])
    const cell = rowById('benched')
    const mark = cell.querySelector('span')
    expect(mark, '故障打点没有独立的可着色元素').toBeTruthy()
    expect(plainClasses(mark), '冷却中的故障应带 fault 类').toContain('fault')
    expect(cell.textContent).toContain('⚠')
    expect(mark.getAttribute('title'), '得说清楚为什么这行在让位').toBeTruthy()
  })

  it('同样的故障，冷却已过就不标：只有还在让位给同组其它模型时才标', () => {
    render([
      model('served-again', {
        last_used_at: nowSec() - 10 * MINUTE,
        last_failure_at: nowSec() - 40 * MINUTE,
        cooling: false,
      }),
    ])
    const cell = rowById('served-again')
    // 显示的是较新的一次 —— 这里是一小时前那次成功的使用，不是 40 分钟前的故障
    expect(cell.textContent).toContain('10')
    expect(cell.textContent).not.toContain('40')
    expect(cell.textContent).not.toContain('⚠')
    expect(cell.querySelector('.fault, [class*="fault"]')).toBeNull()
  })

  it('没有任何打点 ⇒ 单元格空着（不猜「从未」）', () => {
    render([model('never-used'), model('partial', { last_failure_at: 0, cooling: false })])
    expect(rowById('never-used').textContent.trim()).toBe('')
    expect(rowById('partial').textContent.trim()).toBe('')
  })

  it('样式两端都在：.last-used-cell 次要色、.fault 用 --model-fault，两套主题都定义了该变量', () => {
    const { rules, warnings } = compiledRules()
    expect(rules['.last-used-cell'], '缺少 .last-used-cell 样式').toContain('color:var(--text-secondary);')
    expect(rules['.last-used-cell .fault'], '缺少故障色规则').toContain('color:var(--model-fault);')
    expect(warnings, '样式不应被判为未使用').not.toContain('css_unused')

    const app = readFileSync(join(WEB_SRC, 'app.css'), 'utf8')
    expect((app.match(/--model-fault:/g) ?? []), '--model-fault 应在浅色和深色主题里各有一份').toHaveLength(2)
    expect(app, '深色主题块不存在').toContain('[data-theme="dark"]')
  })
})

describe('下拉框的实时推理状态已撤销', () => {
  const selector = () => readFileSync(join(WEB_SRC, 'components', 'chat', 'ModelSelector.svelte'), 'utf8')

  it('ModelSelector 不读打点、不统计请求数', () => {
    const src = selector()
    for (const gone of ['active_requests', 'active_leases', 'last_used_at', 'last_failure_at', 'cooling']) {
      expect(src, `ModelSelector 仍引用 ${gone}`).not.toContain(gone)
    }
  })

  it('ModelSelector 不为状态轮询模型列表', () => {
    const src = selector()
    expect(src, '仍在为状态刷新 /v1/models').not.toMatch(/skip_cache/)
    expect(src, '仍有轮询定时器').not.toMatch(/setInterval/)
  })

  it('两份词典都删掉了下拉框的 busy/fault 文案', () => {
    for (const file of ['i18n-zh.js', 'i18n-en.js']) {
      const dict = readFileSync(join(WEB_SRC, 'lib', file), 'utf8')
      expect(dict, `${file} 仍有 modelBusyHint`).not.toContain('modelBusyHint')
      expect(dict, `${file} 仍有 modelFaultHint`).not.toContain('modelFaultHint:')
      expect(dict, `${file} 缺少列头文案`).toContain('modelLastUsedHeader')
    }
  })
})
