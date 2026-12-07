// @vitest-environment node
/**
 * `App.svelte` 的路由契约（撤销 FE-14「管理页动态 import」之后钉住恢复形态）。
 *
 * 为什么是源码契约而不是挂载测试：`App.svelte` 里挂着 ChatPage（3,500 行、带终端/SSE/会话
 * 依赖），整壳挂载在 jsdom 里代价极高且需要一整套后端替身；这里的三条断言都是**这次撤销
 * 真正改动的东西**——导入形态与 `{#if}` 结构，源码层可精确核对。运行时行为（hash 变化 →
 * 切页）由 `lib/router.svelte.js` 与各页面自己的测试覆盖，ChatPage 的常驻语义由
 * `components/chat/ChatPage.*.test.js` 覆盖。
 *
 * 三条各自独立：
 *   1. 6 个管理页与 ChatPage 都是**静态 import**，App.svelte 里没有任何 `import()`；
 *   2. 审计 Q7 的不变量：ChatPage 不在任何 `{#if}` 里，只用 `display: contents/none` 显隐
 *      —— 切页不卸载聊天页，流式推理 / 会话 / 终端状态才不会被中断；
 *   3. 已撤销的懒加载件（LazyRoute / route-loader / 专用 fixture）不再存在，且 src 里
 *      零引用 —— 防止「组件删了但某处还在 import」或反过来悄悄把机制搬回来。
 */
import { describe, it, expect } from 'vitest'
import { existsSync, readFileSync, readdirSync } from 'node:fs'
import { join } from 'node:path'

const SRC = join(__dirname)
const APP = readFileSync(join(SRC, 'App.svelte'), 'utf8')

// 与 router.svelte.js 的 hash 路由一一对应
const PAGE_BY_ROUTE = {
  '#/models': 'ModelsPage',
  '#/tools': 'ToolsPage',
  '#/prompts': 'PromptsPage',
  '#/agents': 'AgentsPage',
  '#/env': 'EnvPage',
  '#/setup': 'SetupPage',
}

describe('App.svelte：管理页静态 import（懒加载已撤销）', () => {
  it('聊天页 + 6 个管理页都是静态 import，且没有一处动态 import()', () => {
    for (const name of ['ChatPage', ...Object.values(PAGE_BY_ROUTE)]) {
      expect(APP, `${name} 应当是静态 import`).toMatch(
        new RegExp(`^\\s*import ${name} from '[^']+\\.svelte'$`, 'm')
      )
    }
    expect(codeOnly(APP)).not.toMatch(/\bimport\s*\(/)
  })

  it('每条非聊天路由都有静态分支渲染对应页面', () => {
    for (const [route, name] of Object.entries(PAGE_BY_ROUTE)) {
      expect(APP, `缺少 ${route} 分支`).toContain(`currentPath === '${route}'`)
      expect(APP, `${route} 没有渲染 <${name} />`).toContain(`<${name} />`)
    }
  })
})

describe('App.svelte：ChatPage 常驻挂载（审计 Q7 的不变量）', () => {
  it('ChatPage 不在任何 {#if} 块里，靠 display: contents/none 显隐', () => {
    const firstIf = APP.indexOf('{#if')
    expect(firstIf, 'App.svelte 应当有路由 {#if} 分支').toBeGreaterThan(-1)
    const chatAt = APP.indexOf('<ChatPage />')
    expect(chatAt).toBeGreaterThan(-1)
    // ChatPage 出现在第一个 {#if} 之前 ⇒ 它在所有条件块之外，始终挂载
    expect(chatAt).toBeLessThan(firstIf)
    expect(APP).toMatch(/display:\s*\{isChatActive \? 'contents' : 'none'\}/)
    // 包裹层就是那个 display 的 div（注释在 div 内部，不改变挂载位置）
    expect(APP).toContain(`<div style="display: {isChatActive ? 'contents' : 'none'}">`)
  })

  it('isChatActive 的判定仍是「#/chat 或未知路由都算聊天页」', () => {
    const line = APP.split('\n').find((l) => l.includes('isChatActive ='))
    expect(line).toBeDefined()
    expect(line).toContain("currentPath === '#/chat'")
    for (const route of Object.keys(PAGE_BY_ROUTE)) expect(line).toContain(`'${route}'`)
  })
})

describe('被撤销的懒加载件：不存在 + 零引用', () => {
  // 本文件按名字列出了这些件（下面的 GONE 与引用扫描），自己不算引用者。
  const SELF = 'appRouteContract.test.js'
  const GONE = [
    'components/LazyRoute.svelte',
    'components/LazyRoute.test.js',
    'lib/route-loader.js',
    'lib/route-loader.test.js',
    '__test_harness__/LazyRouteHarness.svelte',
    '__test_harness__/LazyPageA.svelte',
    '__test_harness__/LazyPageB.svelte',
  ]

  it('专用组件 / 加载器 / fixture 已移除', () => {
    const stillThere = GONE.filter((rel) => existsSync(join(SRC, rel)))
    expect(stillThere, '这些文件应随懒加载一起撤销').toEqual([])
  })

  it('src 里没有任何残留引用（含测试与 harness）', () => {
    const offenders = []
    for (const rel of sourceFiles()) {
      if (rel === SELF) continue
      // 注释里提到这些名字（说明「撤销了什么」）不算引用，先剥掉注释再扫标识符。
      if (RESIDUAL.test(codeOnly(readFileSync(join(SRC, rel), 'utf8')))) offenders.push(rel)
    }
    expect(offenders).toEqual([])
  })
})

// 真正的引用形态：import 路径里的文件名、标识符本身（剥注释后）。
const RESIDUAL = /LazyRoute|route-loader|createRouteLoader|preloadLocale|loadedLocales/

/** 剥掉块注释、行注释、Svelte 的 HTML 注释，只留代码参与扫描。 */
function codeOnly(text) {
  return text
    .replace(/\/\*[\s\S]*?\*\//g, ' ')
    .replace(/<!--[\s\S]*?-->/g, ' ')
    .replace(/(^|[^:/])\/\/[^\n]*/g, '$1 ')
}

/** src 下所有源码/测试文件（相对 SRC），用于引用扫描。 */
function sourceFiles() {
  const out = []
  for (const entry of readdirSync(SRC, { recursive: true, encoding: 'utf8' })) {
    if (!/\.(svelte|js)$/.test(entry)) continue
    out.push(entry)
  }
  return out
}
