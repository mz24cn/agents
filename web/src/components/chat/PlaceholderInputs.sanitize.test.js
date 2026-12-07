// @vitest-environment jsdom
/**
 * 审计 FE-03 的注入点回归：PlaceholderInputs 的模板预览直接 {@html} 注入 DOM。
 * 以前它自己调 marked.parse，绕过了聊天/文件预览共用的消毒层 —— 这两条测试
 * 锁住“预览必须经过 lib/sanitize.js”，同时锁住占位符高亮与正文保真（FE-04）
 * 不被消毒顺带做坏。
 */
import { describe, it, expect, afterEach } from 'vitest'
import { mount, unmount, flushSync } from 'svelte'
import PlaceholderInputs from './PlaceholderInputs.svelte'

let host = null
let instance = null

function render(template) {
  host = document.createElement('div')
  document.body.appendChild(host)
  instance = mount(PlaceholderInputs, { target: host, props: { template } })
  flushSync()
}

afterEach(() => {
  instance && unmount(instance)
  instance = null
  host?.remove()
  host = null
})

describe('PlaceholderInputs — 预览消毒（FE-03）', () => {
  it('模板里的 script / 内联事件 / iframe 不会进入 DOM', () => {
    render({
      content:
        'hello\n\n<script>alert(1)</script>\n\n<img src="x" onerror="alert(2)">\n\n<iframe src="https://evil.example/"></iframe>',
    })
    const preview = host.querySelector('.preview-content')
    expect(preview).toBeTruthy()
    expect(preview.querySelector('script')).toBe(null)
    expect(preview.querySelector('iframe')).toBe(null)
    const imgs = [...preview.querySelectorAll('img')]
    expect(imgs.length).toBeGreaterThan(0)
    expect(imgs.every((i) => !i.hasAttribute('onerror'))).toBe(true)
    expect(host.innerHTML).not.toContain('evil.example')
    expect(preview.textContent).toContain('hello')
  })

  it('占位符仍渲染成 <mark class="ph">，正文里的 once=true / online=1 不被误删', () => {
    render({ content: 'set once=true for {{name}}; online=1' })
    const marks = [...host.querySelectorAll('.preview-content mark.ph')].map((m) => m.textContent)
    expect(marks).toEqual(['name'])
    const text = host.querySelector('.preview-content').textContent
    expect(text).toContain('once=true')
    expect(text).toContain('online=1')
  })
})
