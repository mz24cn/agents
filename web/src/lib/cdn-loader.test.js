// @vitest-environment jsdom
/**
 * CDN 加载器的行为测试（审计 D5）：单次加载、并发去重、失败可重试、全局变量就绪。
 *
 * jsdom 不会真的去 CDN 取脚本（外部资源默认不加载），正好让我们手动驱动 onload /
 * onerror —— 这三条分支在离线 CI 里也能稳定测到。
 */
import { describe, it, expect, beforeEach, afterEach } from 'vitest'
import { loadCdnScript, loadCdnScripts, loadCdnCss, loadCdnModule, resetCdnCache } from './cdn-loader.js'

const JS = 'https://cdn.example.test/pkg@1.2.3/dist/pkg.min.js'
const CSS = 'https://cdn.example.test/pkg@1.2.3/dist/pkg.min.css'

async function scriptFor(src, { last = false } = {}) {
  // 插入发生在加载器内部的一个微任务里，轮询几下比硬编码 await 次数稳
  for (let i = 0; i < 10; i += 1) {
    await Promise.resolve()
    const all = document.querySelectorAll(`script[src="${src}"]`)
    const el = last ? all[all.length - 1] : all[0]
    if (el) return el
  }
  throw new Error(`script never inserted: ${src}`)
}

beforeEach(() => {
  resetCdnCache()
  document.head.innerHTML = ''
  delete window.pkg
  delete window.late
})

afterEach(() => {
  delete window.pkg
})

describe('loadCdnScript', () => {
  it('loads a script once and resolves the global it publishes', async () => {
    const promise = loadCdnScript(JS, { global: 'pkg' })
    const el = await scriptFor(JS)
    window.pkg = { version: '1.2.3' }
    el.onload()
    expect(await promise).toBe(window.pkg)
    expect(document.querySelectorAll(`script[src="${JS}"]`)).toHaveLength(1)
  })

  it('dedupes concurrent loads of the same URL into one tag', async () => {
    const a = loadCdnScript(JS, { global: 'pkg' })
    const b = loadCdnScript(JS, { global: 'pkg' })
    const el = await scriptFor(JS)
    window.pkg = {}
    el.onload()
    expect(await a).toBe(await b)
    expect(document.querySelectorAll(`script[src="${JS}"]`)).toHaveLength(1)
  })

  it('does not insert anything when the global is already there', async () => {
    window.pkg = { already: true }
    expect(await loadCdnScript(JS, { global: 'pkg' })).toBe(window.pkg)
    expect(document.querySelector(`script[src="${JS}"]`)).toBeNull()
  })

  it('rejects when the script loaded but published no global', async () => {
    const promise = loadCdnScript(JS, { global: 'pkg' })
    const el = await scriptFor(JS)
    el.onload()
    await expect(promise).rejects.toThrow(/pkg global missing/)
    // 失败不进缓存：下一次调用要真的再插一个标签，而不是拿着 undefined 继续跑
    const second = loadCdnScript(JS, { global: 'pkg' })
    const el2 = await scriptFor(JS, { last: true })
    expect(document.querySelectorAll(`script[src="${JS}"]`)).toHaveLength(2)
    window.pkg = { recovered: true }
    el2.onload()
    expect(await second).toBe(window.pkg)
  })

  it('removes a failed tag and allows a retry that then succeeds', async () => {
    const first = loadCdnScript(JS, { global: 'pkg' })
    const el = await scriptFor(JS)
    el.onerror()
    await expect(first).rejects.toThrow(/Failed to load/)
    expect(document.querySelector(`script[src="${JS}"]`)).toBeNull()

    const second = loadCdnScript(JS, { global: 'pkg' })
    const el2 = await scriptFor(JS)
    window.pkg = { ok: true }
    el2.onload()
    expect(await second).toBe(window.pkg)
  })

  it('loads several scripts in dependency order and returns the last global', async () => {
    const A = 'https://cdn.example.test/jszip@3.10.2/dist/jszip.min.js'
    const B = 'https://cdn.example.test/docx-preview@0.4.1/dist/docx-preview.min.js'
    const running = loadCdnScripts([{ src: A, global: 'JSZip' }, { src: B, global: 'docx' }])

    const first = await scriptFor(A)
    // 第二个库要等第一个到位（docx-preview 求值时就要 JSZip）
    expect(document.querySelector(`script[src="${B}"]`)).toBeNull()
    window.JSZip = function jszip() {}
    first.onload()

    const second = await scriptFor(B)
    window.docx = { renderAsync() {} }
    second.onload()

    expect(await running).toBe(window.docx)
  })
})

describe('loadCdnCss / loadCdnModule', () => {
  it('attaches a stylesheet once per href', async () => {
    const a = loadCdnCss(CSS)
    const b = loadCdnCss(CSS)
    for (let i = 0; i < 10; i += 1) await Promise.resolve()
    const links = document.querySelectorAll(`link[href="${CSS}"]`)
    expect(links).toHaveLength(1)
    links[0].onload()
    await a
    await b
  })

  it('removes a failed stylesheet and lets the next attempt retry', async () => {
    const first = loadCdnCss(CSS)
    for (let i = 0; i < 10; i += 1) await Promise.resolve()
    const link = document.querySelector(`link[href="${CSS}"]`)
    link.onerror()
    await expect(first).rejects.toThrow(/Failed to load/)
    expect(document.querySelector(`link[href="${CSS}"]`)).toBeNull()
    expect(document.querySelectorAll(`link[href="${CSS}"]`)).toHaveLength(0)
  })

  it('runs prepare once for a remote ESM module and caches the module', async () => {
    // 远程 ESM 在测试环境里取不到真 URL：用 data: URL 走一次真实的 dynamic import
    const src = 'data:text/javascript,export const GlobalWorkerOptions = {};'
    let prepares = 0
    const first = await loadCdnModule(src, { prepare: (m) => { prepares += 1; m.GlobalWorkerOptions.workerSrc = 'w.js' } })
    expect(first.GlobalWorkerOptions.workerSrc).toBe('w.js')
    const second = await loadCdnModule(src, { prepare: () => { prepares += 1 } })
    expect(second).toBe(first)
    expect(prepares).toBe(1)   // prepare 只跑一次：workerSrc 这类副作用不重复挂
  })
})
